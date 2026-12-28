"""In-process API tests. Never load app.py, production settings, storage or scheduler."""
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import tempfile
import threading
import time
import unicodedata
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from flask import Flask, abort, g, has_app_context, has_request_context, jsonify, request, session
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import event
from sqlalchemy.dialects.mysql import LONGTEXT


PARTS = Path(__file__).resolve().parents[1] / 'src' / 'app'
UPLOADS = '/apiv1/sync/uploads'
AUTHORIZE = '/apiv1/devices/authorize'
CREDENTIALS = dict(username='test', auth_token='test-password-proof', platform='ios',
                   device_name='Test phone', totp_code='123456', folder_id=1)
HEADER = b'\x02\x00\x00\x00\x01' + bytes(12)
PART = b'\x00\x00\x00\x11' + bytes(17)


def b64(data):
    return base64.b64encode(data).decode()


def isolated_app():
    app = Flask(__name__)
    app.config.update(TESTING=True, SQLALCHEMY_DATABASE_URI='sqlite://', MAX_CONTENT_LENGTH=1024**2)
    db = SQLAlchemy(app)
    identity = lambda view: view
    noop = lambda *args, **kwargs: None
    ns = dict(globals(), app=app, db=db, DEFAULT_USER_STORAGE_GB=1, StorageManager=noop,
              allow_registration=False, captcha_enabled=False, allow_temp_uploads=False,
              allow_api_keys=True, welcome_folder_enabled=False, allow_music=False,
              csrf=SimpleNamespace(exempt=identity), limiter=SimpleNamespace(limit=lambda *a, **kw: identity),
              get_remote_address=noop, upload_rate_limit=noop, download_rate_limit=noop)
    # Same shared namespace as app.py, only models, payload helpers and API routes.
    for prefix in ('040', '090', '100', '110', '275', '370', '375', '376', '378'):
        path = next(PARTS.glob(prefix + '_*.py'))
        exec(compile(path.read_bytes(), str(path), 'exec'), ns)

    def insert_file(record, *args, **kwargs):
        db.session.add(record)
        db.session.commit()
        return 'created', record

    ns.update(get_setting=lambda key: True, get_numeric_setting=lambda key: 60,
              _json_string_fields_valid=lambda data, fields: True, _login_lockout_status=lambda name: (False, 0),
              _find_login_user=lambda name: ns['User'].query.filter_by(username=name).first(),
              _login_requires_captcha=noop, _record_failed_login=noop, _clear_failed_login=noop,
              _totp_lockout_remaining=lambda uid: 0, _totp_is_replayed=noop, _record_failed_totp=noop,
              _user_totp=lambda user: SimpleNamespace(verify=lambda code, **kw: code == '123456'),
              _totp_try_consume=lambda uid, code: True, _clear_failed_totp=noop,
              _acquire_scoped_lock=lambda *a, **kw: object(), _release_scoped_lock=noop,
              _statvfs_free_bytes=lambda path: 1024**4, _upload_key_held=lambda scope: False,
              _log_safe=str, get_real_ip=noop,
              _e2ee_wrap_field_error=noop, _set_request_upload_cap=noop, _fsync_path=noop,
              _sync_with_upload_key=lambda key, work: work(), _acquire_finalize_quota_lock=lambda uid: True,
              _release_user_quota_lock=noop, _acquire_file_rewrite_lock=noop, _release_file_rewrite_lock=noop,
              _validate_upload_context=lambda *args: (None, None, None), _folder_ancestor_ids=lambda fid: [fid],
              _local_payload_path=lambda name: os.path.join(app.config['UPLOAD_FOLDER'], name),
              _commit_new_upload=insert_file, check_storage=noop)
    return app, db, SimpleNamespace(**ns)


