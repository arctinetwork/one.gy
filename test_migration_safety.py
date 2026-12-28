"""SQLite-only migration and retention tests. No application boot or storage access."""
import os
import random
import re
import tempfile
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import click
from flask import Flask, has_request_context
from flask.cli import with_appcontext
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import MetaData, create_engine, event, inspect, text
from sqlalchemy.dialects.mysql import LONGTEXT


def isolated_app():
    app = Flask(__name__)
    app.config.update(TESTING=True, SQLALCHEMY_DATABASE_URI='sqlite://')
    db = SQLAlchemy(app)
    identity = lambda fn: fn
    ns = dict(globals(), app=app, db=db, DEFAULT_USER_STORAGE_GB=1, DEFAULT_SQLITE_DB_PATH='',
              allow_registration=False, captcha_enabled=False, allow_temp_uploads=False,
              allow_api_keys=False, welcome_folder_enabled=False, allow_music=False,
              csrf=SimpleNamespace(exempt=identity), limiter=SimpleNamespace(limit=lambda rate: identity),
              device_auth_required=identity, login_required=identity, file_ops_rate_limit=None,
              download_rate_limit=None, upload_rate_limit=None, redact_database_uri=lambda uri: 'test',
              _sync_aware=lambda value: value.replace(tzinfo=timezone.utc),
              _file_payload_delete_keys=lambda row: [row.id], _acquire_file_rewrite_lock=identity,
              _release_file_rewrite_lock=identity)
    for prefix in ('040', '120', '330', '340', '377'):
        path = next((Path(__file__).parent / 'src/app').glob(prefix + '_*.py'))
        exec(compile(path.read_bytes(), str(path), 'exec'), ns)
    ns.update(_run_schema_upgrades=db.create_all, CLEANUP_DELETE_BATCH_SIZE=2)
    return app, db, ns


