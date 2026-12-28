"""Isolated upload tests. Never boot app.py or connect to configured storage."""
import fcntl
import functools
import hashlib
import os
import shutil
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from flask import Flask, g, has_app_context, has_request_context
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import inspect


for part in ('050', '060', '071', '073', '075', '100'):
    module = next((Path(__file__).parent / 'src/app').glob(part + '_*.py'))
    exec(compile(module.read_text(), str(module), 'exec'))


db = SQLAlchemy()
_SETTING_DEFAULTS = {}


class AppSetting(db.Model):
    key = db.Column(db.String, primary_key=True)
    value = db.Column(db.String)


class StorageNode(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    node_type = db.Column(db.String)
    is_enabled = db.Column(db.Boolean, default=True)
    status = db.Column(db.String, default='online')
    name = db.Column(db.String, default='test')


class File(db.Model):
    id = db.Column(db.String, primary_key=True)
    payload_checksum = db.Column(db.String)
    registered_user_id = db.Column(db.Integer)
    version_of_id = None
    filename = 'test.enc'
    size = disk_size = 4
    upload_idempotency_key = folder_id = None
    is_e2e_encrypted = False


class FileReplica(db.Model):
    file_id = db.Column(db.String, primary_key=True)
    node_id = db.Column(db.Integer, primary_key=True)
    status = db.Column(db.String)
    checksum = db.Column(db.String)
    checksum_verified = db.Column(db.Boolean)
    size_bytes = db.Column(db.Integer)
    verified_at = db.Column(db.DateTime)


class TestDisk(_DiskBackend):
    # Stand in for a second mount using a separate temporary directory.
    @property
    def _paths(self):
        return self._directories


class Manager(_StorageManagerInit, _StorageManagerFiles, _StorageManagerReplication):
    _check_backends_freshness = Mock()


_clear_pending_remote_deletes_for = touch_folder = _release_lifecycle_lock = Mock()
_acquire_user_lifecycle_lock = Mock()
_lock_live_folder_for_placement = Mock(return_value=True)
_upload_db_lock_still_held = Mock(return_value=True)


class UploadTest(unittest.TestCase):
    def setUp(self):
        global storage, _advisory_lock_dir
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        _advisory_lock_dir = lambda: tmp.name
        app = Flask(__name__)
        app.config.update(SQLALCHEMY_DATABASE_URI=f'sqlite:///{root}/test.db', UPLOAD_FOLDER=str(root / 'local'))
        db.init_app(app)
        ctx = app.app_context()
        ctx.push()
        self.addCleanup(ctx.pop)
        db.create_all()
        db.session.add_all([StorageNode(id=i, node_type=kind) for i, kind in enumerate(('local', 'disk', 'ssh'), 1)])
        db.session.commit()
        storage = Manager(app)
        storage._initialized = True
        storage._local_backend = _LocalBackend({'files': app.config['UPLOAD_FOLDER']})
        storage._local_node_id = 1
        storage._backends = {1: storage._local_backend, 2: TestDisk(str(root), str(root / 'local'))}
        (root / 'uploads').mkdir()
        self.local = root / 'local/test.enc'
        self.disk = root / 'uploads/test.enc'
        self.source = root / 'input'
        self.source.write_bytes(b'data')
        self.record = File(id='test', registered_user_id=1, payload_checksum=hashlib.sha256(b'data').hexdigest())

    def upload(self):
        return _commit_new_upload(self.record, str(self.source), self.record.registered_user_id, {})[0]

    def assert_local_only_upload(self):
        self.assertEqual(self.upload(), 'committed')
        self.assertEqual(self.local.read_bytes(), b'data')
        self.assertFalse(self.disk.exists())
        row = FileReplica.query.one()
        self.assertEqual((row.node_id, row.status, row.checksum_verified), (1, 'synced', True))
        # Even a stale replication job must not write to the mounted disk.
        result = storage._replicate_single_item(1, 'files', 'test', 2, 'local', 1, False)
        self.assertEqual(result['status'], 'ineligible')
        self.assertFalse(self.disk.exists())

    def test_guest_upload_stays_local(self):
        self.record.registered_user_id = None
        self.assert_local_only_upload()

    def test_registered_upload_above_configured_limit_stays_local(self):
        # Four bytes exceed the configured three-byte limit.
        db.session.add(AppSetting(key='remote_backup_max_gb', value=str(3 / 1024**3)))
        db.session.commit()
        self.assert_local_only_upload()

    def test_simultaneous_verified_copies_and_async_remote(self):
        barrier = threading.Barrier(2, timeout=4)
        copy = shutil.copyfile

        def overlap(src, dst):
            barrier.wait()
            return copy(src, dst)

        with patch.object(shutil, 'copyfile', overlap):
            self.assertEqual(self.upload(), 'committed')
        for nid, path in [(1, self.local), (2, self.disk)]:
            self.assertEqual(path.read_bytes(), b'data')
            row = db.session.get(FileReplica, ('test', nid))
            self.assertEqual((row.status, row.checksum, row.size_bytes), ('synced', self.record.payload_checksum, 4))
            self.assertTrue(row.checksum_verified)
            self.assertIsNotNone(row.verified_at)
        self.assertEqual(db.session.get(FileReplica, ('test', 3)).status, 'pending')

    def test_same_size_corruption_pending_then_retry(self):
        copy = shutil.copyfile

        def corrupt(src, dst):
            if Path(dst).parent == self.disk.parent:
                Path(dst).write_bytes(b'junk')
            else:
                copy(src, dst)

        with patch.object(shutil, 'copyfile', corrupt):
            self.assertEqual(self.upload(), 'committed')
        self.assertFalse(self.disk.exists())
        row = db.session.get(FileReplica, ('test', 2))
        self.assertEqual(row.status, 'pending')
        self.assertIsNone(row.checksum_verified)
        result = storage._replicate_single_item(1, 'files', 'test', 2, 'local', 1, False)
        self.assertEqual(result['status'], 'ok')
        self.assertTrue(result['checksum_verified'])
        self.assertEqual(self.disk.read_bytes(), b'data')

    def test_unmounted_node_does_not_fall_back_to_host_directory(self):
        storage._backends[2] = _DiskBackend(str(self.disk.parent.parent), str(self.local.parent))
        self.assertEqual(self.upload(), 'committed')
        self.assertEqual(list(self.disk.parent.iterdir()), [])
        self.assertEqual(db.session.get(FileReplica, ('test', 2)).status, 'pending')

    def test_incorrect_authoritative_hash_aborts_upload(self):
        self.record.payload_checksum = hashlib.sha256(b'junk').hexdigest()
        with self.assertRaises(OSError):
            self.upload()
        self.assertEqual(list(self.local.parent.iterdir()) + list(self.disk.parent.iterdir()), [])
        self.assertEqual(File.query.count(), 0)

    def test_draining_node_not_written(self):
        db.session.get(StorageNode, 2).status = 'draining'
        db.session.commit()
        self.assertEqual(self.upload(), 'committed')
        self.assertFalse(self.disk.exists())
        self.assertEqual(db.session.get(FileReplica, ('test', 2)).status, 'pending')

    def test_collision_preserves_prior_disk_payload(self):
        self.disk.write_bytes(b'original')
        with self.assertRaises(FileExistsError):
            self.upload()
        self.assertEqual(self.disk.read_bytes(), b'original')
        self.assertFalse(self.local.exists())
        self.assertEqual(FileReplica.query.count(), 0)

    def test_local_failure_rolls_back_both(self):
        with patch.object(storage._local_backend, '_fsync_dir', side_effect=OSError('EIO')):
            with self.assertRaises(OSError):
                self.upload()
        self.assertEqual(list(self.local.parent.iterdir()) + list(self.disk.parent.iterdir()), [])
        self.assertEqual(File.query.count(), 0)

    def test_commit_failure_rolls_back_both(self):
        with patch.object(db.session, 'commit', side_effect=RuntimeError('DB failure')):
            with self.assertRaises(RuntimeError):
                self.upload()
        self.assertEqual(list(self.local.parent.iterdir()) + list(self.disk.parent.iterdir()), [])
        self.assertEqual(FileReplica.query.count(), 0)
