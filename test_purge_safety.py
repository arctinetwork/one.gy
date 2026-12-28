"""Purge races against in-memory SQLite and temporary payloads and lock files."""
import ast
import fcntl
import functools
import hashlib
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from sqlalchemy import case
from werkzeug.utils import secure_filename

from ios.test_backup_scope import PARTS, isolated_app


PAYLOADS = [('files', 'f.enc'), ('notes', 'n'), ('thumbnails', 'f.jpg'), ('thumbnails', 'f.e2e')]
DATA = b'payload'
HASH = hashlib.sha256(DATA).hexdigest()


class PurgeSafety(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app, cls.db, api = isolated_app()
        ns = api._sync_replace_file.__globals__
        ns.update(functools=functools, fcntl=fcntl, secure_filename=secure_filename, time=time,
                  case=case, _S3Backend=(), _PURGE_RUN_UNSET=object(), _cache_purge_single_copy_warned=False,
                  get_setting=lambda key: False, get_numeric_setting=lambda key: 60)
        for prefix in ('050', '060', '071', '072', '074', '075', '076', '079', '030', '095', '240', '340'):
            path = next(PARTS.glob(prefix + '_*.py'))
            tree = ast.parse(path.read_bytes())
            if prefix in ('030', '095', '240', '340'):
                tree.body = [fn for fn in tree.body if isinstance(fn, ast.FunctionDef) and (
                    'purge' in fn.name and prefix in ('030', '240') or
                    prefix == '095' and ('rewrite_lock' in fn.name or 'publication_lock' in fn.name or
                                         fn.name in ('_open_flock_exclusive', '_release_scoped_lock')) or
                    'cleanup_local_staged_files' in fn.name)]
                for fn in tree.body:
                    fn.decorator_list = []
            exec(compile(tree, str(path), 'exec'), ns)
        cls.ns = ns
        cls.api = SimpleNamespace(**ns)

        class Manager(ns['_StorageManagerInit'], ns['_StorageManagerReads'], ns['_StorageManagerNotesThumbnails'],
                      ns['_StorageManagerReplication'], ns['_StorageManagerReplicationCycle'], ns['_StorageManagerNodeAdmin']):
            pass

        cls.Manager = Manager

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ctx = self.app.app_context()
        ctx.push()
        self.addCleanup(ctx.pop)
        self.db.drop_all()
        self.db.create_all()
        api = self.api
        self.manager = self.Manager(self.app)
        self.manager._initialized = True
        self.manager._get_replication_preset = lambda: ('test', {'batch': 5})
        self.ns.update(storage=self.manager, _advisory_lock_dir=lambda: tmp.name, _PROGRESS_DIR=tmp.name,
                       _PURGE_PROGRESS_FILE=os.path.join(tmp.name, 'progress.json'))
        self.db.session.add_all([
            api.File(id='f', orig_name='f', filename='f.enc', management_token='token', user_id='1',
                     registered_user_id=1, size=len(DATA), disk_size=len(DATA), payload_checksum=HASH, has_thumbnail=True,
                     thumbnail_checksum=HASH, thumbnail_e2e_checksum=HASH),
            api.Note(id='n', user_id=1, encrypted_note_key='key', note_key_nonce='nonce',
                     size=len(DATA), content_version=1, content_checksum=HASH),
        ])
        self.models = (api.FileReplica, api.NoteReplica, api.ThumbnailReplica)
        for nid in (1, 2, 3, 4):
            self.db.session.add(api.StorageNode(id=nid, name=str(nid), node_type='local' if nid == 1 else 'disk',
                                                is_enabled=nid != 1))
            paths = {cat: str(Path(tmp.name) / str(nid) / cat) for cat, _ in PAYLOADS}
            if nid == 1:
                backend = self.manager._local_backend = api._LocalBackend(paths)
                backend.getmtime = Mock(return_value=0)
                self.app.config['UPLOAD_FOLDER'] = paths['files']
                self.ns.update(NOTES_DIR=paths['notes'], THUMBNAILS_DIR=paths['thumbnails'])
            else:
                backend = self.manager._backends[nid] = api._FilesystemBackend(paths)
            if nid != 4:  # C has an apparently synced row but no actual bytes.
                for cat, key in PAYLOADS:
                    Path(backend.get_path(cat, key)).write_bytes(DATA)
            common = dict(node_id=nid, status='synced', checksum=HASH, checksum_verified=True)
            self.db.session.add_all([
                api.FileReplica(file_id='f', size_bytes=len(DATA), **common),
                api.NoteReplica(note_id='n', synced_version=1, target_version=1, **common),
                *(api.ThumbnailReplica(file_id='f', thumb_type=variant, size_bytes=len(DATA), **common)
                  for variant in ('jpg', 'e2e')),
            ])
        self.db.session.commit()

    def assert_local(self, present):
        for cat, key in PAYLOADS:
            self.assertEqual(self.manager._local_backend.exists(cat, key), present, key)
        for model, count in zip(self.models, (1, 1, 2)):
            self.assertEqual(model.query.filter_by(node_id=1).count(), count if present else 0)

    def test_enabled_local_refused_even_with_stale_backend_snapshot(self):
        self.db.session.get(self.api.StorageNode, 1).is_enabled = True
        self.db.session.commit()
        response, code = self.api.admin_api_storage_purge_local()
        self.assertEqual(code, 409)
        self.assertIn('RELAY/CACHE', response.get_json()['error'])
        self.assertIn('RELAY/CACHE', self.manager.purge_local_copies()['error'])
        self.api.cleanup_local_staged_files()
        self.assert_local(True)

    def test_live_hash_promotes_size_only_replicas_before_final_recheck(self):
        for model in self.models:
            model.query.filter_by(node_id=2).update({'checksum_verified': False})
        self.db.session.commit()
        self.assertEqual(self.manager.purge_local_copies()['bytes_freed'], len(DATA) * 4)
        self.assert_local(False)
        for model in self.models:
            self.assertTrue(all(r.checksum_verified for r in model.query.filter_by(node_id=2)))

    def test_relay_purge_and_next_missing_pair_pass(self):
        result = self.manager.purge_local_copies()
        self.assertEqual(result['bytes_freed'], len(DATA) * 4)
        self.assert_local(False)
        # Even a cycle with a stale list of destination IDs must not replace
        # copies after the local node has been disabled.
        self.manager._heal_missing_file_replica_rows([1, 2, 3, 4])
        self.manager._heal_missing_thumbnail_replica_rows([1, 2, 3, 4])
        self.manager.reconcile_note_to_local = Mock()
        self.manager._reconcile_notes_unlocked()
        self.manager.reconcile_note_to_local.assert_not_called()
        self.assert_local(False)
        self.db.session.get(self.api.StorageNode, 1).is_enabled = True
        self.db.session.commit()
        self.manager._heal_missing_file_replica_rows([1, 2, 3, 4])
        self.manager._heal_missing_thumbnail_replica_rows([1, 2, 3, 4])
        self.manager.reconcile_note_to_local.return_value = None
        self.manager._reconcile_notes_unlocked()
        for model in self.models:
            self.assertEqual(model.query.filter_by(node_id=1).one().status, 'pending')

    def test_cache_purge_retires_disabled_local_rows(self):
        self.db.session.get(self.api.StorageNode, 4).is_enabled = False
        self.db.session.commit()
        self.api.cleanup_local_staged_files()
        self.assert_local(False)

    def test_local_only_files_and_thumbnails_survive_both_purges(self):
        self.db.session.get(self.api.StorageNode, 4).is_enabled = False
        for owner, size in [(None, len(DATA)), (1, 5 * 1024**3 + 1)]:
            with self.subTest(owner=owner, size=size):
                file = self.db.session.get(self.api.File, 'f')
                file.registered_user_id = owner
                file.size = size
                self.db.session.commit()
                result = self.manager.purge_local_copies()
                self.assertEqual((result['purged_files'], result['purged_thumbnails']), (0, 0))
                self.api.cleanup_local_staged_files()
                for category, key in PAYLOADS:
                    if category != 'notes':
                        self.assertTrue(self.manager._local_backend.exists(category, key), key)
                self.assertEqual(self.api.FileReplica.query.filter_by(node_id=1).count(), 1)
                self.assertEqual(self.api.ThumbnailReplica.query.filter_by(node_id=1).count(), 2)

    def test_policy_changed_after_remote_verification_keeps_local_payload(self):
        original = self.manager._purge_verified_remote_replicas

        def lower_limit(*args):
            verified = original(*args)
            if args[3] == 'files':
                self.db.session.add(self.api.AppSetting(key='remote_backup_max_gb', value='0'))
                self.db.session.commit()
            return verified

        self.manager._purge_verified_remote_replicas = lower_limit
        result = self.manager.purge_local_copies()
        self.assertEqual((result['purged_files'], result['purged_thumbnails']), (0, 0))
        self.assertTrue(self.manager._local_backend.exists('files', 'f.enc'))
        self.assertEqual(self.api.FileReplica.query.filter_by(node_id=1).count(), 1)

    def test_single_remote_requires_explicit_cache_opt_in(self):
        self.api.StorageNode.query.filter(self.api.StorageNode.id.in_((3, 4))).update({'is_enabled': False})
        self.db.session.commit()
        self.api.cleanup_local_staged_files()
        self.assert_local(True)
        with patch.dict(self.ns, get_setting=lambda key: key == 'allow_single_copy_local_purge'):
            self.assertEqual(self.manager.purge_local_copies()['bytes_freed'], 0)
            self.api.cleanup_local_staged_files()
        self.assert_local(False)

    def test_unprobed_copy_cannot_replace_a_draining_verified_node(self):
        seen = []
        original = self.manager._purge_verified_remote_replicas

        def drain(*args):
            verified = original(*args)
            seen.append(verified)
            self.db.session.get(self.api.StorageNode, 3).status = 'draining'
            self.db.session.commit()
            return verified

        self.manager._purge_verified_remote_replicas = drain
        result = self.manager.purge_local_copies()
        self.assertEqual(seen, [{2, 3}] * 4)
        self.assertEqual(sum(result['skipped_' + key] for key in ('files', 'notes', 'thumbnails')), 4)
        self.assert_local(True)

    def test_cache_recheck_uses_only_probed_nodes(self):
        for model in self.models:
            model.query.filter_by(node_id=4).update({'status': 'pending'})
        self.db.session.commit()
        original = self.manager._all_remote_nodes_verified
        seen = []

        def swap_replica(cat, item, nodes, **kwargs):
            ok = original(cat, item, nodes, **kwargs)
            seen.append((set(nodes), ok))
            rows = dict(zip(('files', 'notes', 'thumbnails'), self.models))[cat].query
            if cat == 'thumbnails':
                rows = rows.filter_by(thumb_type=kwargs['thumb_type'])
            rows.filter_by(node_id=3).update({'status': 'pending'})
            rows.filter_by(node_id=4).update({'status': 'synced'})
            self.db.session.commit()
            return ok

        self.manager._all_remote_nodes_verified = swap_replica
        self.api.cleanup_local_staged_files()
        self.assertEqual(seen, [({2, 3}, True)] * 4)
        self.assert_local(True)

    def test_local_placement_reenabled_during_verification(self):
        original = self.manager._purge_verified_remote_replicas

        def enable(*args):
            verified = original(*args)
            self.db.session.get(self.api.StorageNode, 1).is_enabled = True
            self.db.session.commit()
            return verified

        self.manager._purge_verified_remote_replicas = enable
        self.manager.purge_local_copies()
        self.assert_local(True)

    def test_stale_progress_does_not_supersede_live_worker(self):
        started, finish = threading.Event(), threading.Event()
        threads = []
        original = threading.Thread

        def capture(**kwargs):
            threads.append(original(**kwargs))
            return threads[-1]

        def slow(callback):
            started.set()
            finish.wait(5)
            return dict(purged_files=0, purged_notes=0, purged_thumbnails=0, bytes_freed=0)

        self.manager._purge_local_copies_locked = slow
        with patch.object(threading, 'Thread', capture):
            self.assertTrue(self.api.admin_api_storage_purge_local().get_json()['success'])
        try:
            self.assertTrue(started.wait(2))
            progress = self.api._read_purge_progress()
            progress['updated_at'] = time.time() - 121
            self.assertTrue(self.api._write_purge_progress(progress))
            self.assertEqual(self.api.admin_api_storage_purge_local_progress().get_json(), progress)
            self.assertEqual(self.api.admin_api_storage_purge_local()[1], 409)
            self.assertIn('ALREADY', self.manager.purge_local_copies()['error'])
            self.api.cleanup_local_staged_files()
            self.manager._local_backend.getmtime.assert_not_called()
            self.assertEqual(self.api._read_purge_progress(), progress)
        finally:
            finish.set()
            threads[0].join(3)
        self.assertEqual(self.api._read_purge_progress()['status'], 'completed')
        self.assertTrue(self.api._write_purge_progress(progress))
        self.assertEqual(self.api.admin_api_storage_purge_local_progress().get_json()['status'], 'error')

    def test_failed_start_releases_run_lock(self):
        with patch.object(threading.Thread, 'start', side_effect=RuntimeError('cannot start')):
            self.assertEqual(self.api.admin_api_storage_purge_local()[1], 500)
        self.assertEqual(self.api._read_purge_progress()['status'], 'error')
        self.assertNotIn('error', self.manager.purge_local_copies())
