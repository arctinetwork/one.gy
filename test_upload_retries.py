"""Exercise upload reservations against SQLite and temporary files, never app.py."""
import ast
import functools
import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from flask import g
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

from ios.test_backup_scope import PARTS, isolated_app


def duplicate(index):
    return IntegrityError(None, None, Exception(1062, f"Duplicate entry 'value' for key '{index}'"))


class UploadRetries(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app, cls.db, api = isolated_app()
        ns = api._sync_replace_file.__globals__
        ns.update(inspect=inspect, text=text, functools=functools)
        for prefix in ('050', '060', '073', '075', '095', '100', '170'):
            path = next(PARTS.glob(prefix + '_*.py'))
            tree = ast.parse(path.read_text())
            if prefix in ('095', '170'):
                tree.body = [item for item in tree.body if isinstance(item, ast.FunctionDef) and item.name in {
                    '_lock_live_folder_for_placement', '_find_live_folder_creation_winner',
                    '_release_trashed_folder_dedupe_tokens', '_create_folder_once'}]
            exec(compile(tree, str(path), 'exec'), ns)
        cls.ns = ns
        cls.api = SimpleNamespace(**ns)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        ctx = self.app.test_request_context('/')
        ctx.push()
        self.addCleanup(ctx.pop)
        self.db.drop_all()
        self.db.create_all()
        api = self.api
        self.user = api.User(id=1, username='owner', password_hash='')
        self.db.session.add_all([self.user, api.Folder(id=1, user_id=1, name='parent'),
                                 api.StorageNode(id=1, name='local', node_type='local'),
                                 api.StorageNode(id=2, name='remote', node_type='ssh')])
        self.db.session.commit()
        manager = type('Manager', (api._StorageManagerFiles, api._StorageManagerReplication), {})()

        manager._backend_state_snapshot = Mock(return_value=({}, None, 1, 0))

        def publish(record, source, published, *, claimed_checksum=None):
            dest = self.root / record.filename
            with dest.open('xb') as stream:
                stream.write(b'data')
            published.append((dest, os.lstat(dest)))
            manager.track_new_upload(record, {1})

        manager.store_new_upload = Mock(side_effect=publish)
        self.ns.update(storage=manager, _acquire_user_lifecycle_lock=Mock(), _release_lifecycle_lock=Mock(),
                       _acquire_folder_creation_lock=Mock(), _release_folder_creation_lock=Mock(),
                       _upload_db_lock_still_held=Mock(return_value=True),
                       _lock_live_folder_for_placement=Mock(wraps=api._lock_live_folder_for_placement))
        g.upload_key_db_lock = object()

    def record(self, uid, owner=1, **fields):
        values = dict(id=uid, filename=uid + '.enc', orig_name=uid, management_token=uid,
                      registered_user_id=owner, user_id=uid, folder_id=1 if owner else None,
                      is_temp_upload=not owner, size=4, disk_size=4, payload_checksum='a' * 64,
                      upload_idempotency_key='key')
        return self.api.File(**{**values, **fields})

    def upload(self, record):
        scope = dict(registered_user_id=record.registered_user_id, user_id=record.user_id,
                     manager_cookie=record.manager_cookie_id)
        return self.api._commit_new_upload(record, None, record.registered_user_id, scope)

    def seed(self, *rows):
        self.db.session.add_all(rows)
        self.db.session.commit()

    def sync_upload(self, mode='standard'):
        api = self.api
        g.api_user, g.device = self.user, SimpleNamespace(id='desktop', platform='linux')
        self.app.config['UPLOAD_FOLDER'] = str(self.root)
        self.ns.update(_schedule_thumbnail_bg=Mock(), _sync_uploaded_node=lambda f: {'id': f.id},
                       _acquire_finalize_quota_lock=lambda uid: True)
        manager = self.ns['storage']
        del manager.store_new_upload  # Exercise the actual parallel publisher.
        manager._app = self.app
        manager._ensure_local_backend_ready = manager._check_backends_freshness = Mock()
        manager._try_acquire_inflight_write = Mock(return_value=True)
        manager._release_inflight_write = Mock()

        class Disk(api._DiskBackend):
            @property
            def _paths(self):
                return self._directories

        local = api._LocalBackend({'files': str(self.root)})
        disk = Disk(str(self.root), str(self.root))
        manager._backend_state_snapshot.return_value = ({1: local, 2: disk}, local, 1, 0)
        (self.root / 'uploads').mkdir()
        self.local, self.disk = self.root / 'new.enc', self.root / 'uploads/new.enc'
        self.seed(api.SyncUploadSession(id='session', user_id=1, upload_id='key', file_id='new', folder_id=1, mode=mode,
                                        chunk_count=1, cipher_size=4, cipher_sha256='', parts_received='[]',
                                        expires_at=api.datetime(2030, 1, 1)))
        self.spec = dict.fromkeys(api._SYNC_META_KEYS)
        self.spec.update(session_id='session', upload_id='key', file_id='new', mode=mode, name='new',
                         folder_id=1, replace_file_id=None)
        self.digest = hashlib.sha256(b'data').hexdigest()
        self.content = self.digest if mode == 'e2ee' else hashlib.sha256(b'body').hexdigest()

    def claim(self):
        self.api._sync_claim_upload(self.spec, str(self.root / 'input'), 4, self.content, self.digest)
        self.db.session.remove()  # A new worker must see the committed claim.
        g.api_user = self.db.session.get(self.api.User, 1)

    def finish(self, data=b'next'):
        path = self.root / 'input'
        path.write_bytes(data)
        sums = (4, 4, self.content, hashlib.sha256(data).hexdigest())
        return self.api._sync_create_file(self.spec, str(path), sums, None, None)[0].status_code

    def test_standard_retry_restores_original_generation_from_disk_only(self):
        self.sync_upload()
        self.claim()
        self.disk.write_bytes(b'data')
        inode = self.disk.stat()
        self.assertEqual(self.finish(), 201)
        self.assertTrue(os.path.samestat(inode, self.disk.stat()))
        self.assertEqual(self.local.read_bytes(), b'data')
        self.assertEqual(self.api.File.query.one().payload_checksum, self.digest)
        self.assertEqual(self.api.FileReplica.query.filter_by(status='synced', checksum=self.digest).count(), 2)

    def test_standard_retry_preserves_local_copy_across_lost_lock(self):
        self.sync_upload()
        self.claim()
        self.local.write_bytes(b'data')
        inode = self.local.stat()
        self.ns['_upload_db_lock_still_held'].side_effect = [False, True]
        self.assertEqual(self.finish(), 503)
        self.assertTrue(os.path.samestat(inode, self.local.stat()))
        self.assertFalse(self.disk.exists())
        self.assertEqual(self.finish(), 201)
        self.assertEqual(self.disk.read_bytes(), b'data')

    def test_e2ee_retry_accepts_only_matching_copies(self):
        self.sync_upload('e2ee')
        self.claim()
        self.local.write_bytes(b'data')
        self.disk.write_bytes(b'junk')
        self.assertEqual(self.finish(b'data'), 409)
        self.assertEqual(self.disk.read_bytes(), b'junk')
        self.assertEqual(self.local.read_bytes(), b'data')
        self.assertEqual(self.api.File.query.count(), 0)
        self.disk.write_bytes(b'data')
        copies = [p.stat() for p in (self.local, self.disk)]
        self.assertEqual(self.finish(b'data'), 201)
        self.assertTrue(all(os.path.samestat(st, p.stat()) for st, p in zip(copies, (self.local, self.disk))))

    def test_retry_rejects_changed_content_and_redirected_copy(self):
        self.sync_upload()
        self.claim()
        self.local.write_bytes(b'data')
        original = self.content
        self.content = hashlib.sha256(b'else').hexdigest()
        self.assertEqual(self.finish(), 409)
        self.content = original
        self.disk.symlink_to(self.local)
        self.assertEqual(self.finish(), 409)
        self.assertTrue(self.disk.is_symlink())
        self.assertEqual(self.local.read_bytes(), b'data')
        self.assertEqual(self.api.File.query.count(), 0)

    def test_old_or_unrelated_claim_does_not_adopt_existing_file(self):
        self.sync_upload()
        self.claim()
        self.local.write_bytes(b'data')
        self.spec['upload_id'] = 'other'
        self.assertEqual(self.finish(), 409)
        self.spec['upload_id'] = 'key'
        self.api.SyncUploadSession.query.one().meta_json = '{}'
        self.db.session.commit()
        self.assertEqual(self.finish(), 409)
        self.assertEqual(self.local.read_bytes(), b'data')
        self.assertEqual(self.api.File.query.count(), 0)

    def test_unclaimed_matching_disk_payload_is_a_collision(self):
        self.sync_upload()
        self.disk.write_bytes(b'data')
        self.assertEqual(self.finish(b'data'), 409)
        self.assertFalse(self.local.exists())
        self.assertEqual(self.disk.read_bytes(), b'data')

    def test_live_winner_before_autoflush_or_publication(self):
        self.seed(self.record('winner'), self.api.PendingRemoteDelete(category='files', file_id='new.enc'))
        outcome, winner = self.upload(self.record('new'))
        self.assertEqual((outcome, winner.id), ('reused', 'winner'))
        self.ns['storage'].store_new_upload.assert_not_called()
        self.assertEqual(self.api.PendingRemoteDelete.query.count(), 1)
        self.ns['_release_lifecycle_lock'].assert_called_once()

    def test_guest_manager_and_session_scope(self):
        self.seed(self.record('guest', owner=None, manager_cookie_id='manager'))
        for fields in ({'manager_cookie_id': 'manager'}, {'user_id': 'guest'}):
            outcome, winner = self.upload(self.record('other', owner=None, **fields))
            self.assertEqual((outcome, winner.id), ('reused', 'guest'))
        self.assertEqual(self.upload(self.record('registered'))[0], 'committed')

    def test_guest_retry_releases_only_trashed_manager_and_session_rows(self):
        self.seed(self.record('cookie', owner=None, manager_cookie_id='manager', is_trashed=True),
                  self.record('session', owner=None, is_trashed=True),
                  self.record('unrelated', owner=None, is_trashed=True))
        saved = self.record('new', owner=None, user_id='session', manager_cookie_id='manager')
        self.assertEqual(self.upload(saved), ('committed', saved))
        for uid in ('cookie', 'session'):
            self.assertIsNone(self.db.session.get(self.api.File, uid).upload_idempotency_key)
        self.assertEqual(self.db.session.get(self.api.File, 'unrelated').upload_idempotency_key, 'key')

    def test_cross_scope_session_collision_cannot_release_guest_key(self):
        self.seed(self.record('guest', owner=None, is_trashed=True))
        self.assertEqual(self.upload(self.record('registered', user_id='guest')), ('lock_lost', None))
        self.assertEqual(self.db.session.get(self.api.File, 'guest').upload_idempotency_key, 'key')
        self.ns['storage'].store_new_upload.assert_not_called()

    def test_trashed_key_and_short_code_collision_publish_once(self):
        self.seed(self.record('trashed', is_trashed=True), self.record('other', owner=2, short_code='taken'),
                  self.api.PendingRemoteDelete(category='files', file_id='new.enc'))
        with patch.dict(self.ns, generate_short_code=lambda: 'fresh'):
            outcome, saved = self.upload(self.record('new', short_code='taken'))
        self.assertEqual((outcome, saved.short_code), ('committed', 'fresh'))
        self.assertIsNone(self.db.session.get(self.api.File, 'trashed').upload_idempotency_key)
        self.assertEqual(self.db.session.get(self.api.File, 'other').upload_idempotency_key, 'key')
        self.ns['storage'].store_new_upload.assert_called_once()
        self.ns['_upload_db_lock_still_held'].assert_called_once_with(g.upload_key_db_lock)
        self.assertEqual(self.api.PendingRemoteDelete.query.count(), 0)
        replicas = self.api.FileReplica.query.filter_by(file_id='new').order_by(self.api.FileReplica.node_id).all()
        self.assertEqual([r.status for r in replicas], ['synced', 'pending'])
        self.assertEqual(replicas[0].checksum, saved.payload_checksum)
        self.assertTrue(replicas[0].checksum_verified)

    def test_trash_retry_lost_lock_rolls_back_and_preserves_replaced_link(self):
        self.seed(self.record('trashed', is_trashed=True))

        def lose_lock(handle):
            other = self.root / 'other'
            other.write_bytes(b'other')
            other.replace(self.root / 'new.enc')
            return False

        self.ns['_upload_db_lock_still_held'].side_effect = lose_lock
        self.assertEqual(self.upload(self.record('new')), ('lock_lost', None))
        self.assertEqual((self.root / 'new.enc').read_bytes(), b'other')
        self.assertEqual(self.db.session.get(self.api.File, 'trashed').upload_idempotency_key, 'key')
        self.assertEqual(self.api.FileReplica.query.count(), 0)
        self.assertIsNone(self.db.session.get(self.api.File, 'new'))

    def test_exhausted_code_redraws_are_retryable(self):
        self.seed(self.record('other', owner=2, short_code='taken'))
        with patch.dict(self.ns, generate_short_code=lambda: 'taken'):
            self.assertEqual(self.upload(self.record('new', short_code='taken')), ('lock_lost', None))
        self.ns['storage'].store_new_upload.assert_not_called()
        self.assertEqual(self.api.File.query.count(), 1)

    def test_mariadb_short_code_redraw_for_existing_file(self):
        record = self.record('existing')
        self.seed(record)
        record.short_code = 'taken'
        flush = self.db.session.flush

        def collide():
            if record.short_code == 'taken':
                raise duplicate('file.short_code')
            flush()

        with patch.object(self.db.session, 'flush', side_effect=collide), patch.dict(
                self.ns, generate_short_code=lambda: 'fresh'):
            self.api._commit_with_short_code_retry(record)
        self.assertEqual(record.short_code, 'fresh')

    def test_mariadb_indexes_and_unrelated_integrity_errors(self):
        self.seed(self.record('winner'))
        for key in ('uq_file_upload_key_registered', 'file.uq_file_upload_key_manager', 'uq_file_upload_key_guest'):
            with patch.object(self.db.session, 'flush', side_effect=duplicate(key)):
                outcome, winner = self.upload(self.record('new'))
                self.assertEqual((outcome, winner.id), ('reused', 'winner'))
        with self.assertRaises(IntegrityError):
            self.upload(self.record('other', owner=2, management_token='winner'))
        self.ns['storage'].store_new_upload.assert_not_called()

    def create_folder(self):
        return self.api._create_folder_once(self.user, 1, 'child', False, None, 'token')

    def test_trashed_folder_retry_relocks_parent(self):
        self.seed(self.api.Folder(id=2, user_id=1, name='old', parent_id=1,
                                  client_dedupe_token='token', is_trashed=True))
        folder, existing, error = self.create_folder()
        self.assertEqual((existing, error, folder.client_dedupe_token), (False, None, 'token'))
        self.assertIsNone(self.db.session.get(self.api.Folder, 2).client_dedupe_token)
        self.assertEqual(self.ns['_lock_live_folder_for_placement'].call_count, 2)
        self.ns['_release_folder_creation_lock'].assert_called_once()

    def test_folder_mariadb_race_at_early_flush(self):
        winner = self.api.Folder(id=2, user_id=1, name='winner', parent_id=1, client_dedupe_token='token')
        self.seed(winner)
        lookup = Mock(side_effect=[None, winner])
        with patch.dict(self.ns, _find_live_folder_creation_winner=lookup,
                        touch_folder=Mock(side_effect=duplicate('uq_folder_dedupe_sibling'))):
            self.assertEqual(self.create_folder(), (winner, True, None))
        self.assertEqual(self.api.Folder.query.count(), 2)