class BackupScope(unittest.TestCase):
    credentials = CREDENTIALS

    @classmethod
    def setUpClass(cls):
        cls.app, cls.db, cls.api = isolated_app()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.app.config['UPLOAD_FOLDER'] = tmp.name
        self.client = self.app.test_client()
        with self.app.app_context():
            self.db.drop_all()
            self.db.create_all()
            self.api._invalidate_settings_cache()
            self.db.session.add_all([
                self.api.User(id=1, username='test', password_hash='', split_key_version=1,
                              auth_token_hash=hashlib.sha256(CREDENTIALS['auth_token'].encode()).hexdigest(),
                              two_factor_enabled=True, two_factor_secret='test'),
                self.api.User(id=2, username='other', password_hash=''),
                self.api.Folder(id=1, user_id=1, name='encrypted_folder_1', encrypted_name='ciphertext'),
                self.api.Folder(id=2, user_id=2, name='iPhone Backup'),
                self.api.Folder(id=3, user_id=1, name='iPhone Backup', is_trashed=True),
                self.api.Folder(id=4, user_id=1, name='other'),
                self.api.Folder(id=5, user_id=1, name='child', parent_id=1),
            ])
            self.db.session.commit()
        self.spec = dict(mode='e2ee', upload_id='same-retry-key', folder_id=1, chunk_count=1,
                         header_b64=b64(HEADER), cipher_size=len(HEADER + PART),
                         cipher_sha256=hashlib.sha256(HEADER + PART).hexdigest(), encrypted_name=b64(bytes(17)),
                         encrypted_file_key=b64(bytes(48)), file_key_nonce=b64(bytes(12)), name_nonce=b64(bytes(12)))

    def authorize(self, **changes):
        response = self.client.post(AUTHORIZE, json={**self.credentials, **changes})
        self.assertEqual(response.status_code, 201, response.json)
        return {'Authorization': 'Bearer ' + response.json['device_token']}

    def test_enrollment(self):
        for field in ('auth_token', 'totp_code'):
            self.assertEqual(self.client.post(AUTHORIZE, json={**self.credentials, field: 'wrong'}).status_code, 401)
        for fid in (None, 0, -1, True, 1.0, '1', 2**80, 2, 3, 4, 5, 999):
            with self.subTest(folder_id=fid):
                response = self.client.post(AUTHORIZE, json=dict(self.credentials, folder_id=fid))
                self.assertIn(response.status_code, (400, 404))
        desktop = self.authorize(platform='linux', folder_id=None)
        self.assertEqual(self.client.get('/apiv1/sync/cursor', headers=desktop).status_code, 200)

    def test_only_backup_endpoints(self):
        headers = self.authorize()
        for method, path in [('GET', 'devices/keys'), ('GET', 'me'), ('GET', 'sync/tree'), ('GET', 'files'),
                             ('GET', 'sync/files/x/content'), ('GET', 'sync/cursor'), ('POST', 'sync/files'),
                             ('POST', 'sync/files/x/trash'), ('POST', 'sync/files/x/move'),
                             ('POST', 'folders'), ('PUT', 'devices/self/scope'), ('POST', 'devices/self/unlock'),
                             ('POST', 'devices/self/web-session'), ('PATCH', 'devices/self')]:
            with self.subTest(path=path):
                response = self.client.open('/apiv1/' + path, method=method, headers=headers)
                self.assertEqual(response.status_code, 403)
        # The non-sync delete route accepts API keys only, not device tokens.
        denied = self.client.delete('/apiv1/files/x', headers=headers)
        self.assertEqual(denied.status_code, 401)
        self.assertEqual(denied.json, {'error': 'Invalid or revoked API key'})
        for change in ({'mode': 'standard'}, {'replace_file_id': 'x'}, {'base_content_version': 1},
                       {'folder_id': 4}, {'folder_id': 5},
                       {'folder_id': True}, {'folder_id': None}, {'folder_id': '1'}):
            response = self.client.post(UPLOADS, headers=headers, json={**self.spec, **change})
            self.assertEqual(response.status_code, 403)
        self.assertEqual(self.client.delete('/apiv1/devices/self', headers=headers).status_code, 204)
        self.assertEqual(self.client.post(UPLOADS, headers=headers, json=self.spec).status_code, 401)

    def test_scope_fails_closed_without_desktop_lock(self):
        headers = self.authorize()
        with self.app.app_context():
            device = self.api.Device.query.one()
            device.lock_enabled = False
            self.db.session.get(self.api.Folder, 1).is_trashed = True
            self.db.session.commit()
        self.assertEqual(self.client.post(UPLOADS, headers=headers, json=self.spec).status_code, 403)
        with self.app.app_context():
            self.db.session.get(self.api.Folder, 1).is_trashed = False
            self.api.Device.query.one().sync_scope = json.dumps({'root': True})
            self.db.session.commit()
        self.assertEqual(self.client.post(UPLOADS, headers=headers, json=self.spec).status_code, 403)
        self.assertEqual(self.client.delete('/apiv1/devices/self', headers=headers).status_code, 204)

    def set_upload_limit(self, gib):
        with self.app.app_context():
            self.db.session.merge(self.api.AppSetting(key='account_upload_max_gb', value=str(gib)))
            self.db.session.commit()
            self.api._invalidate_settings_cache('account_upload_max_gb')

    def test_large_resumable_backup(self):
        self.app.config['MAX_CONTENT_LENGTH'] = 5 * 1024**2
        self.addCleanup(self.app.config.update, MAX_CONTENT_LENGTH=1024**2)
        phone = self.authorize()
        header = b'\x02' + (27).to_bytes(4, 'big') + bytes(12)

        def record(index):
            size = (1 if index == 26 else 4) * 1024**2 + 16
            return size.to_bytes(4, 'big') + bytes([index]) * size

        digest = hashlib.sha256(header)
        for i in range(27):
            digest.update(record(i))
        spec = dict(self.spec, chunk_count=27, header_b64=b64(header), cipher_sha256=digest.hexdigest(),
                    cipher_size=len(header) + 105 * 1024**2 + 27 * 20)
        # The account limit bounds the whole upload, the HTTP limit each part.
        self.set_upload_limit(5 / 1024)
        rejected = self.client.post(UPLOADS, headers=phone, json=spec)
        self.assertEqual(rejected.status_code, 400)
        self.assertEqual(rejected.json['error'], 'File exceeds max_upload')
        self.set_upload_limit(128 / 1024)
        created = self.client.post(UPLOADS, headers=phone, json=spec)
        self.assertEqual(created.status_code, 201, created.json)
        path = UPLOADS + '/' + created.json['session_id']
        bad = self.client.put(path + '/parts/0', data=record(0), headers={**phone, 'X-Content-SHA256': '0'*64})
        self.assertEqual(bad.status_code, 400)
        for i in range(27):
            if i == 12:
                resumed = self.app.test_client().post(UPLOADS, headers=phone, json=spec)
                self.assertEqual(resumed.json['parts_received'], list(range(i)))
                self.assertEqual(resumed.json['session_id'], created.json['session_id'])
            chunk = record(i)
            sent = self.client.put(f'{path}/parts/{i}', data=chunk,
                                   headers={**phone, 'X-Content-SHA256': hashlib.sha256(chunk).hexdigest()})
            self.assertEqual(sent.status_code, 200, sent.json)
        receipt = self.client.post(path + '/complete', headers=phone, json={})
        self.assertEqual(receipt.json, {'id': created.json['file_id'], 'payload_checksum': digest.hexdigest()})

    def test_large_manifest_survives_part_782_and_resume(self):
        from sqlalchemy.dialects import mysql
        from sqlalchemy.dialects.mysql.mariadb import MariaDBDialect
        column = self.api.SyncUploadSession.__table__.c.parts_received
        for dialect in (mysql.dialect(), MariaDBDialect()):
            self.assertEqual(column.type.compile(dialect=dialect), 'LONGTEXT')
        phone = self.authorize()
        count = 782
        part_size = 4 * 1024**2 + 20
        header = b'\x02' + count.to_bytes(4, 'big') + bytes(12)
        spec = dict(self.spec, chunk_count=count, header_b64=b64(header), cipher_size=len(header) + count * part_size)
        with self.app.app_context():
            self.api.User.query.filter_by(id=1).one().storage_limit_gb = 8
            self.db.session.commit()
        self.addCleanup(self.app.config.update, MAX_CONTENT_LENGTH=self.app.config['MAX_CONTENT_LENGTH'])
        self.app.config['MAX_CONTENT_LENGTH'] = 8 * 1024**3
        self.set_upload_limit(8)
        created = self.client.post(UPLOADS, headers=phone, json=spec)
        self.assertEqual(created.status_code, 201, created.json)
        sid = created.json['session_id']
        with self.app.app_context():
            row = self.db.session.get(self.api.SyncUploadSession, sid)
            row.parts_received = json.dumps([[i, '0' * 64, part_size] for i in range(count - 1)])
            self.assertLessEqual(len(row.parts_received), 65535)
            self.db.session.commit()
        part = (part_size - 4).to_bytes(4, 'big') + bytes(part_size - 4)
        sent = self.client.put(f'{UPLOADS}/{sid}/parts/781', data=part,
                               headers={**phone, 'X-Content-SHA256': hashlib.sha256(part).hexdigest()})
        self.assertEqual(sent.status_code, 200, sent.json)
        with self.app.app_context():
            self.assertGreater(len(self.db.session.get(self.api.SyncUploadSession, sid).parts_received), 65535)
        resumed = self.client.post(UPLOADS, headers=phone, json=spec)
        self.assertEqual(resumed.json['session_id'], sid)
        self.assertEqual(resumed.json['parts_received'], list(range(count)))

    def test_moved_backup_cannot_confirm_another_destination(self):
        phone = self.authorize()
        created = self.client.post(UPLOADS, headers=phone, json=self.spec)
        path = UPLOADS + '/' + created.json['session_id']
        self.client.put(path + '/parts/0', data=PART, headers={**phone, 'X-Content-SHA256': hashlib.sha256(PART).hexdigest()})
        self.assertEqual(self.client.post(path + '/complete', headers=phone, json={}).status_code, 201)
        with self.app.app_context():
            self.api.File.query.one().folder_id = 4
            self.db.session.commit()
        for url, body in [(UPLOADS, self.spec), (path + '/complete', {})]:
            self.assertEqual(self.client.post(url, headers=phone, json=body).status_code, 404)

    def test_session_owner_and_idempotency(self):
        phone, other = self.authorize(), self.authorize()
        created = self.client.post(UPLOADS, headers=phone, json=self.spec)
        self.assertEqual(created.status_code, 201, created.json)
        path = UPLOADS + '/' + created.json['session_id']
        self.assertEqual(self.client.get(path, headers=phone).json, created.json)
        self.assertEqual(self.client.post(UPLOADS, headers=phone, json=self.spec).json, created.json)
        second = self.client.post(UPLOADS, headers=other, json=self.spec)
        self.assertNotEqual(second.json['session_id'], created.json['session_id'])
        for method, suffix in [('GET', ''), ('PUT', '/parts/0'), ('POST', '/complete'), ('DELETE', '')]:
            response = self.client.open(path + suffix, method=method, headers=other)
            self.assertEqual(response.status_code, 403)
        deleted = self.client.delete(UPLOADS + '/' + second.json['session_id'], headers=other)
        self.assertEqual(deleted.status_code, 204 if self.credentials['platform'] == 'ios' else 403)
        uploaded = self.client.put(path + '/parts/0', data=PART,
                                   headers={**phone, 'X-Content-SHA256': hashlib.sha256(PART).hexdigest()})
        self.assertEqual(uploaded.json['parts_received'], [0])
        receipt = {'id': created.json['file_id'], 'payload_checksum': self.spec['cipher_sha256']}
        self.assertEqual(self.client.post(path + '/complete', headers=phone, json={}).json, receipt)
        for retry, body in [(path + '/complete', {}), (UPLOADS, self.spec)]:
            self.assertEqual(self.client.post(retry, headers=phone, json=body).json, {'existing': True, 'node': receipt})


