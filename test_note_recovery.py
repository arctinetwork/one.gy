"""Note recovery tests with in-memory SQLite and temporary note directories only."""
import hashlib
import os
import shutil
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from flask import Flask
from flask_sqlalchemy import SQLAlchemy


for part in ('072', '074', '075', '077'):
    module = next((Path(__file__).parent / 'src/app').glob(part + '_*.py'))
    exec(compile(module.read_text(), str(module), 'exec'))


db = SQLAlchemy()


class Note(db.Model):
    id = db.Column(db.String, primary_key=True)
    content_version = db.Column(db.Integer)
    content_checksum = db.Column(db.String)
    size = db.Column(db.Integer)


class StorageNode(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    is_enabled = db.Column(db.Boolean, default=True)


class Replica:
    id = db.Column(db.Integer, primary_key=True)
    node_id = db.Column(db.Integer)
    status = db.Column(db.String)
    verified_at = db.Column(db.DateTime)
    removal_verified_at = db.Column(db.DateTime, onupdate=lambda: None)
    checksum = db.Column(db.String)
    checksum_verified = db.Column(db.Boolean)


class NoteReplica(Replica, db.Model):
    note_id = db.Column(db.String)
    synced_version = db.Column(db.Integer)
    target_version = db.Column(db.Integer)
    error_count = db.Column(db.Integer, default=0)
    last_error = db.Column(db.String)


class EmptyReplica(Replica, db.Model):
    pass


FileReplica = ThumbnailReplica = EmptyReplica
_LocalBackend = _S3Backend = ()
_validate_storage_file_id = Mock()


def _order_by_nulls_first_asc(column):
    return (column.asc(),)


class Disk:
    def __init__(self, path):
        self.path = path

    def get_path(self, category, key):
        return self.path

    def exists(self, category, key):
        return self.path.is_file()

    def size(self, category, key):
        return self.path.stat().st_size

    def checksum(self, category, key):
        return hashlib.sha256(self.path.read_bytes()).hexdigest()

    def get(self, category, key, dest):
        shutil.copyfile(self.path, dest)


class Manager(_StorageManagerReads, _StorageManagerNotesThumbnails, _StorageManagerReplication, _StorageManagerScrub):
    _local_node_id = 1
    _ensure_local_backend_ready = _check_backends_freshness = Mock()
    _forget_local_integrity = Mock()
    _is_checksum_enabled = Mock(return_value=True)
    _state_lock = threading.RLock()

    def __init__(self, root):
        self.backends = {i: Disk(root / str(i)) for i in (1, 2, 3)}
        self._local_backend = self.backends[1]

    def _backend_state_snapshot(self):
        return self.backends, self._local_backend, self._local_node_id, 1

    def _order_read_replicas(self, replicas):
        return replicas

    @staticmethod
    def _sha256_file(path):
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class NoteRecoveryTest(unittest.TestCase):
    def setUp(self):
        global NOTES_DIR
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        NOTES_DIR = tmp.name
        app = Flask(__name__)
        app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite://'
        db.init_app(app)
        ctx = app.app_context()
        ctx.push()
        self.addCleanup(ctx.pop)
        db.create_all()
        db.session.connection().connection.create_function('rand', 0, lambda: 0)
        self.manager = Manager(Path(tmp.name))
        self.local = self.manager.backends[1].path
        self.local.write_bytes(b'good')
        self.digest = self.manager._sha256_file(self.local)
        self.note = Note(id='n', content_version=3, size=4)
        db.session.add_all([self.note, StorageNode(id=1), StorageNode(id=2)])
        db.session.commit()

    def replica(self, node_id, **kwargs):
        values = dict(note_id='n', node_id=node_id, status='synced', synced_version=3,
                      target_version=3, checksum=self.digest, checksum_verified=True)
        values.update(kwargs)
        row = NoteReplica(**values)
        db.session.add(row)
        db.session.commit()
        return row

    def test_worker_refuses_missing_authority_even_with_pending_target_digest(self):
        result = {}
        self.assertIsNone(self.manager._replication_expectations('notes', 'n', 3, self.digest, result))
        self.assertEqual(result['status'], 'error')
        self.note.content_checksum = self.digest
        self.assertEqual(self.manager._replication_expectations('notes', 'n', 3, None, {}), (3, self.digest))

    def test_stale_sibling_not_used_to_approve_node_removal(self):
        self.replica(2, synced_version=2)
        self.assertIsNone(self.manager._tracked_note_checksum_hex('n', exclude_node_id=1, allow_local=False))

    def test_lone_copy_cannot_establish_authority(self):
        self.replica(1)
        self.assertIsNone(self.manager._current_note_state('n')[2])
        self.assertFalse(self.manager._update_note_metadata_from_local(self.note, self.local))
        self.assertIsNone(self.manager.queue_note_replication('n'))
        self.assertIsNone(self.note.content_checksum)
        self.assertEqual(NoteReplica.query.count(), 1)

    def test_stale_unverified_or_conflicting_evidence(self):
        sibling = self.replica(2)
        for field, value in [('synced_version', 2), ('target_version', 4), ('status', 'pending'),
                             ('checksum_verified', False), ('checksum_verified', None), ('checksum', 'other')]:
            with self.subTest(field=field):
                setattr(sibling, field, value)
                self.assertIsNone(self.manager.queue_note_replication('n'))
                self.assertIsNone(self.note.content_checksum)
                db.session.rollback()
        self.replica(3, checksum='other')
        self.assertIsNone(self.manager.queue_note_replication('n'))
        self.assertIsNone(self.note.content_checksum)

    def test_known_size_is_not_replaced_even_with_matching_hash(self):
        self.replica(2)
        self.note.size = 0
        for checksum in (None, self.digest):
            with self.subTest(checksum=checksum):
                self.note.content_checksum = checksum
                self.assertIsNone(self.manager.queue_note_replication('n'))
                self.assertEqual(self.note.size, 0)
                self.assertEqual(self.note.content_checksum, checksum)

    def test_legacy_read_does_not_adopt_an_old_version(self):
        self.replica(2, synced_version=2)
        self.assertEqual(self.manager.get_note_path('n'), self.local)
        self.assertIsNone(self.note.content_checksum)

    def test_backfill_cannot_overwrite_a_concurrent_save(self):
        self.replica(2)

        def advance(path):
            Note.query.filter_by(id='n').update({'content_version': 4, 'content_checksum': 'new'},
                                                synchronize_session=False)
            return self.digest

        with patch.object(self.manager, '_sha256_file', side_effect=advance):
            self.assertIsNone(self.manager.queue_note_replication('n'))
        db.session.commit()
        self.assertEqual((self.note.content_version, self.note.content_checksum), (4, 'new'))

    def test_current_sibling_allows_missing_metadata_backfill(self):
        self.replica(2)
        self.note.size = None
        result = self.manager.queue_note_replication('n')
        db.session.commit()
        self.assertTrue(result['size_changed'])
        self.assertEqual((self.note.content_checksum, self.note.size), (self.digest, 4))
        self.assertTrue(NoteReplica.query.filter_by(node_id=1).one().checksum_verified)

    def test_bad_local_copy_requeued_even_with_matching_replica_metadata(self):
        self.note.content_checksum = self.digest
        local = self.replica(1)
        self.replica(2)
        self.manager.backends[2].path.write_bytes(b'good')
        self.local.write_bytes(b'junk')
        result = self.manager.queue_note_replication('n')
        db.session.commit()
        self.assertEqual(result['source_node_id'], 2)
        self.assertEqual(local.status, 'pending')
        self.assertFalse(local.checksum_verified)
        self.assertEqual(self.note.content_checksum, self.digest)

    def scrub(self, after_probe=None):
        work = self.manager._scrub_snapshot_work(10, 10, True, None)
        self.assertTrue(work)
        self.manager._scrub_probe_work(work, 0, 0)
        if after_probe:
            after_probe()
        stats = dict.fromkeys(('corrupted', 'audited', 'local_audited', 'checksum_verified',
                               'metadata_fixed'), 0)
        self.manager._scrub_apply_verdicts(work, datetime.now(timezone.utc), stats)
        return stats

    def test_scrub_verifies_legacy_note_against_current_checksum(self):
        self.note.content_checksum = self.digest
        remote = self.replica(2, checksum=None, checksum_verified=None)
        self.manager.backends[2].path.write_bytes(b'good')
        self.assertEqual(self.manager._current_note_read_replicas('n')[-1], [remote])
        stats = self.scrub()
        self.assertEqual((stats['corrupted'], stats['checksum_verified']), (0, 1))
        self.assertEqual((remote.status, remote.checksum, remote.checksum_verified), ('synced', self.digest, True))
        self.assertEqual(self.manager._current_note_read_replicas('n')[-1], [remote])

    def test_scrub_keeps_legacy_note_readable_without_hash_proof(self):
        self.note.content_checksum = self.digest
        remote = self.replica(2, checksum=None, checksum_verified=None)
        backend = self.manager.backends[2]
        backend.path.write_bytes(b'good')
        with patch.object(backend, 'checksum', return_value=None) as probe:
            for budget in (0, 10):
                with self.subTest(budget=budget):
                    self.assertEqual(self.manager._run_integrity_scrub_locked(
                        max_checksum_items=budget, max_deep_verify_items=0), 0)
                    self.assertEqual((remote.status, remote.checksum, remote.checksum_verified), ('synced', None, None))
                    self.assertEqual(self.manager._current_note_read_replicas('n')[-1], [remote])
            probe.assert_called_once_with('notes', 'n')

    def test_scrub_quarantines_legacy_note_on_actual_hash_mismatch(self):
        self.note.content_checksum = self.digest
        remote = self.replica(2, checksum=None, checksum_verified=None)
        self.manager.backends[2].path.write_bytes(b'junk')
        self.assertEqual(self.scrub()['corrupted'], 1)
        self.assertIn('NOTE CHECKSUM MISMATCH', remote.last_error)
        self.assertEqual((remote.status, remote.checksum_verified), ('error', False))
        self.assertEqual(self.manager._current_note_read_replicas('n')[-1], [])

    def test_scrub_quarantines_each_failed_mirror_before_retry(self):
        self.note.content_checksum = self.digest
        db.session.add(StorageNode(id=3))
        self.replica(1)
        bad = self.replica(2)
        missing = self.replica(3)
        self.manager.backends[2].path.write_bytes(b'junk')
        with patch('builtins.print') as log:
            self.assertEqual(self.manager._run_integrity_scrub_locked(), 2)
        self.assertNotIn('Self-healed', str(log.call_args_list))
        for row in (bad, missing):
            self.assertEqual(row.status, 'error')
            self.assertFalse(row.checksum_verified)
            self.assertEqual(row.error_count, 0)
        result = self.manager.reconcile_note_to_local('n')
        db.session.commit()
        self.assertEqual(result['remote_reset'], 2)
        self.assertEqual((bad.status, missing.status), ('pending', 'pending'))

    def test_scrub_does_not_verify_old_bytes_after_note_advanced(self):
        self.note.content_checksum = self.digest
        local = self.replica(1, checksum_verified=False)

        def advance():
            self.note.content_version = 4
            db.session.commit()

        stats = self.scrub(advance)
        self.assertEqual(stats['checksum_verified'], 0)
        self.assertFalse(local.checksum_verified)
        self.assertIsNone(local.verified_at)

    def test_probe_cannot_condemn_a_new_generation(self):
        self.note.content_checksum = self.digest
        remote = self.replica(2)

        def advance():
            remote.synced_version = remote.target_version = 4
            db.session.commit()

        self.assertEqual(self.scrub(advance)['corrupted'], 0)
        self.assertEqual(remote.status, 'synced')
        self.assertTrue(remote.checksum_verified)


if __name__ == '__main__':
    unittest.main()
