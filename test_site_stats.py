"""Site reporting against isolated SQLite, without the app bootstrap or real storage."""
import ast
import os
import re
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from flask import Flask, has_request_context
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import case, event
from sqlalchemy.dialects.mysql import LONGTEXT


NOW = datetime(2026, 3, 1, 12, 3, tzinfo=timezone.utc)


class SiteStats(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = Flask(__name__)
        cls.app.config.update(TESTING=True, SQLALCHEMY_DATABASE_URI='sqlite://', UPLOAD_FOLDER='/test/uploads')
        cls.db = SQLAlchemy(cls.app)
        ns = dict(globals(), app=cls.app, db=cls.db, DEFAULT_USER_STORAGE_GB=1,
                  allow_registration=False, captcha_enabled=False, allow_temp_uploads=False,
                  allow_api_keys=False, welcome_folder_enabled=False, allow_music=False)
        parts = Path(__file__).parent / 'src/app'
        helpers = {'_utc_aware', '_get_compound_ext', 'format_bytes_for_filesize', 'format_percent_for_display'}
        for name in ('030_db_app_setup.py', '035_site_stats.py', '040_models.py',
                     '050_storage_helpers.py', '090_helpers_names_payloads.py'):
            path = parts / name
            tree = ast.parse(path.read_bytes())
            if name.startswith('030'):
                tree.body = [n for n in tree.body if (isinstance(n, ast.FunctionDef) and n.name in helpers)
                             or (isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name)
                                 and n.targets[0].id == '_COMPOUND_EXT_PREFIXES')]
            elif name.startswith('090'):
                tree.body = [n for n in tree.body if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name)
                             and n.targets[0].id.startswith('_E2EE_')]
            exec(compile(tree, str(path), 'exec'), ns)
        cls.ns = ns
        cls.api = SimpleNamespace(**ns)

    def setUp(self):
        ctx = self.app.app_context()
        ctx.push()
        self.addCleanup(ctx.pop)
        self.addCleanup(self.db.engine.dispose)
        self.addCleanup(self.db.session.remove)
        self.db.create_all()
        self.storage = Mock()
        self.storage.get_replication_status.return_value = {'per_node': []}
        self.storage.get_node_tracked_storage_breakdown.return_value = {'tracked_total_bytes': 8192}
        self.disk = Mock(return_value=SimpleNamespace(total=1000, free=123))
        clock = Mock(wraps=datetime)
        clock.now.return_value = NOW
        self.ns.update(storage=self.storage, shutil=SimpleNamespace(disk_usage=self.disk), datetime=clock,
                       get_setting_value=lambda key: None, get_numeric_setting=lambda key: 1,
                       _add_monitor_snapshot_rows=Mock())
        self.api._ADMIN_LIVE_STATS_CACHE.update(payload=None, computed_at=0.0)
        self.api._LANDING_STATS_CACHE.clear()

    def add_file(self, name, size=10, temp=False, session='session', **fields):
        self.db.session.add(self.api.File(id=name, orig_name=name, filename=name, management_token=name,
                                          user_id=session, size=size, is_temp_upload=temp, **fields))

    def test_active_totals_and_grouping_match_content_not_retained_storage(self):
        self.add_file('a.TAR.GZ', is_e2e_encrypted=True)
        self.add_file('b.tar.gz', size=20, temp=True, expires_at=NOW)
        self.add_file('c.gz', size=30, temp=True)
        self.add_file('expired.txt', temp=True, expires_at=NOW - timedelta(seconds=1), session='expired')
        self.add_file('trashed.txt', is_trashed=True, is_e2e_encrypted=True)
        self.add_file('previous.txt', version_of_id='a.TAR.GZ')
        self.db.session.add_all([
            self.api.StorageNode(name='local', node_type='local'),
            self.api.Folder(user_id=1, name='current'),
            self.api.Folder(user_id=1, name='expired', expires_at=NOW - timedelta(seconds=1)),
            self.api.Folder(user_id=1, name='trash', is_trashed=True),
        ])
        live = self.api._build_admin_live_stats()
        o, s = live['overview'], live['storage']
        self.assertEqual((o['total_files'], o['registered_files'], o['temp_files'], o['e2e_files']), (3, 1, 2, 1))
        self.assertEqual(o['unique_visitors'], 1)
        self.assertEqual(o['total_folders'], 1)
        self.assertEqual((s['total_file_size_bytes'], s['registered_file_payload_bytes'],
                          s['temp_file_payload_bytes'], s['tracked_total_bytes']), (60, 10, 50, 8192))
        self.assertEqual(live['details']['file_types'], [{'ext': 'tar.gz', 'count': 2}, {'ext': 'gz', 'count': 1}])
        self.disk.assert_called_once_with(self.app.config['UPLOAD_FOLDER'])

    def test_sql_histogram_matches_streaming_including_case_sensitive_compounds(self):
        for name in ('a.TAR.GZ', 'b.tar.gz', 'c.gz', 'tar.gz', 'noext', 'trailing.', 'e.tar.'):
            self.add_file(name)
        self.add_file('hidden.gz', version_of_id='c.gz')
        expected = [('gz', 2), ('other', 2), ('tar.gz', 2), ('tar.', 1)]
        self.assertEqual(self.api._file_type_histogram(), expected)
        conn = self.db.session.connection().connection
        conn.create_function('substring_index', 3, lambda s, sep, n: sep.join(
            s.split(sep)[:n] if n > 0 else s.split(sep)[n:]))
        conn.execute('PRAGMA case_sensitive_like=ON')
        with patch.object(self.db.engine.dialect, 'name', 'mysql'):
            self.assertEqual(self.api._file_type_histogram(), expected)

    def test_public_encrypted_payload_counts_mounted_disk_and_excludes_old_versions(self):
        self.add_file('active', registered_user_id=1, disk_size=18)
        self.add_file('old', version_of_id='active')
        for i, kind in enumerate(('local', 'disk', 's3'), 1):
            self.db.session.add(self.api.StorageNode(id=i, name=kind, node_type=kind, is_enabled=i != 3))
            self.db.session.add(self.api.FileReplica(file_id='active', node_id=i, status='synced',
                                                     size_bytes=19 if i == 1 else None))
        stats = self.api.get_public_landing_stats()
        self.assertEqual((stats['total_active_files'], stats['files_fully_synced']), (1, 1))
        self.assertEqual(stats['total_display_file_bytes'], 37)

    def test_local_only_files_contribute_bytes_but_not_mirroring_targets(self):
        self.add_file('guest', temp=True)
        self.add_file('large', registered_user_id=1, size=5 * 1024**3 + 1)
        self.add_file('registered', registered_user_id=1)
        self.db.session.add_all([self.api.StorageNode(id=1, name='local', node_type='local'),
                                 self.api.StorageNode(id=2, name='mirror', node_type='disk')])
        for fid in ('guest', 'large', 'registered'):
            self.db.session.add(self.api.FileReplica(file_id=fid, node_id=1, status='synced', size_bytes=20))
        stats = self.api.get_public_landing_stats()
        self.assertEqual((stats['total_active_files'], stats['files_fully_synced']), (1, 0))
        self.assertEqual(stats['total_display_file_bytes'], 60)

    def test_old_replica_cannot_complete_current_mirror(self):
        self.add_file('f', registered_user_id=1, payload_checksum='new')
        self.db.session.add(self.api.StorageNode(id=1, name='local', node_type='local'))
        self.db.session.add(self.api.FileReplica(file_id='f', node_id=1, status='synced', checksum='old', size_bytes=22))
        stats = self.api.get_public_landing_stats()
        self.assertEqual(stats['total_active_files'], 1)
        self.assertEqual((stats['files_fully_synced'], stats['total_display_file_bytes']), (0, 0))

    def test_snapshot_uses_enabled_replica_totals_and_counts_syncing_as_up(self):
        self.db.session.add_all([
            self.api.StorageNode(id=1, name='up', node_type='local', status='syncing'),
            self.api.StorageNode(id=2, name='disabled', node_type='disk', is_enabled=False),
            self.api.FileReplica(file_id='disabled', node_id=2, status='error'),
            self.api.FileReplica(file_id='disabled2', node_id=2, status='synced'),
        ])
        self.storage.get_replication_status.return_value = {
            'per_node': [{'node_id': 1, 'error_notes': 2, 'synced_files': 5, 'sync_percent': 71.4}],
            'pending_files': 1,
        }
        snap = self.api.capture_system_metrics_snapshot()
        self.assertEqual((snap.replication_nodes, snap.replication_online_nodes), (1, 1))
        self.assertEqual((snap.replication_error_files, snap.replication_error_notes), (0, 2))
        view = self.api._build_admin_live_stats()['replication']['overview']
        self.assertEqual((view['synced_file_replicas'], view['error_items'], view['pending_items']), (5, 2, 1))

    def test_monitor_failure_rolls_back_entire_snapshot_and_allows_retry(self):
        def fail_after_flush(snapshot, now):
            snapshot.single_copy_files = 3
            self.db.session.add(self.api.StorageNodeMetricSnapshot(captured_at=now, node_id=1))
            self.db.session.flush()
            raise RuntimeError('monitor unavailable')

        self.ns['_add_monitor_snapshot_rows'].side_effect = fail_after_flush
        with self.assertRaisesRegex(RuntimeError, 'monitor unavailable'):
            self.api.capture_system_metrics_snapshot()
        self.assertEqual(self.api.SystemMetricSnapshot.query.count(), 0)
        self.assertEqual(self.api.StorageNodeMetricSnapshot.query.count(), 0)
        self.ns['_add_monitor_snapshot_rows'].side_effect = None
        self.api.capture_system_metrics_snapshot()
        self.assertEqual(self.api.SystemMetricSnapshot.query.count(), 1)

    def test_on_demand_refresh_failure_preserves_last_real_timestamp(self):
        self.ns['_add_monitor_snapshot_rows'].side_effect = RuntimeError('monitor unavailable')
        self.assertIsNone(self.api.latest_system_metrics_snapshot_at())
        previous = NOW - timedelta(hours=1)
        self.db.session.add(self.api.SystemMetricSnapshot(captured_at=previous))
        self.db.session.commit()
        self.assertEqual(self.api.latest_system_metrics_snapshot_at(), previous)
        self.assertEqual(self.api.SystemMetricSnapshot.query.count(), 1)

    def test_unavailable_replication_rollup_is_not_saved_as_zero_backlog(self):
        self.storage.get_replication_status.return_value = {'status_unavailable': True, 'per_node': []}
        with self.assertRaisesRegex(RuntimeError, 'replication status unavailable'):
            self.api.capture_system_metrics_snapshot()
        self.assertEqual(self.api.SystemMetricSnapshot.query.count(), 0)

    def test_stats_endpoint_history_metadata_does_not_mutate_the_cache(self):
        payload = self.api._build_admin_live_stats()
        payload['history'] = {'latest_snapshot_at': 'old'}
        self.assertNotIn('history', self.api._build_admin_live_stats())
        self.disk.assert_called_once()

    def test_history_bounds_partial_bucket_and_download_baseline(self):
        for minutes, downloads in ((-32, 2), (-30, 5), (-29, 9), (-2, 11), (1, 90)):
            self.db.session.add(self.api.SystemMetricSnapshot(
                captured_at=NOW + timedelta(minutes=minutes), total_downloads=downloads, total_files=downloads))
        history = self.api.build_admin_stats_history('30m')
        first, last = history['series'][0], history['series'][-1]
        self.assertEqual((first['label'], first['downloads']), ('11:35', 4))
        self.assertEqual((last['ts'], last['label'], last['files'], last['downloads']),
                         (NOW.isoformat(), '12:03', 11, 2))
        self.assertEqual(history['availability']['first_snapshot_at'], (NOW - timedelta(minutes=30)).isoformat())
        self.assertEqual(history['availability']['latest_snapshot_at'], (NOW - timedelta(minutes=2)).isoformat())
        self.assertEqual(self.api.latest_system_metrics_snapshot_at(), NOW - timedelta(minutes=2))

    def test_downloads_across_purge_count_only_observed_increases(self):
        for minutes, count in ((-29, 100), (-24, 107), (-19, 13), (-14, 15), (-1, 16)):
            self.db.session.add(self.api.SystemMetricSnapshot(captured_at=NOW + timedelta(minutes=minutes),
                                                            total_downloads=count))
        series = self.api.build_admin_stats_history('1d')['series']
        self.assertEqual([p['downloads'] for p in series[-2:]], [9, 1])

    def test_first_capture_included_even_when_request_crosses_a_bucket_boundary(self):
        clock = self.ns['datetime']
        before = NOW.replace(minute=0)
        clock.now.side_effect = lambda tz: NOW if self.api.SystemMetricSnapshot.query.count() else before
        history = self.api.build_admin_stats_history('1d')
        self.assertEqual(history['series'][-1]['ts'], NOW.isoformat())
        self.assertEqual(history['series'][-1]['label'], '12:03')
        self.assertTrue(history['availability']['has_data'])
