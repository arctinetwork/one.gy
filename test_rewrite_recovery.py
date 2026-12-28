"""Fault injection against temporary payloads and an in-memory database only."""
import ast
import functools
import hashlib
import io
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.parse
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from cryptography.fernet import Fernet
from flask import g, session
from sqlalchemy import inspect

from ios.test_backup_scope import HEADER, PART, isolated_app, PARTS


def digest(data):
    return hashlib.sha256(data).hexdigest()


class RewriteRecovery(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app, cls.db, api = isolated_app()
        ns = api._sync_replace_file.__globals__
        ns.update(time=time, functools=functools, inspect=inspect)
        for prefix in ('045', '050', '060', '072', '073', '074', '100', '120', '130', '180', '200', '377'):
            path = next(PARTS.glob(prefix + '_*.py'))
            tree = ast.parse(path.read_text())
            if prefix in ('100', '180', '200', '377'):
                tree.body = [item for item in tree.body if isinstance(item, ast.FunctionDef)
                             and not item.decorator_list and item.name.startswith('_')]
            exec(compile(tree, str(path), 'exec'), ns)
        ns.update(_REWRITE_PENDING_ERROR='pending', _acquire_user_lifecycle_lock=Mock(),
                  _acquire_finalize_quota_lock=api._acquire_finalize_quota_lock,
                  _release_lifecycle_lock=Mock(), _backup_read_only=lambda folder: False,
                  _quota_bytes_for_file=lambda f: f.disk_size, _schedule_thumbnail_bg=Mock(),
                  _sync_publish_replaced_thumbnail=Mock(), _sync_file_node=lambda f: {'id': f.id})
        cls.app.secret_key = os.urandom(32)
        ns.update(urllib=urllib, fernet=Fernet(Fernet.generate_key()), _UPLOAD_QUOTA_FLOCK_WAIT_SECONDS=1,
                  _UPLOAD_MULTIPART_OVERHEAD_BYTES=10 * 1024 * 1024, SESSION_MAX_AGE=api.timedelta(days=1),
                  _acquire_user_quota_lock=Mock(), _refresh_quota_snapshot=Mock(), delete_thumbnail_from_disk=Mock(),
                  _current_session_user=lambda: g.api_user if session.get('logged_in_user_id') else None,
                  _file_share_password_ok=lambda file, owner: True, _e2e_file_has_non_owner_key=lambda file: True,
                  domain='example.invalid', file_ops_rate_limit=None, _acquire_file_lifecycle_lock=Mock(),
                  finalize_reserved_download=Mock(), format_bytes_for_filesize=str)
        for prefix, names in [('190', None), ('260', {'encrypt_file_chunked', 'decrypt_file_chunked'}),
                              ('115', {'_file_payload_delete_keys'}),
                              ('180', {'make_file_public', 'make_file_private'}),
                              ('310', {'download_encrypted', 'regenerate_file_link'}), ('320', {'_current_user_owns_file'})]:
            path = next(PARTS.glob(prefix + '_*.py'))
            tree = ast.parse(path.read_text())
            if names:
                tree.body = [item for item in tree.body if isinstance(item, ast.FunctionDef) and item.name in names]
            exec(compile(tree, str(path), 'exec'), ns)
        cls.ns = ns
        cls.api = SimpleNamespace(**ns)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.app.config['UPLOAD_FOLDER'] = tmp.name
        ctx = self.app.test_request_context('/')
        ctx.push()
        self.addCleanup(ctx.pop)
        self.db.drop_all()
        self.db.create_all()
        self.db.session.add(self.api.User(id=1, username='owner', password_hash=''))
        self.db.session.commit()
        g.api_user = self.db.session.get(self.api.User, 1)
        g.device = SimpleNamespace(id='test', platform='linux')
        backend = self.api._LocalBackend({'files': tmp.name, 'notes': tmp.name})
        manager = type('Storage', (self.api._StorageManagerFiles, self.api._StorageManagerNotesThumbnails), {})()
        manager._local_backend = backend
        manager._require_local_backend = lambda: backend
        manager._sha256_file = self.api._sha256_file
        manager._local_integrity_signature = self.api._StorageManagerReads._local_integrity_signature
        manager._local_integrity_cache_lock = threading.Lock()
        manager._local_integrity_cache = {}
        manager._reset_remote_file_replicas_pending = Mock()
        manager.queue_file_replication = Mock()
        manager._invalidate_note_cache = Mock()
        manager.store_file = lambda filename, source: os.replace(source, self.root / filename)
        manager.stage_payload_deletes = Mock(return_value=[])
        manager.purge_staged_locals = Mock()
        manager._delete_thumbnail_by_basename = Mock()
        manager.get_file_path = lambda filename, **kw: str(self.root / filename)
        self.ns['create_work_dir'] = lambda prefix: tempfile.mkdtemp(prefix=prefix, dir=tmp.name)
        self.ns['check_and_increment_download'] = Mock(return_value=(True, None))
        manager._local_payload_corroborated = Mock(return_value=True)
        self.ns['storage'] = self.storage = manager
        self.ns['NOTES_DIR'] = tmp.name
        self.live = self.file('a')
        self.path = self.root / 'a.enc'

    def file(self, fid):
        row = self.api.File(id=fid, orig_name=fid, filename=fid+'.enc', user_id='session',
                            registered_user_id=1, is_temp_upload=False, size=3, disk_size=3,
                            management_token=fid, payload_checksum=digest(b'old'))
        self.db.session.add(row)
        self.db.session.commit()
        (self.root / row.filename).write_bytes(b'old')
        return row

    def replace(self, version=1, required=True):
        spec, err = self.api._sync_parse_spec(dict(mode='standard', upload_id='upload', replace_file_id='a',
                                                  base_content_version=version, require_version=required))
        self.assertIsNone(err)
        incoming = self.root / 'incoming'
        incoming.write_bytes(b'new')
        return self.api._sync_replace_file(spec, str(incoming), (3, 3, digest(b'new'), digest(b'new')), None, None)[0]

    def test_share_rotation_invalidates_id_bound_envelopes_and_inflight_replacements(self):
        self.live.is_e2e_encrypted = True
        self.live.encrypted_meta, self.live.meta_nonce = 'bound-to-a', 'nonce'
        self.live.encrypted_file_key = 'owner-key'
        self.db.session.commit()
        version = self.api._snapshot_file_version(self.live, 3)
        version_id = version.id
        for state in ('open', 'committed'):
            self.db.session.add(self.api.SyncUploadSession(
                user_id=1, file_id='a', upload_id=state, state=state, mode='e2ee',
                replace_file_id='a', committed_file_id='a' if state == 'committed' else None,
                chunk_count=1, cipher_size=3, cipher_sha256=digest(b'old'), expires_at=datetime(2030, 1, 1)))
        self.db.session.commit()
        session['logged_in_user_id'] = 1
        result = self.api.regenerate_file_link('a')
        new_id = result.json['new_id']
        current = self.db.session.get(self.api.File, new_id)
        self.assertEqual((self.root / current.filename).read_bytes(), b'old')
        self.assertEqual(self.db.session.get(self.api.File, version_id).version_of_id, new_id)
        for row in (current, version):
            self.assertIsNone(row.encrypted_meta)
            self.assertIsNone(row.meta_nonce)
            self.assertEqual(row.encrypted_file_key, 'owner-key')
        self.assertEqual(self.api.SyncUploadSession.query.filter_by(upload_id='open').one().state, 'aborted')
        done = self.api.SyncUploadSession.query.filter_by(upload_id='committed').one()
        self.assertEqual((done.file_id, done.committed_file_id, done.replace_file_id), (new_id,) * 3)
        self.assertEqual(self.api.SyncTombstone.query.one().object_id, 'a')
        self.assertGreater(current.change_seq, self.api.SyncTombstone.query.one().change_seq)

    def test_conversion_cannot_overwrite_a_newer_editor_save_or_its_history(self):
        source = self.root / 'source'
        source.write_bytes(b'old')
        _, self.live.payload_checksum = self.api.encrypt_file_chunked(str(source), str(self.path))
        self.live.disk_size = self.path.stat().st_size
        self.db.session.commit()
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess.update(logged_in_user_id=1, auth_at=time.time())
        original = client.get('/file/a/preview', buffered=True)
        revision = {'X-File-Revision': original.headers['X-File-Revision']}
        self.assertEqual(client.post('/file/a/save-content', headers=revision, data=b'other tab').status_code, 200)
        versions = self.api.File.query.filter_by(version_of_id='a')
        self.assertEqual(versions.count(), 1)
        for headers, status in [({}, 428), (revision, 409)]:
            result = client.post('/f/a/make-private', headers=headers, data={
                'file': (io.BytesIO(HEADER + PART), 'file'), 'encrypted_file_key': 'owner-key',
                'file_key_nonce': 'new', 'encrypted_name': 'name', 'name_nonce': 'nonce'})
            self.assertEqual(result.status_code, status, result.data)
            self.assertEqual(client.get('/file/a/preview', buffered=True).data, b'other tab')
            self.assertEqual(versions.count(), 1)
        self.storage.stage_payload_deletes.assert_not_called()

    def test_make_public_rechecks_revision_after_upload(self):
        self.live.is_public = self.live.is_e2e_encrypted = True
        self.db.session.commit()
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess.update(logged_in_user_id=1, auth_at=time.time())
        source = client.get('/f/a/encrypted?preview=1', buffered=True)
        headers = {'X-File-Revision': source.headers['X-File-Revision']}
        self.assertEqual(client.post('/f/a/make-public', data={'file': (io.BytesIO(b'old'), 'a')}).status_code, 428)

        def rename():
            self.live.orig_name = 'renamed'
            self.db.session.commit()

        with patch.dict(self.ns, _refresh_quota_snapshot=rename):
            result = client.post('/f/a/make-public', headers=headers, data={'file': (io.BytesIO(b'old'), 'a')})
        self.assertEqual(result.status_code, 409, result.data)
        self.assertTrue(self.live.is_e2e_encrypted)
        self.assertEqual(self.live.content_version, 1)
        self.assertEqual(self.path.read_bytes(), b'old')
        self.assertFalse(self.api._staged_rewrite_pending(self.live))

    def test_both_mode_conversions_advance_revision_and_clear_metadata(self):
        self.live.is_public = self.live.is_e2e_encrypted = True
        self.live.max_downloads = 1
        self.live.encrypted_meta, self.live.meta_nonce = 'old', 'nonce'
        self.db.session.commit()
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess['logged_in_user_id'] = 1
            sess['auth_at'] = time.time()
        before = self.live.change_seq
        source = client.get('/f/a/encrypted?preview=1', buffered=True)
        self.assertEqual(source.data, b'old')
        self.ns['check_and_increment_download'].assert_not_called()
        public = client.post('/f/a/make-public', headers={'X-File-Revision': source.headers['X-File-Revision']},
                             data={'file': (io.BytesIO(b'plain'), 'file')})
        self.assertEqual(public.status_code, 200, public.data)
        self.assertEqual((self.live.content_version, self.live.encrypted_meta, self.live.meta_nonce), (2, None, None))
        self.assertGreater(self.live.change_seq, before)
        self.live.encrypted_meta, self.live.meta_nonce = 'legacy', 'nonce'
        self.db.session.commit()
        before = self.live.change_seq
        self.assertIsNone(self.live.pending_delete_at)
        plain = client.get('/file/a/preview', buffered=True)
        self.assertEqual(plain.data, b'plain')
        private = client.post('/f/a/make-private', headers={'X-File-Revision': plain.headers['X-File-Revision']}, data={
            'file': (io.BytesIO(HEADER + PART), 'file'), 'encrypted_file_key': 'owner-key',
            'file_key_nonce': 'new', 'encrypted_name': 'name', 'name_nonce': 'nonce'})
        self.assertEqual(private.status_code, 200, private.data)
        self.assertEqual((self.live.content_version, self.live.encrypted_meta, self.live.meta_nonce), (3, None, None))
        self.assertGreater(self.live.change_seq, before)

    def test_drive_editor_rejects_stale_or_missing_revision(self):
        source = self.root / 'plain'
        source.write_bytes(b'old')
        _, self.live.payload_checksum = self.api.encrypt_file_chunked(str(source), str(self.path))
        self.live.disk_size = self.path.stat().st_size
        self.db.session.commit()
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess['logged_in_user_id'] = 1
            sess['auth_at'] = time.time()
        preview = client.get('/file/a/preview')
        self.assertEqual(preview.data, b'old')
        headers = {'X-File-Revision': preview.headers['X-File-Revision']}
        url = '/file/a/save-content'
        self.assertEqual(client.post(url, data=b'blind').status_code, 428)
        saved = client.post(url, headers=headers, data=b'first')
        self.assertEqual(saved.status_code, 200, saved.data)
        self.assertEqual(client.post(url, headers=headers, data=b'other tab').status_code, 409)
        self.assertEqual(client.get('/file/a/preview').data, b'first')
        again = client.post(url, headers={'X-File-Revision': saved.json['revision']}, data=b'second')
        self.assertEqual(again.status_code, 200, again.data)
        self.assertEqual(client.get('/file/a/preview').data, b'second')

    def test_owner_preview_never_reserves_a_download(self):
        self.live.is_temp_upload = self.live.is_e2e_encrypted = self.live.is_public = True
        self.live.max_downloads = 1
        self.db.session.commit()
        url = '/f/a/encrypted?preview=1'
        owner = self.app.test_client()
        with owner.session_transaction() as sess:
            sess['logged_in_user_id'] = 1
            sess['auth_at'] = time.time()
        self.assertEqual(owner.get(url, buffered=True).data, b'old')
        self.ns['check_and_increment_download'].assert_not_called()
        self.assertEqual(self.app.test_client().get(url, buffered=True).data, b'old')
        self.assertEqual(owner.get('/f/a/encrypted', buffered=True).data, b'old')
        self.assertEqual(self.ns['check_and_increment_download'].call_count, 2)

    def test_guest_encrypted_editor_conflict(self):
        self.live.registered_user_id = None
        self.live.is_temp_upload = self.live.is_e2e_encrypted = self.live.is_public = True
        self.live.manager_cookie_id = 'manager'
        self.db.session.commit()
        client = self.app.test_client()
        client.set_cookie('onegy_manager', 'manager')
        preview = client.get('/f/a/encrypted?preview=1', buffered=True)
        self.ns['check_and_increment_download'].assert_not_called()
        headers = {'X-File-Revision': preview.headers['X-File-Revision']}

        def save():
            return client.post('/file/a/save-content', headers=headers, data={
                'file': (io.BytesIO(HEADER + PART), 'payload'), 'original_size': '1',
                'encrypted_file_key': 'wrapped', 'file_key_nonce': 'nonce'})

        first = save()
        self.assertEqual(first.status_code, 200, first.data)
        self.assertNotEqual(first.json['revision'], headers['X-File-Revision'])
        self.assertEqual(save().status_code, 409)
        self.assertEqual(self.path.read_bytes(), HEADER + PART)
        self.assertEqual(self.api.File.query.count(), 1)

    def test_pending_save_blocks_the_next_generation_until_recovery(self):
        with patch.object(self.storage, 'finalize_staged_file', side_effect=OSError('swap failed')):
            self.assertEqual(self.replace().status_code, 503)
        self.assertEqual(self.live.content_version, 2)
        stage = self.root / 'a.enc.new'
        self.assertEqual(stage.read_bytes(), b'new')
        self.assertEqual(self.path.read_bytes(), b'old')
        self.assertEqual(self.replace(2).status_code, 503)
        self.assertEqual(stage.read_bytes(), b'new')
        requeue = set()
        self.api._startup_recover_staged_files(requeue)
        self.assertEqual(requeue, {'a'})
        self.assertFalse(self.api._staged_rewrite_pending(self.live))
        self.assertEqual(self.path.read_bytes(), b'new')
        self.assertEqual(self.replace(2).status_code, 200)

    def test_fsync_failure_preserves_file_and_note_evidence(self):
        for kind in ('file', 'note'):
            name = 'a.enc' if kind == 'file' else 'note'
            for suffix in ('new', 'meta', 'committed'):
                (self.root / (name+'.'+suffix)).write_bytes(b'new')
            with patch.dict(self.ns, _fsync_path=Mock(side_effect=OSError('EIO'))):
                with self.assertRaises(OSError):
                    getattr(self.storage, 'finalize_staged_'+kind)(name)
            for suffix in ('meta', 'committed'):
                self.assertTrue((self.root / (name+'.'+suffix)).exists())

    def test_startup_fsync_failure_does_not_discard_evidence(self):
        for suffix in ('new', 'meta', 'committed'):
            (self.root / ('a.enc.'+suffix)).write_bytes(b'old')
        with patch.dict(self.ns, _fsync_path=Mock(side_effect=OSError('EIO'))):
            self.api._startup_recover_staged_files(set())
        self.assertTrue(self.api._staged_rewrite_pending(self.live))
        requeue = set()
        self.api._startup_recover_staged_files(requeue)
        self.assertEqual(requeue, {'a'})
        self.assertFalse(self.api._staged_rewrite_pending(self.live))

    def test_unreadable_staging_is_not_overwritten(self):
        with patch('os.lstat', side_effect=OSError('EIO')):
            self.assertTrue(self.api._staged_rewrite_pending(self.live))

    def test_range_pins_the_checked_inode(self):
        with self.api._sync_open_range(self.path, 3, digest(b'old')) as handle:
            other = self.root / 'replacement'
            other.write_bytes(b'new')
            other.replace(self.path)
            self.assertEqual(b''.join(self.api._sync_iter_range(handle, 1, 2)), b'ld')
        with self.assertRaises(ValueError):
            self.api._sync_open_range(self.path, 3, digest(b'old'))

    def test_required_snapshot_rejects_quota_failure(self):
        g.api_user.storage_limit_gb = 3 / 1024**3
        self.db.session.commit()
        response = self.replace(required='true')
        self.assertEqual(response.json['code'], 'version_unavailable')
        self.assertEqual(self.path.read_bytes(), b'old')
        self.assertEqual(self.live.content_version, 1)
        self.assertEqual(self.replace(required=False).status_code, 200)

    def test_required_snapshot_rejects_missing_or_damaged_local_copy(self):
        self.path.write_bytes(b'bad')
        self.assertEqual(self.replace().status_code, 409)
        self.path.unlink()
        self.assertEqual(self.replace().status_code, 409)
        self.assertEqual(self.api.File.query.count(), 1)
        self.assertEqual(self.live.content_version, 1)

    def test_resume_keeps_required_version(self):
        s = SimpleNamespace(id='retry-session', upload_id='retry', file_id='a', folder_id=None, replace_file_id='a',
                            mode='standard', base_content_version=1, meta_json=json.dumps({'require_version': True}))
        self.assertTrue(self.api._sync_session_spec(s)['require_version'])
        self.assertEqual(self.api._sync_session_spec(s)['session_id'], s.id)
        self.assertEqual(self.replace().status_code, 200)
        version = self.api.File.query.filter_by(version_of_id='a').one()
        self.assertEqual((self.root / version.filename).read_bytes(), b'old')
        self.assertEqual(self.path.read_bytes(), b'new')

    def test_incremental_note_pass_resumes_after_equal_timestamps(self):
        self.db.session.add(self.api.AppSetting(key='startup_note_reconcile_at', value='1'))
        for nid in ('a', 'b', 'c'):
            self.db.session.add(self.api.Note(id=nid, user_id=1, created_at=datetime(2022, 1, 1),
                                              encrypted_note_key='test', note_key_nonce='test'))
        self.db.session.commit()
        self.storage.queue_note_replication = Mock(return_value={'remote_reset': 0})
        with patch.dict(self.ns, STARTUP_RECONCILE_MAX_ROWS=2):
            self.api._startup_reconcile_note_state()
            self.api._startup_reconcile_note_state()
        self.assertEqual([c.args[0] for c in self.storage.queue_note_replication.call_args_list], ['a', 'b', 'c'])

    def test_one_failed_row_does_not_undo_prior_repairs_or_move_watermark(self):
        second = self.file('b')
        self.live.payload_checksum = second.payload_checksum = None
        self.db.session.commit()
        self.storage.get_file_path = Mock(side_effect=[str(self.path), RuntimeError('read error')])
        requeue = set()
        self.api._startup_reconcile_file_disk_state(requeue)
        self.assertEqual(requeue, {'a'})
        self.assertEqual(self.live.payload_checksum, digest(b'old'))
        self.assertIsNone(second.payload_checksum)
        self.assertIsNone(self.db.session.get(self.api.AppSetting, 'startup_file_state_reconcile_at'))
