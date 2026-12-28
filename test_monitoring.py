"""Monitor and scheduler regressions, isolated SQL and mocked jobs only."""
import functools
import io
import os
import re
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import Mock, patch

from flask import make_response
from ios.test_backup_scope import PARTS, isolated_app
from monitor_check import parse_issues


class MonitoringTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(redirect_stdout(io.StringIO()))
        self.app, self.db, api = isolated_app()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.app.config['UPLOAD_FOLDER'] = tmp.name
        ns = self.ns = api._sync_replace_file.__globals__
        ns.update(time=time, functools=functools, __file__=os.path.join(tmp.name, 'app.py'),
                  StorageManager=SimpleNamespace(_CYCLE_TIMEOUT=60), admin_rate_limit=None,
                  admin_required=lambda f: f, make_response=make_response,
                  _utc_aware=lambda dt: dt.replace(tzinfo=ns['timezone'].utc) if dt else None,
                  _missing_unique_indexes=list, _unwidened_longtext_columns=list,
                  get_numeric_setting=lambda key, default=None: 60,
                  _invalidate_settings_cache=Mock())
        ns['limiter'].exempt = lambda f: f
        with patch.dict(os.environ, {'METRICS_TOKEN': 'fixture'}, clear=True):
            for prefix in ('050', '075', '350', '355'):
                path = next(PARTS.glob(prefix + '_*.py'))
                source = path.read_text()
                if prefix == '350':
                    for fn in re.findall(r"\('[\w]+',\s+([\w]+)\)", source.split('def replication_job')[0]):
                        ns[fn] = Mock()
                exec(compile(source, str(path), 'exec'), ns)
        ns.update(_scheduler_started=True, _scheduler_owns_lease=lambda: True,
                  _acquire_cleanup_run_lock=Mock(), _release_cleanup_run_lock=Mock())
        self.manager = ns['storage'] = ns['_StorageManagerReplication']()
        self.manager.MAX_ERROR_RETRIES = 3
        self.manager.DEFERRED_DELETE_WARN_RETRIES = 5
        self.manager.SINGLE_COPY_ALERT_AFTER_SECONDS = 60
        self.manager._single_copy_cache = None
        self.enterContext(self.app.app_context())
        self.db.create_all()
        self.addCleanup(self.db.engine.dispose)
        self.addCleanup(self.db.session.remove)
        self.db.session.add_all(ns['StorageNode'](id=i, name='mirror', node_type='disk', status='offline') for i in (1, 2))
        self.db.session.commit()

    def test_durability_collection_failure_is_not_zero(self):
        self.manager._single_copy_snapshot = Mock(return_value={'status_unavailable': True})
        client = self.app.test_client()
        response = client.get('/metrics', headers={'Authorization': 'Bearer fixture'})
        self.assertEqual(response.status_code, 503)
        self.assertIsNone(self.ns['_monitor_cache']['state'])

    def test_same_name_nodes_have_distinct_issue_and_metric_series(self):
        state = self.ns['_build_monitor_state']()
        text = self.ns['build_metrics_text'](state)
        self.assertEqual(len({line for line in text.splitlines() if line.startswith('onegy_storage_node_up{')}), 2)
        self.assertEqual(sum(k.startswith('node_down:') for k in parse_issues(text)), 2)
        self.assertIn('onegy_job_last_run_timestamp_seconds{task="cleanup"}', text)

    def test_single_node_still_reports_zero_copies(self):
        ns = self.ns
        self.db.session.get(ns['StorageNode'], 2).is_enabled = False
        self.db.session.add(ns['Note'](id='n', user_id=1, encrypted_note_key='k', note_key_nonce='iv'))
        self.db.session.commit()
        snap = self.manager._compute_single_copy_snapshot()
        self.assertEqual(snap['zero_copy_notes'], 1)
        self.assertEqual(snap['aged_single_copy_notes'], 0)

    def test_stale_generations_are_not_current_copies(self):
        ns = self.ns
        self.db.session.add_all([
            ns['Note'](id='n', content_version=2, user_id=1, encrypted_note_key='k', note_key_nonce='iv'),
            ns['NoteReplica'](node_id=1, note_id='n', status='synced', synced_version=1),
            ns['File'](id='f', filename='f', orig_name='f', management_token='f', user_id='u',
                       registered_user_id=1, size=4, payload_checksum='new'),
            ns['FileReplica'](node_id=1, file_id='f', status='synced', checksum='old'),
            ns['FileReplica'](node_id=2, file_id='f', status='synced', checksum='new'),
        ])
        self.db.session.commit()
        snap = self.manager._compute_single_copy_snapshot()
        self.assertFalse(snap.get('status_unavailable'))
        self.assertEqual(snap['zero_copy_notes'], 1)
        self.assertEqual(snap['single_copy_files'], 1)

    def test_local_only_files_alert_only_for_missing_tracked_copies(self):
        ns = self.ns
        for fid, owner, size in [('guest', None, 4), ('large', 1, 5 * 1024**3 + 1), ('registered', 1, 4)]:
            self.db.session.add(ns['File'](id=fid, filename=fid, orig_name=fid, management_token=fid,
                                           user_id='u', registered_user_id=owner, size=size))
        self.db.session.commit()

        def check(zero, single):
            snap = self.manager._compute_single_copy_snapshot()
            self.assertFalse(snap.get('status_unavailable'))
            self.assertEqual((snap['zero_copy_files'], snap['single_copy_files']), (zero, single))

        check(1, 0)  # Cache mode has no tracked local node.
        self.db.session.get(ns['StorageNode'], 1).node_type = 'local'
        self.db.session.commit()
        check(3, 0)
        for fid in ('guest', 'large', 'registered'):
            self.db.session.add(ns['FileReplica'](node_id=1, file_id=fid, status='synced'))
        self.db.session.commit()
        check(0, 1)

    def test_fresh_snapshot_never_uses_expired_cache(self):
        ns = self.ns
        ns['MONITOR_STATE_LOCK_TIMEOUT'] = 0
        ns['_monitor_cache'].update(at=time.monotonic() - 3600, state={'issues': []})
        with ns['_monitor_cache_lock']:
            for age in (0, 15):
                with self.assertRaises(RuntimeError):
                    ns['_monitor_state'](max_age=age)

    def test_failed_jobs_do_not_advance_success(self):
        ns = self.ns
        for name, method in [('health_check', 'health_check_all'), ('integrity_scrub', 'run_integrity_scrub')]:
            task = Mock(side_effect=RuntimeError('failed'))
            setattr(self.manager, method, task)
            run = ns[name + '_job']
            run()
            task.assert_called_once()
            self.assertEqual(ns['_load_job_timestamp']('last_' + name + '_at'), 0)
            run()
            task.assert_called_once()  # failed attempts are still throttled
            ns['_last_' + name + '_time'] = 0
            task.side_effect = None
            run()
            self.assertGreater(ns['_load_job_timestamp']('last_' + name + '_at'), 0)

    def test_partial_cleanup_is_retried_not_reported_complete(self):
        ns = self.ns
        ns['cleanup_expired_files'].side_effect = RuntimeError('failed')
        ns['cleanup_job']()
        ns['_music_promote_dz_rows'].assert_called_once()
        self.assertEqual(ns['_load_job_timestamp']('last_cleanup_at'), 0)
        ns['cleanup_expired_files'].side_effect = None
        ns['cleanup_job']()
        self.assertGreater(ns['_load_job_timestamp']('last_cleanup_at'), 0)