class MigrationSafety(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app, cls.db, cls.ns = isolated_app()

    def setUp(self):
        ctx = self.app.app_context()
        ctx.push()
        self.addCleanup(ctx.pop)
        self.addCleanup(self.db.engine.dispose)
        self.addCleanup(self.db.session.remove)
        self.db.create_all()
        self.ns['storage'] = Mock()
        self.api = SimpleNamespace(**self.ns)

    def source(self, table, rows):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / 'source.db'
        engine = create_engine(f'sqlite:///{path}')
        self.addCleanup(engine.dispose)
        with engine.begin() as conn:
            tables = {table}
            if table.name in ('folder', 'file'):
                tables.update([self.api.Folder.__table__, self.api.User.__table__])
            table.metadata.create_all(conn, tables=tables)
            if rows:
                conn.execute(table.insert(), rows)
        return str(path)

    def copy(self, path):
        self.db.session.remove()
        return self.app.test_cli_runner().invoke(args=[
            'db-copy-from-sqlite', '--source-path', path, '--allow-nonempty', '--chunk-size', '1'])

    def test_resume_requires_equal_keys_and_values_including_empty_source(self):
        setting = self.api.AppSetting
        row = dict(key='one', value='same', updated_at=datetime(2025, 1, 1))
        self.db.session.add(setting(**row))
        self.db.session.commit()
        for rows in ([], [dict(row, key='two')], [dict(row, value='different')]):
            with self.subTest(rows=rows):
                result = self.copy(self.source(setting.__table__, rows))
                self.assertEqual(result.exit_code, 1, result.output)
                self.assertIn('app_setting', result.output)
                self.assertEqual(setting.query.one().value, 'same')
        result = self.copy(self.source(setting.__table__, [row]))
        self.assertEqual(result.exit_code, 0, (result.output, result.exception))
        self.assertIn('resume', result.output)

    def test_late_batch_failure_rolls_back_and_restores_checks(self):
        table = self.api.AppSetting.__table__
        source = self.source(table, [dict(key='a', value='1'), dict(key='b', value='2')])
        self.db.session.execute(text("CREATE TRIGGER stop_copy BEFORE INSERT ON app_setting "
                                     "WHEN (SELECT COUNT(*) FROM app_setting) > 0 "
                                     "BEGIN SELECT RAISE(ABORT, 'batch failed'); END"))
        self.db.session.commit()
        result = self.copy(source)
        self.assertIn('batch failed', str(result.exception))
        self.assertEqual(self.api.AppSetting.query.count(), 0)
        self.assertEqual(self.db.session.execute(text('PRAGMA foreign_keys')).scalar(), 1)
        self.db.session.execute(text('DROP TRIGGER stop_copy'))
        self.db.session.commit()
        result = self.copy(source)
        self.assertEqual(result.exit_code, 0, (result.output, result.exception))
        self.assertEqual(self.api.AppSetting.query.count(), 2)

    def test_later_write_to_verified_earlier_row_aborts_copy(self):
        table = self.api.AppSetting.__table__
        source = self.source(table, [dict(key='a', value='1'), dict(key='b', value='2')])
        self.db.session.execute(text("CREATE TRIGGER change_copy AFTER INSERT ON app_setting "
                                     "BEGIN UPDATE app_setting SET value = 'changed' WHERE key != NEW.key; END"))
        self.db.session.commit()
        result = self.copy(source)
        self.assertIn('Data verification FAILED', result.output)
        self.assertEqual(self.api.AppSetting.query.count(), 0)

    def test_declared_and_logical_orphans_abort_copy(self):
        cases = [(self.api.Folder, dict(name='folder', user_id=999), 'folder.user_id'),
                 (self.api.File, self.file_fields('old', 'missing'), 'file.version_of_id')]
        for model, row, relation in cases:
            with self.subTest(relation=relation):
                result = self.copy(self.source(model.__table__, [row]))
                self.assertIn('Foreign key orphan validation FAILED', result.output, result.exception)
                self.assertIn(relation, result.output)
                self.assertEqual(model.query.count(), 0)
        relations = self.api._copy_fk_relations(self.db.metadata.tables)
        self.assertIn(('file_replica', ('file_id',), 'file', ('id',)), relations)
        for table in self.db.metadata.tables.values():
            for fk in table.foreign_keys:
                self.assertIn((table.name, (fk.parent.name,), fk.column.table.name, (fk.column.name,)), relations)

    def file_fields(self, key, live=None, **fields):
        return dict(id=key, filename=key, orig_name=key, user_id='guest', management_token=key,
                    version_of_id=live, **fields)

    def add_file(self, *args, **kwargs):
        self.db.session.add(self.api.File(**self.file_fields(*args, **kwargs)))

    def test_legacy_flags_resume_after_ddl_and_clear_once(self):
        self.db.session.add(self.api.User(id=1, username='owner', password_hash='test'))
        self.db.session.add(self.api.Folder(id=1, name='folder', user_id=1, link_secret='legacy'))
        self.add_file('legacy', link_secret='legacy')
        self.add_file('empty', link_secret='')
        self.db.session.commit()
        self.api._run_post_schema_data_migrations()
        for row in (self.api.Folder.query.one(), self.db.session.get(self.api.File, 'legacy')):
            self.assertTrue(row.is_link_shared)
            self.assertIsNone(row.link_secret)
            row.is_link_shared = False
        self.db.session.commit()
        self.api._run_post_schema_data_migrations()
        self.assertFalse(self.api.Folder.query.one().is_link_shared)
        self.assertFalse(any(row.is_link_shared or row.link_secret is not None for row in self.api.File.query))

    def policy(self, count, days):
        for key, value in [('count', count), ('days', days)]:
            self.db.session.merge(self.api.AppSetting(key='file_version_retention_' + key, value=value))
        self.db.session.commit()

    def test_bad_or_unreadable_policy_never_deletes(self):
        self.add_file('orphan', 'missing')
        for count, days in [('bad', '0'), ('0', 'bad'), ('-1', '0'), ('0', '3651'), ('101', '0')]:
            self.policy(count, days)
            self.assertEqual(self.api._cleanup_file_versions(), 0)
        self.policy('0', '0')
        with patch.object(self.db.session, 'query', side_effect=RuntimeError('read failed')):
            self.assertEqual(self.api._cleanup_file_versions(), 0)
        self.api.storage.stage_payload_deletes.assert_not_called()
        self.assertEqual(self.api.File.query.count(), 1)

    def test_paged_retention_carries_rank_and_caps_deletes(self):
        self.policy('3', '1')
        now = datetime.now(timezone.utc)
        self.add_file('a')
        self.add_file('b')
        for key in ('a1', 'a2', 'a3', 'a4', 'a5'):
            self.add_file(key, 'a', upload_time=now)
        self.add_file('old', 'b', upload_time=now - timedelta(days=2))
        self.add_file('orphan', 'missing')
        self.db.session.flush()
        self.api.File.query.filter(self.api.File.id.in_(['a3', 'a4', 'a5'])).update({'upload_time': None})
        self.db.session.commit()
        scans = []

        @event.listens_for(self.db.engine, 'before_cursor_execute')
        def record_scan(conn, cursor, statement, params, context, executemany):
            if 'LEFT OUTER JOIN' in statement:
                scans.append(statement)

        self.addCleanup(event.remove, self.db.engine, 'before_cursor_execute', record_scan)
        self.assertEqual(self.api._cleanup_file_versions(), 2)
        self.assertGreaterEqual(len(scans), 3)
        self.assertTrue(all('LIMIT' in sql for sql in scans))
        self.assertEqual(self.api._cleanup_file_versions(), 2)
        self.assertEqual({r.id for r in self.api.File.query}, {'a', 'a1', 'a2', 'a3', 'b'})
        self.policy('0', '0')
        self.assertEqual(self.api._cleanup_file_versions(), 2)


if __name__ == '__main__':
    unittest.main()
