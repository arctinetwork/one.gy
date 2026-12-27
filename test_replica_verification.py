"""Storage safety checks against in-memory SQLite, temporary files and a fake S3 client."""
import base64
import functools
import hashlib
import io
import os
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from sqlalchemy import case, inspect, text

from ios.test_backup_scope import PARTS, isolated_app


PAYLOAD = b'file payload'
CHECKSUM = hashlib.sha256(PAYLOAD).hexdigest()


class ReplicaVerification(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app, cls.db, api = isolated_app()
        ns = api._sync_replace_file.__globals__
        ns.update(functools=functools, time=time, case=case, inspect=inspect, text=text,
                  get_numeric_setting=lambda key: 604800)
        with patch.dict(os.environ, {}, clear=True):
            for prefix in ('050', '060', '070', '071', '072', '074', '075', '077', '078', '079', '120'):
                path = next(PARTS.glob(prefix + '_*.py'))
                exec(compile(path.read_bytes(), str(path), 'exec'), ns)
        cls.api = SimpleNamespace(**ns)

        class Manager(ns['_StorageManagerInit'], ns['_StorageManagerReads'],
                      ns['_StorageManagerNotesThumbnails'], ns['_StorageManagerReplication'],
                      ns['_StorageManagerScrub'], ns['_StorageManagerNodes'], ns['_StorageManagerNodeAdmin']):
            pass

        cls.Manager = Manager

    def setUp(self):
        context = self.app.app_context()
        context.push()
        self.addCleanup(context.pop)
        self.db.drop_all()
        self.db.create_all()
        self.db.session.add_all(self.api.StorageNode(id=i, name=f'node{i}', node_type='s3') for i in (1, 2))
        self.db.session.commit()
        self.manager = self.Manager(self.app)
        for name in ('_ensure_local_backend_ready', '_check_backends_freshness', '_acquire_node_drain_lock',
                     '_release_storage_write_lock', '_read_backends_version', '_bump_backends_version', '_close_backend_set'):
            setattr(self.manager, name, Mock())
        self.remote = self.api._S3Backend({'bucket': 'fixture'})
        self.client = self.remote._client = Mock()
        self.client.head_object.return_value = dict(ContentLength=len(PAYLOAD),
                                                    ChecksumSHA256=base64.b64encode(bytes.fromhex(CHECKSUM)).decode())
        self.manager._backends = {2: self.remote}

    def seed(self, count=1):
        for i in range(count):
            fid = str(i)
            self.db.session.add(self.api.File(id=fid, filename=f'{fid}.enc', orig_name=fid, management_token=fid,
                                              user_id='test', payload_checksum=CHECKSUM, disk_size=len(PAYLOAD)))
            for nid in (1, 2):
                self.db.session.add(self.api.FileReplica(file_id=fid, node_id=nid, status='synced',
                                                         checksum=CHECKSUM, size_bytes=len(PAYLOAD)))
        self.db.session.commit()

    def verify(self, **options):
        return self.manager.check_node_exclusive_data(1, verify_stale_evidence=True, **options)

    def scrub_sizes(self):
        self.db.session.connection().connection.create_function('rand', 0, lambda: 0)
        work = self.manager._scrub_snapshot_work(10, 0, True, None)
        self.assertTrue(work)
        self.assertFalse(any(item['want_csum'] for item in work))
        self.manager._scrub_probe_work(work, 0, 0)
        stats = dict.fromkeys(('audited', 'local_audited', 'metadata_fixed', 'corrupted', 'checksum_verified'), 0)
        self.manager._scrub_apply_verdicts(work, datetime.now(timezone.utc), stats)
        self.assertEqual(stats['audited'], len(work))
        self.assertEqual(stats['checksum_verified'], 0)
        self.client.head_object.reset_mock()

    def test_upgrade_preserves_old_rows_but_does_not_infer_removal_proof(self):
        self.seed()
        replica = self.api.FileReplica.query.filter_by(node_id=2).one()
        replica.checksum_verified = True
        replica.verified_at = datetime.now(timezone.utc)
        self.db.session.commit()
        self.db.session.remove()
        tables = ('file_replica', 'note_replica', 'thumbnail_replica')
        with self.db.engine.begin() as conn:
            for table in tables:
                conn.execute(text(f'ALTER TABLE {table} DROP COLUMN removal_verified_at'))
        self.assertCountEqual(self.api._ensure_missing_model_columns(),
                              [(table, 'removal_verified_at') for table in tables])
        self.assertEqual(self.api._ensure_missing_model_columns(), [])
        replica = self.api.FileReplica.query.filter_by(node_id=2).one()
        self.assertTrue(replica.checksum_verified)
        self.assertIsNone(replica.removal_verified_at)
        self.assertTrue(self.verify(verify_limit=0)['verification_incomplete'])

    def test_size_scrub_cannot_renew_expired_removal_proof(self):
        self.seed()
        replica = self.api.FileReplica.query.filter_by(node_id=2).one()
        replica.checksum_verified = True
        replica.verified_at = replica.removal_verified_at = datetime.now(timezone.utc) - timedelta(days=8)
        self.db.session.commit()
        original = replica.removal_verified_at
        self.scrub_sizes()
        self.assertGreater(replica.verified_at, original)
        self.assertEqual(replica.removal_verified_at, original)
        self.assertTrue(self.verify(verify_limit=0)['verification_incomplete'])
        self.client.head_object.return_value = dict(ContentLength=len(PAYLOAD),
                                                    ChecksumSHA256=base64.b64encode(bytes(32)).decode())
        with self.assertRaisesRegex(ValueError, 'FAILED live re-verification'):
            self.manager.remove_node(1)
        self.client.head_object.assert_called_once()
        self.assertIsNotNone(self.db.session.get(self.api.StorageNode, 1))

    def test_size_scrub_keeps_live_progress_across_sessions(self):
        self.seed(2)
        with patch.dict(self.manager._verify_removal_redundancy.__globals__, get_numeric_setting=lambda key: 0):
            self.assertTrue(self.verify(verify_limit=1)['verification_incomplete'])
            replica = self.api.FileReplica.query.filter_by(node_id=2, file_id='0').one()
            original = replica.removal_verified_at
            self.assertIsNotNone(original)
            self.scrub_sizes()
            self.db.session.remove()
            self.assertFalse(self.verify(verify_limit=1)['verification_incomplete'])
            self.client.head_object.assert_called_once()
            self.assertEqual(self.api.FileReplica.query.filter_by(node_id=2, file_id='0').one().removal_verified_at,
                             original)

    def test_retarget_during_live_probe_cannot_transfer_proof(self):
        self.seed()
        self.db.session.add(self.api.StorageNode(id=3, name='node3', node_type='s3'))
        self.db.session.commit()
        self.manager._backends[3] = self.remote

        def retarget(**kwargs):
            self.api.FileReplica.query.filter_by(node_id=2).update({'node_id': 3}, synchronize_session=False)
            return self.client.head_object.return_value

        self.client.head_object.side_effect = retarget
        self.assertEqual(self.verify()['stale_evidence_failed'], 1)
        self.assertIsNone(self.api.FileReplica.query.filter_by(node_id=3).one().removal_verified_at)

    def test_retarget_and_bulk_rewrite_invalidate_live_proof(self):
        self.seed()
        self.db.session.add(self.api.StorageNode(id=3, name='node3', node_type='s3'))
        self.db.session.commit()
        self.manager._backends[3] = self.remote
        self.assertEqual(self.verify()['stale_evidence_checked'], 1)
        replica = self.api.FileReplica.query.filter_by(node_id=2).one()
        replica.node_id = 3
        self.db.session.commit()
        self.assertIsNone(replica.removal_verified_at)
        self.assertEqual(self.verify()['stale_evidence_checked'], 1)
        self.api.FileReplica.query.filter_by(node_id=3).update({'checksum': '0' * 64})
        self.db.session.get(self.api.File, '0').payload_checksum = '0' * 64
        self.db.session.commit()
        self.assertIsNone(replica.removal_verified_at)
        self.assertTrue(self.verify(verify_limit=0)['verification_incomplete'])

    def test_note_and_thumbnail_require_independent_current_proofs(self):
        self.seed()
        self.db.session.get(self.api.File, '0').thumbnail_checksum = CHECKSUM
        self.db.session.add(self.api.Note(id='n', user_id=1, encrypted_note_key='k', note_key_nonce='iv',
                                          size=len(PAYLOAD), content_version=2, content_checksum=CHECKSUM))
        for node_id in (1, 2):
            common = dict(node_id=node_id, status='synced', checksum=CHECKSUM, checksum_verified=True,
                          verified_at=datetime.now(timezone.utc))
            self.db.session.add(self.api.NoteReplica(note_id='n', synced_version=2, target_version=2, **common))
            self.db.session.add(self.api.ThumbnailReplica(file_id='0', thumb_type='jpg',
                                                         size_bytes=len(PAYLOAD), **common))
        self.db.session.commit()
        for incomplete in (True, True, False):
            result = self.verify(verify_limit=1)
            self.assertEqual(result['verification_incomplete'], incomplete)
            self.assertEqual(result['stale_evidence_checked'], 1)
            self.assertEqual(result['stale_evidence_failed'], 0)
        self.scrub_sizes()
        self.assertFalse(self.verify(verify_limit=0)['verification_incomplete'])
        self.db.session.get(self.api.File, '0').thumbnail_checksum = '0' * 64
        self.db.session.commit()
        self.assertTrue(self.verify(verify_limit=0)['verification_incomplete'])
        self.db.session.get(self.api.File, '0').thumbnail_checksum = CHECKSUM
        self.api.NoteReplica.query.filter_by(node_id=2).one().target_version = 3
        self.db.session.commit()
        self.assertGreater(self.verify()['stale_evidence_failed'], 0)

    def test_nonforced_removal_resumes_after_500_probes(self):
        self.seed(501)
        self.api.FileReplica.query.filter_by(node_id=2).update({'checksum_verified': False})
        self.db.session.commit()
        with self.assertRaisesRegex(ValueError, 'Retry to continue verification'):
            self.manager.remove_node(1)
        self.assertEqual(self.client.head_object.call_count, 500)
        self.assertEqual(self.api.FileReplica.query.filter_by(node_id=1).count(), 501)
        self.assertEqual(self.api.FileReplica.query.filter_by(node_id=2, checksum_verified=True).count(), 500)
        self.manager.remove_node(1)
        self.assertEqual(self.client.head_object.call_count, 501)
        self.assertIsNone(self.db.session.get(self.api.StorageNode, 1))
        self.assertEqual(self.api.FileReplica.query.filter_by(node_id=2).count(), 501)

    def test_deadline_progress_survives_fresh_session(self):
        self.seed(2)
        clock = Mock()
        clock.monotonic.side_effect = [0, 0, 0, 2]
        with patch.dict(self.manager._verify_removal_redundancy.__globals__, time=clock):
            partial = self.verify(max_verify_seconds=1)
        self.assertTrue(partial['verification_incomplete'])
        self.assertEqual(partial['stale_evidence_failed'], 0)
        self.db.session.remove()
        complete = self.verify(verify_limit=1)
        self.assertFalse(complete['verification_incomplete'])
        self.assertEqual(complete['stale_evidence_checked'], 1)
        self.assertEqual(self.client.head_object.call_count, 2)

    def test_only_fresh_current_verified_survivors_count(self):
        self.seed()
        now = datetime.now(timezone.utc)
        replica = self.api.FileReplica.query.filter_by(node_id=2).one()
        good = dict(checksum=CHECKSUM, checksum_verified=True, status='synced',
                    verified_at=now, size_bytes=len(PAYLOAD))
        for changes in (dict(checksum_verified=False), dict(checksum_verified=None), dict(status='pending'),
                        dict(verified_at=now - timedelta(hours=2)), dict(verified_at=now + timedelta(days=1)),
                        dict(verified_at=None), dict(size_bytes=0), dict(checksum='0' * 64),
                        dict(removal_verified_at=now - timedelta(hours=2)),
                        dict(removal_verified_at=now + timedelta(days=1))):
            with self.subTest(changes=changes):
                stamp = changes.get('verified_at', now)
                for key, value in {**good, 'removal_verified_at': stamp, **changes}.items():
                    setattr(replica, key, value)
                self.db.session.commit()
                self.assertTrue(self.verify(verify_limit=0)['verification_incomplete'])
        replica.checksum = CHECKSUM
        replica.removal_verified_at = now
        self.db.session.commit()
        self.assertFalse(self.verify(verify_limit=0)['verification_incomplete'])
        node = self.db.session.get(self.api.StorageNode, 2)
        for enabled, status in ((False, 'online'), (True, 'draining')):
            node.is_enabled, node.status = enabled, status
            self.db.session.commit()
            self.assertTrue(self.verify(verify_limit=0)['verification_incomplete'])

    def test_rewrite_during_drain_aborts_removal(self):
        self.seed()

        def rewrite(*args):
            self.db.session.get(self.api.File, '0').payload_checksum = '0' * 64
            self.db.session.commit()
            return True

        self.manager._acquire_node_drain_lock.side_effect = rewrite
        with self.assertRaisesRegex(ValueError, 'evidence changed'):
            self.manager.remove_node(1)
        self.assertTrue(self.db.session.get(self.api.StorageNode, 1).is_enabled)
        self.assertEqual(self.api.FileReplica.query.count(), 2)

    def test_local_proof_reused_only_for_unchanged_bytes(self):
        self.seed(2)
        with tempfile.TemporaryDirectory() as tmp:
            local = self.api._LocalBackend({'files': tmp})
            self.manager._local_backend = self.manager._backends[2] = local
            self.manager._local_node_id = 2
            for fid in ('0', '1'):
                (Path(tmp) / f'{fid}.enc').write_bytes(PAYLOAD)
            self.assertTrue(self.verify(verify_limit=1)['verification_incomplete'])
            self.assertFalse(self.verify(verify_limit=1)['verification_incomplete'])
            path = Path(tmp) / '0.enc'
            path.write_bytes(b'X' * len(PAYLOAD))
            self.scrub_sizes()
            self.assertEqual(self.verify()['stale_evidence_failed'], 1)
            path.unlink()
            self.assertEqual(self.verify()['stale_evidence_failed'], 1)

    def test_composite_head_streams_for_removal_and_purge(self):
        self.seed()
        self.client.head_object.return_value = dict(ContentLength=len(PAYLOAD), ChecksumSHA256='abc=-2', ETag='tag')
        body = io.BytesIO(PAYLOAD)
        self.client.get_object.return_value = dict(ContentLength=len(PAYLOAD), Body=body)
        self.assertIsNone(self.remote.checksum('files', '0.enc'))
        self.client.get_object.assert_not_called()
        self.assertEqual(self.verify()['stale_evidence_failed'], 0)
        self.assertTrue(body.closed)
        self.client.get_object.assert_called_once_with(Bucket='fixture', Key='files/0.enc', IfMatch='tag')
        query = self.api.FileReplica.query.filter_by(node_id=2)
        self.assertTrue(query.one().checksum_verified)
        data = b'a' * (2 * 1024 * 1024 + 7)
        self.client.head_object.return_value = dict(ContentLength=len(data), ChecksumType='COMPOSITE')
        body = Mock(wraps=io.BytesIO(data))
        self.client.get_object.return_value = dict(ContentLength=len(data), Body=body)
        confirmed = self.manager._purge_verified_remote_replicas(
            self.manager._backends, 1, query, 'files', '0.enc', len(data), hashlib.sha256(data).hexdigest())
        self.assertEqual(len(confirmed), 1)
        self.assertTrue(all(0 < c.args[0] <= 1024 * 1024 for c in body.read.call_args_list))
        body.close.assert_called_once()

    def test_size_only_replica_counts_only_after_successful_live_download(self):
        self.seed()
        self.api.FileReplica.query.filter_by(node_id=2).one().checksum_verified = False
        self.db.session.commit()
        self.assertEqual(self.manager.check_node_exclusive_data(1)['exclusive_files'], 1)
        self.client.head_object.return_value = dict(ContentLength=len(PAYLOAD), ChecksumType='COMPOSITE')
        self.client.get_object.return_value = dict(ContentLength=len(PAYLOAD), Body=io.BytesIO(PAYLOAD))
        self.manager.remove_node(1)
        self.assertIsNone(self.db.session.get(self.api.StorageNode, 1))
        self.assertTrue(self.api.FileReplica.query.one().checksum_verified)

    def test_bad_or_incomplete_stream_never_confirms_a_replica(self):
        self.client.head_object.return_value = dict(ContentLength=len(PAYLOAD), ChecksumSHA256='abc=-2')
        for content in (PAYLOAD[:-1], PAYLOAD + b'!', b'x' * len(PAYLOAD), None):
            with self.subTest(content=content):
                replica = SimpleNamespace(node_id=2, checksum_verified=False)
                body = Mock(wraps=io.BytesIO(content or b''))
                if content is None:
                    body.read.side_effect = IOError('fixture failed')
                self.client.get_object.return_value = dict(ContentLength=len(PAYLOAD), Body=body)
                self.assertFalse(self.manager._verify_remote_replica_payload(
                    replica, self.remote, 'files', '0.enc', len(PAYLOAD), CHECKSUM, 'LOCAL PURGE', update_replica=True))
                self.assertFalse(replica.checksum_verified)
                body.close.assert_called_once()

    def test_no_download_on_full_digest_or_missing_authority(self):
        self.seed()
        self.assertEqual(self.verify()['stale_evidence_failed'], 0)
        self.client.head_object.return_value = dict(ContentLength=len(PAYLOAD), ChecksumType='COMPOSITE')
        self.assertFalse(self.manager._verify_remote_replica_payload(
            SimpleNamespace(node_id=2), self.remote, 'files', '0.enc', len(PAYLOAD), CHECKSUM, 'LOCAL CACHE CLEANUP'))
        for size, checksum in ((len(PAYLOAD), None), (100, CHECKSUM)):
            self.assertFalse(self.manager._verify_remote_replica_payload(
                SimpleNamespace(node_id=2), self.remote, 'files', '0.enc', size, checksum, 'LOCAL PURGE'))
        self.client.get_object.assert_not_called()