class MacRelay(BackupScope):
    credentials = dict(CREDENTIALS, platform='macos', device_name='Test relay')

    def stage(self, headers, **changes):
        created = self.client.post(UPLOADS, headers=headers, json={**self.spec, **changes})
        self.assertEqual(created.status_code, 201, created.json)
        path = UPLOADS + '/' + created.json['session_id']
        sent = self.client.put(path + '/parts/0', data=PART,
                               headers={**headers, 'X-Content-SHA256': hashlib.sha256(PART).hexdigest()})
        self.assertEqual(sent.status_code, 200, sent.json)
        return path

    def commit_upload(self, headers):
        path = self.stage(headers)
        response = self.client.post(path + '/complete', headers=headers, json={})
        self.assertEqual(response.status_code, 201, response.json)
        self.assertEqual(response.json, {'id': response.json['id'], 'payload_checksum': self.spec['cipher_sha256']})
        return path, response.json

    def test_no_probing_sharing_or_quota_bypass(self):
        headers = self.authorize()
        for changes in ({'file_id': str(uuid.uuid4())}, {'folder_link_share_token': 'token'}):
            response = self.client.post(UPLOADS, headers=headers, json={**self.spec, **changes})
            self.assertEqual(response.status_code, 403)
        with self.app.app_context():
            self.db.session.get(self.api.User, 1).storage_limit_gb = 0
            self.db.session.commit()
        response = self.client.post(UPLOADS, headers=headers, json=self.spec)
        self.assertEqual(response.status_code, 413)
        self.assertEqual(response.json['code'], 'quota_exceeded')

    def test_uncommitted_and_checksum_mismatch(self):
        headers = self.authorize()
        path = self.stage(headers, cipher_sha256='0'*64)
        self.assertEqual(self.client.get(path + '/replication', headers=headers).status_code, 404)
        rejected = self.client.post(path + '/complete', headers=headers, json={})
        self.assertEqual(rejected.status_code, 400)
        self.assertEqual(rejected.json['field'], 'cipher_sha256')
        self.assertEqual(self.client.get(path + '/replication', headers=headers).status_code, 404)
        with self.app.app_context():
            self.assertEqual(self.api.File.query.count(), 0)

    def test_replication_authorization(self):
        headers = self.authorize()
        path, receipt = self.commit_upload(headers)
        url = path + '/replication'
        self.assertEqual(self.client.get(url).status_code, 401)
        for other in (self.authorize(), self.authorize(platform='ios'), self.authorize(platform='linux')):
            denied = self.client.get(url, headers=other)
            self.assertEqual(denied.status_code, 403)
            self.assertNotIn(receipt['id'], denied.get_data(as_text=True))
        ios = self.authorize(platform='ios')
        ios_path, _ = self.commit_upload(ios)
        self.assertEqual(self.client.get(ios_path + '/replication', headers=ios).status_code, 403)
        self.assertEqual(self.client.get(ios_path + '/replication', headers=headers).status_code, 403)
        self.assertEqual(self.client.head(url, headers=headers).status_code, 403)
        self.assertEqual(self.client.delete(path, headers=headers).status_code, 403)
        self.assertEqual(self.client.get(url, headers=headers).status_code, 200)
        self.assertEqual(self.client.delete('/apiv1/devices/self', headers=headers).status_code, 204)
        self.assertEqual(self.client.get(url, headers=headers).status_code, 401)

    def test_replication_counts(self):
        headers = self.authorize()
        path, receipt = self.commit_upload(headers)
        url = path + '/replication'
        empty = self.client.get(url, headers=headers)
        self.assertEqual(empty.json, dict(receipt, replicas=0, verified_replicas=0, targets=0))
        self.assertTrue(empty.cache_control.no_store)
        with self.app.app_context():
            for i in range(1, 11):
                self.db.session.add(self.api.StorageNode(id=i, name='private', node_type='local', is_enabled=i != 9))
            valid = dict(file_id=receipt['id'], checksum=receipt['payload_checksum'], size_bytes=self.spec['cipher_size'],
                         status='synced', checksum_verified=True, verified_at=datetime.now(timezone.utc))
            for i, changes in enumerate([{}, {'checksum_verified': False}, {'checksum_verified': None},
                                         {'checksum': '0'*64}, {'size_bytes': 1}, {'status': 'pending'},
                                         {'status': 'error'}, {'file_id': 'other'}, {}], 1):
                self.db.session.add(self.api.FileReplica(node_id=i, **{**valid, **changes}))
            self.db.session.commit()
        self.assertEqual(self.client.get(url, headers=headers).json,
                         dict(receipt, replicas=3, verified_replicas=1, targets=9))
        with self.app.app_context():
            self.db.session.get(self.api.StorageNode, 1).is_enabled = False
            self.db.session.commit()
        self.assertEqual(self.client.get(url, headers=headers).json,
                         dict(receipt, replicas=2, verified_replicas=0, targets=8))

    def test_replication_requires_unchanged_live_upload(self):
        headers = self.authorize()
        path, receipt = self.commit_upload(headers)
        for field, value in [('folder_id', 4), ('registered_user_id', 2), ('is_trashed', True),
                             ('is_temp_upload', True), ('pending_delete_at', datetime.now(timezone.utc)),
                             ('is_e2e_encrypted', False), ('upload_idempotency_key', 'other'),
                             ('payload_checksum', '0'*64), ('disk_size', 1), ('content_version', 2)]:
            with self.subTest(field=field):
                with self.app.app_context():
                    file = self.db.session.get(self.api.File, receipt['id'])
                    previous = getattr(file, field)
                    setattr(file, field, value)
                    self.db.session.commit()
                for response in (self.client.get(path + '/replication', headers=headers),
                                 self.client.post(path + '/complete', headers=headers, json={}),
                                 self.client.post(UPLOADS, headers=headers, json=self.spec)):
                    self.assertEqual(response.status_code, 404, response.json)
                    self.assertNotIn(receipt['id'], response.get_data(as_text=True))
                with self.app.app_context():
                    setattr(self.db.session.get(self.api.File, receipt['id']), field, previous)
                    self.db.session.commit()
        with self.app.app_context():
            self.db.session.delete(self.api.File.query.one())
            self.db.session.commit()
        self.assertEqual(self.client.get(path + '/replication', headers=headers).status_code, 404)

    def test_replication_rechecks_scope_and_expiry(self):
        headers = self.authorize()
        path, receipt = self.commit_upload(headers)
        url = path + '/replication'
        with self.app.app_context():
            self.db.session.get(self.api.Folder, 1).is_trashed = True
            self.db.session.commit()
        self.assertEqual(self.client.get(url, headers=headers).status_code, 403)
        with self.app.app_context():
            self.db.session.get(self.api.Folder, 1).is_trashed = False
            self.api.SyncUploadSession.query.one().committed_file_id = 'other'
            self.db.session.commit()
        self.assertEqual(self.client.get(url, headers=headers).status_code, 404)
        with self.app.app_context():
            upload = self.api.SyncUploadSession.query.one()
            upload.committed_file_id = receipt['id']
            expiry = upload.expires_at
            self.db.session.commit()
        self.assertEqual(self.client.get(url, headers=headers).status_code, 200)
        with self.app.app_context():
            upload = self.api.SyncUploadSession.query.one()
            self.assertEqual(upload.expires_at, expiry)
            upload.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
            self.db.session.commit()
        self.assertEqual(self.client.get(url, headers=headers).status_code, 404)
        self.assertEqual(self.client.get(path, headers=headers).status_code, 404)
        self.assertEqual(self.client.post(path + '/complete', headers=headers, json={}).status_code, 404)
        with self.app.app_context():
            self.db.session.delete(self.api.SyncUploadSession.query.one())
            self.db.session.commit()
        self.assertEqual(self.client.get(url, headers=headers).status_code, 403)
        self.assertEqual(self.client.post(UPLOADS, headers=headers, json=self.spec).json,
                         {'existing': True, 'node': receipt})


if __name__ == '__main__':
    unittest.main()
