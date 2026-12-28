"""In-memory DB, temporary thumbnails and locks, no configured backends."""
import ast
import fcntl
import functools
import hashlib
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from cryptography.fernet import Fernet
from flask import has_app_context, request
from sqlalchemy import event, update
from sqlalchemy.dialects import mysql

from ios.test_backup_scope import PARTS, isolated_app


class RemoteDeleteSafety(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app, cls.db, api = isolated_app()
        ns = api._sync_replace_file.__globals__
        ns.update(fcntl=fcntl, functools=functools, time=time, update=update,
                  has_app_context=has_app_context, fernet=Fernet(Fernet.generate_key()),
                  _json_object_body=lambda: request.get_json())
        for prefix in ('050', '060', '071', '072', '073', '074', '077', '079', '240'):
            path = next(PARTS.glob(prefix + '_*.py'))
            tree = ast.parse(path.read_text())
            if prefix == '240':
                tree.body = [item for item in tree.body if isinstance(item, ast.Assign) or
                             isinstance(item, ast.FunctionDef) and
                             (item.name.startswith('_storage_') or item.name == 'admin_api_storage_nodes_update')]
                for item in tree.body:
                    if isinstance(item, ast.FunctionDef):
                        item.decorator_list = []
            exec(compile(tree, str(path), 'exec'), ns)
        cls.ns = ns
        cls.api = SimpleNamespace(**ns)
        cls.Manager = type('Manager', (cls.api._StorageManagerInit, cls.api._StorageManagerReads,
                                       cls.api._StorageManagerFiles, cls.api._StorageManagerNotesThumbnails,
                                       cls.api._StorageManagerScrub, cls.api._StorageManagerNodeAdmin), {})

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        ctx = self.app.app_context()
        ctx.push()
        self.addCleanup(ctx.pop)
        self.db.drop_all()
        self.db.create_all()
        self.manager = self.Manager(self.app)
        self.manager._check_backends_freshness = Mock()
        self.manager._bump_backends_version = Mock()
        self.manager.refresh_backends = Mock()
        self.manager.invalidate_tracked_storage_breakdowns = Mock()
        self.manager._local_backend = self.api._LocalBackend({'thumbnails': tmp.name})
        self.manager._sha256_file = self.api._sha256_file
        self.ns.update(storage=self.manager, _advisory_lock_dir=lambda: tmp.name, THUMBNAILS_DIR=tmp.name)
        self.manager._backends = {1: Mock(), 2: Mock()}
        for nid in self.manager._backends:
            node = self.api.StorageNode(id=nid, name=str(nid), node_type='s3')
            node.set_config({'bucket': str(nid), 'prefix': 'old'})
            self.db.session.add(node)
        self.db.session.commit()

    def queue(self, targets='[1, 2]', deleted='[]', generation='old', **kwargs):
        self.db.session.add(self.api.PendingRemoteDelete(category='files', file_id='key.enc',
                            target_node_ids=targets, deleted_node_ids=deleted, generation=generation, **kwargs))
        self.db.session.commit()

    def update_node(self, **config):
        with self.app.test_request_context('/', method='PUT', json={'config': config}):
            return self.app.make_response(self.api.admin_api_storage_nodes_update(1))

    def remove_during_delete(self, *, force=False, manifest=None):
        acquire = self.manager._acquire_node_drain_lock

        def during_drain(node_id, timeout):
            node = self.db.session.get(self.api.StorageNode, node_id)
            self.assertEqual((node.status, node.is_enabled), ('draining', False))
            with self.app.app_context():
                self.manager._queue_remote_delete('files', 'late.enc')
                self.manager.stage_payload_deletes(['storage://notes/late-note'])
                self.db.session.commit()
            return acquire(node_id, timeout)

        self.manager.check_node_exclusive_data = Mock(return_value={})
        self.manager._unverified_removal_files = Mock(return_value=[])
        self.manager._read_backends_version = Mock(return_value=1)
        self.manager._close_backend_set = Mock()
        self.manager._acquire_node_drain_lock = during_drain
        with patch.dict(os.environ, STORAGE_REMOVED_NODE_MANIFEST=str(manifest or self.root / 'removed.jsonl')):
            self.manager.remove_node(1, force=force)

    def test_deletes_queued_during_drain_refuse_removal_and_restore_node(self):
        node = self.db.session.get(self.api.StorageNode, 1)
        node.status = 'online'
        self.db.session.add(self.api.FileReplica(file_id='keep', node_id=1, status='pending'))
        self.db.session.commit()
        with self.assertRaisesRegex(ValueError, '2 pending remote delete'):
            self.remove_during_delete()
        self.assertEqual((node.status, node.is_enabled), ('online', True))
        self.assertEqual(self.api.FileReplica.query.one().node_id, 1)
        self.assertEqual({r.file_id for r in self.manager._pending_deletes_targeting(1)}, {'late.enc', 'late-note'})
        self.manager._bump_backends_version.assert_not_called()

    def test_force_manifest_includes_deletes_queued_during_drain_once(self):
        self.queue(targets='[1]')
        self.queue(targets='[1, 2]', deleted='[1]')
        manifest = self.root / 'removed.jsonl'
        self.remove_during_delete(force=True, manifest=manifest)
        self.assertIsNone(self.db.session.get(self.api.StorageNode, 1))
        record = json.loads(manifest.read_text())
        self.assertEqual(record['node_id'], 1)
        self.assertCountEqual([r['file_id'] for r in record['outstanding_deletes']],
                              ['key.enc', 'late.enc', 'late-note'])

    def test_force_manifest_failure_after_drain_restores_node(self):
        with self.assertRaisesRegex(ValueError, 'FORCE REMOVAL REFUSED'):
            self.remove_during_delete(force=True, manifest=self.root)  # directory, not writable as a file
        self.assertTrue(self.db.session.get(self.api.StorageNode, 1).is_enabled)
        self.assertEqual(len(self.manager._pending_deletes_targeting(1)), 2)
        self.manager._bump_backends_version.assert_not_called()

    def test_queue_and_final_removal_use_ordered_current_reads(self):
        # SQLite ignores row locks. Inspect the same ORM statements as compiled for InnoDB.
        locks = []

        def capture(state):
            if state.is_select:
                sql = str(state.statement.compile(dialect=mysql.dialect()))
                if sql.endswith(('LOCK IN SHARE MODE', 'FOR UPDATE')):
                    locks.append(sql)

        session = self.db.session()
        event.listen(session, 'do_orm_execute', capture)
        self.addCleanup(event.remove, session, 'do_orm_execute', capture)
        self.manager._queue_remote_delete('files', 'one.enc')
        session.rollback()
        self.manager.stage_payload_deletes(['storage://files/two.enc'])
        session.rollback()
        with self.assertRaisesRegex(ValueError, 'pending remote delete'):
            self.remove_during_delete()
        self.assertEqual(len(locks), 4)
        for sql in locks[:2]:
            self.assertRegex(sql, r'ORDER BY storage_node.id( ASC)? LOCK IN SHARE MODE$')
        self.assertRegex(locks[2], r'ORDER BY storage_node.id( ASC)? FOR UPDATE$')
        self.assertRegex(locks[3], r'ORDER BY pending_remote_delete.id( ASC)? LOCK IN SHARE MODE$')

    def test_location_refuses_parked_disabled_and_legacy_pending_targets(self):
        node = self.db.session.get(self.api.StorageNode, 1)
        node.is_enabled = False
        for targets in ('[1, 2]', None, '[]', 'invalid'):
            with self.subTest(targets=targets):
                self.queue(targets=targets, deleted='[2]', retry_count=self.manager.DEFERRED_DELETE_MAX_RETRIES)
                response = self.update_node(prefix='old ')
                self.assertEqual(response.status_code, 409)
                self.assertIn('PENDING', response.json['error'])
                self.assertEqual(node.get_config()['prefix'], 'old')
                self.api.PendingRemoteDelete.query.delete()
        self.manager.refresh_backends.assert_not_called()

    def test_ssh_path_blocked_but_password_rotation_allowed(self):
        node = self.db.session.get(self.api.StorageNode, 1)
        node.node_type = 'ssh'
        node.set_config({'hostname': 'example.invalid', 'auth_method': 'password', 'host_key': 'pinned'})
        self.queue(targets='[1]')
        self.assertEqual(self.update_node(remote_path='/other').status_code, 409)
        self.assertEqual(self.update_node(password='changed').status_code, 200)
        self.assertNotIn('remote_path', node.get_config())

    def test_location_allows_credentials_and_completed_or_unrelated_targets(self):
        self.queue()
        self.assertEqual(self.update_node(access_key='changed').status_code, 200)
        self.api.PendingRemoteDelete.query.one().deleted_node_ids = '[1]'
        self.queue(targets='[2]')
        self.assertEqual(self.update_node(prefix='new').status_code, 200)
        self.assertEqual(self.db.session.get(self.api.StorageNode, 1).get_config()['prefix'], 'new')

    def test_tombstone_cleared_between_targets_stops_delete_even_without_marker(self):
        self.queue(generation=None)
        first, second = self.manager._backends.values()

        def cancel(category, key):
            self.api._clear_pending_remote_deletes_for(category, [key])
            self.db.session.commit()

        first.delete.side_effect = cancel
        self.manager.process_pending_remote_deletes()
        first.delete.assert_called_once_with('files', 'key.enc')
        second.delete.assert_not_called()
        self.assertEqual(self.api.PendingRemoteDelete.query.count(), 0)
        self.assertFalse(self.manager._inflight_writes)

    def test_recreated_key_checked_after_second_fence_with_fresh_transaction(self):
        self.queue()
        first, second = self.manager._backends.values()
        acquire = self.manager._try_acquire_inflight_write
        transactions = []
        checks = []
        generation = self.manager._current_delete_generation

        def check(category, key):
            checks.append((self.manager._is_inflight_write(category, key, len(transactions)),
                           self.db.session().get_transaction() is not transactions[-1]))
            return generation(category, key)

        def recreate(category, key, nid):
            acquired = acquire(category, key, nid)
            transactions.append(self.db.session().get_transaction())
            if nid == 2:
                with self.app.app_context():
                    self.db.session.add(self.api.File(id='key', filename=key, orig_name='new',
                                                       user_id='owner', management_token='unique'))
                    self.db.session.commit()
            return acquired

        with patch.object(self.manager, '_try_acquire_inflight_write', side_effect=recreate), \
                patch.object(self.manager, '_current_delete_generation', side_effect=check):
            self.manager.process_pending_remote_deletes()
        first.delete.assert_called_once_with('files', 'key.enc')
        second.delete.assert_not_called()
        self.assertEqual(len(transactions), 2)
        self.assertEqual(checks, [(True, True), (True, True)])
        self.assertEqual(self.api.PendingRemoteDelete.query.count(), 0)
        self.assertFalse(self.manager._inflight_writes)

    def test_legacy_tombstone_cannot_delete_a_live_key(self):
        self.db.session.add(self.api.File(id='key', filename='key.enc', orig_name='file',
                                          user_id='owner', management_token='unique'))
        self.queue(generation=None)
        self.manager.process_pending_remote_deletes()
        for backend in self.manager._backends.values():
            backend.delete.assert_not_called()
        self.assertEqual(self.api.PendingRemoteDelete.query.count(), 0)

    def test_replaced_tombstone_does_not_receive_old_progress(self):
        self.queue()
        first, second = self.manager._backends.values()

        def replace(category, key):
            self.api.PendingRemoteDelete.query.one().generation = 'new'
            self.db.session.commit()

        first.delete.side_effect = replace
        self.manager.process_pending_remote_deletes()
        first.delete.assert_called_once_with('files', 'key.enc')
        second.delete.assert_not_called()
        row = self.api.PendingRemoteDelete.query.one()
        self.assertEqual((row.generation, row.deleted_node_ids), ('new', '[]'))

    def test_generation_failure_defers_without_spending_retries(self):
        self.queue()
        first, second = self.manager._backends.values()
        with patch.object(self.manager, '_current_delete_generation', side_effect=[None, RuntimeError('db')]):
            self.manager.process_pending_remote_deletes()
        first.delete.assert_called_once_with('files', 'key.enc')
        second.delete.assert_not_called()
        row = self.api.PendingRemoteDelete.query.one()
        self.assertEqual((row.deleted_node_ids, row.retry_count), ('[1]', 0))
        self.assertFalse(self.manager._inflight_writes)

    def test_unknown_cache_refused_until_checksum_recorded(self):
        data = b'cached bytes'
        for ext in ('jpg', 'e2e'):
            cache = self.root / f'.cache_key.{ext}'
            cache.write_bytes(data)
            self.assertIsNone(self.manager._load_stored_thumbnail('key', ext == 'e2e'))
            self.assertEqual(cache.read_bytes(), data)
        checksum = hashlib.sha256(data).hexdigest()
        self.db.session.add(self.api.File(id='key', filename='key.enc', orig_name='file', user_id='owner',
                                          management_token='token', thumbnail_checksum=checksum,
                                          thumbnail_e2e_checksum=checksum))
        self.db.session.commit()
        self.assertEqual(self.manager._load_stored_thumbnail('key'), data)
        self.assertEqual(self.manager.load_thumbnail('key', is_e2e=True), data)
