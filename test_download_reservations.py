"""ZIP accounting with an isolated database and disposable local files."""
import io
import urllib.parse
import tempfile
import time
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ios.test_backup_scope import PARTS, isolated_app


class DownloadReservations(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app, cls.db, api = isolated_app()
        ns = api._sync_replace_file.__globals__
        ns.update(time=time, zipfile=zipfile, urllib=urllib, _ZIP_DOWNLOAD_MAX_BYTES=1024,
                  _release_zip_slot=Mock(), get_trash_retention_hours=lambda **kw: 48,
                  decrypt_file_chunked=lambda path, **kw: iter([Path(path).read_bytes()]))
        for prefix in ('100', '115', '330'):
            path = next(PARTS.glob(prefix + '_*.py'))
            exec(compile(path.read_bytes(), str(path), 'exec'), ns)
        cls.ns = ns
        cls.api = SimpleNamespace(**ns)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        context = self.app.test_request_context('/')
        context.push()
        self.addCleanup(context.pop)
        self.db.session.execute(self.db.text('PRAGMA foreign_keys=ON'))
        self.db.drop_all()
        self.db.create_all()
        self.ns['storage'] = SimpleNamespace(get_file_path=lambda filename, **kw: str(self.root / filename))
        self.row = self.file('a', 2)

    def file(self, fid, limit):
        row = self.api.File(id=fid, orig_name=fid, filename=fid+'.enc', user_id='guest',
                            max_downloads=limit, management_token=fid, size=3, disk_size=3)
        self.db.session.add(row)
        self.db.session.commit()
        return row

    def reserve(self):
        ok, error, ticket = self.api.check_and_reserve_download(self.row)
        self.assertTrue(ok, error)
        return ticket

    def test_two_failed_archives_refund_in_either_order(self):
        for reverse in (False, True):
            tickets = [self.reserve(), self.reserve()]
            self.assertEqual(self.row.download_count, 2)
            self.assertFalse(self.api.check_and_increment_download(self.row)[0])
            if reverse:
                tickets.reverse()
            self.api.rollback_reserved_download('a', tickets[0])
            self.api.rollback_reserved_download('a', tickets[0])
            self.assertEqual(self.row.download_count, 1)
            self.api.rollback_reserved_download('a', tickets[1])
            self.assertEqual(self.row.download_count, 0)
            self.assertEqual(self.api.ZipDownloadReservation.query.count(), 0)

    def test_direct_download_does_not_burn_pending_zip(self):
        ticket = self.reserve()
        self.assertTrue(self.api.check_and_increment_download(self.row)[0])
        self.api.finalize_reserved_download('a', True)
        self.api.cleanup_expired_files()
        self.assertIsNone(self.row.pending_delete_at)
        self.api.rollback_reserved_download('a', ticket)
        self.assertEqual(self.row.download_count, 1)
        self.assertTrue(self.api.check_and_increment_download(self.row)[0])
        self.api.finalize_reserved_download('a', False)
        self.assertIsNotNone(self.row.pending_delete_at)
        self.api.rollback_reserved_download('a', ticket)
        self.assertEqual(self.row.download_count, 2)

    def test_delivered_limited_and_unlimited_abort(self):
        self.row.max_downloads = 1
        other = self.file('b', None)
        tickets = [self.reserve(), self.api._reserve_unlimited_zip_members(['b'])['b']]
        for _ in range(2):
            self.api._settle_zip_reservations(tickets, delivered=True, completed=False)
        self.assertEqual(other.download_count, 0)
        self.assertEqual(self.row.download_count, 1)
        self.assertIsNotNone(self.row.pending_delete_at)
        self.assertEqual(self.api.ZipDownloadReservation.query.count(), 0)

    def test_completion_totals_consume_each_zip_ticket_once(self):
        ticket = self.reserve()
        for _ in range(2):
            self.api._settle_zip_reservations([ticket], delivered=True, completed=True)
        self.api.rollback_reserved_download('a', self.reserve())
        self.assertEqual(self.api.DownloadTotal.query.one().completed, 1)
        self.db.session.delete(self.row)
        self.db.session.commit()
        self.assertEqual(self.api.DownloadTotal.query.one().completed, 1)

    def test_invalid_ticket_cannot_touch_another_download(self):
        ticket = self.reserve()
        self.api.rollback_reserved_download('other', ticket)
        self.api.rollback_reserved_download('a', {'file_id': 'a', 'count': 1})
        self.api.rollback_reserved_download('a', dict(ticket, token='missing'))
        self.assertEqual(self.row.download_count, 1)

    def test_rotation_follows_file_and_delete_cascades(self):
        ticket = self.reserve()
        self.db.session.execute(self.db.text("UPDATE file SET id='new' WHERE id='a'"))
        self.db.session.commit()
        self.api.rollback_reserved_download('a', ticket)
        current = self.db.session.get(self.api.File, 'new')
        self.assertEqual(current.download_count, 0)
        self.api.check_and_reserve_download(current)
        self.db.session.delete(current)
        self.db.session.commit()
        self.assertEqual(self.api.ZipDownloadReservation.query.count(), 0)

    def test_stale_worker_tickets_retire_without_refunding_unknown_delivery(self):
        self.row.max_downloads = 1
        ticket = self.reserve()
        row = self.db.session.get(self.api.ZipDownloadReservation, ticket['token'])
        row.created_at = datetime.now(timezone.utc) - timedelta(days=2)
        self.db.session.commit()
        self.api.cleanup_expired_files()
        self.assertEqual(self.api.ZipDownloadReservation.query.count(), 0)
        self.assertEqual(self.row.download_count, 1)
        self.assertIsNotNone(self.row.pending_delete_at)

    def limited_archive(self):
        self.row.max_downloads = 1
        self.db.session.commit()
        (self.root / 'a.enc').write_bytes(b'abc')
        return self.api._zip_stream_response([('a', self.row)], [], 'test.zip', 'test', 'slot')

    def test_final_integrity_failure_before_first_yield_refunds_member(self):
        def broken(*args, **kwargs):
            yield b'ab'
            raise ValueError('final validation failed')

        with patch.dict(self.ns, decrypt_file_chunked=broken), self.limited_archive() as response:
            with self.assertRaisesRegex(ValueError, 'final validation failed'):
                next(iter(response.response))
        self.db.session.expire_all()
        self.assertEqual(self.row.download_count, 0)
        self.assertIsNone(self.row.pending_delete_at)
        self.assertEqual(self.api.ZipDownloadReservation.query.count(), 0)

    def test_first_chunk_rejected_by_deadline_refunds_member(self):
        with patch.dict(self.ns, _zip_stream_deadline_seconds=lambda _: -1), self.limited_archive() as response:
            with self.assertRaises(TimeoutError):
                next(iter(response.response))
        self.db.session.expire_all()
        self.assertEqual(self.row.download_count, 0)
        self.assertIsNone(self.row.pending_delete_at)
        self.assertEqual(self.api.ZipDownloadReservation.query.count(), 0)

    def test_only_members_that_reached_the_stream_burn_on_abort(self):
        self.row.max_downloads = 1
        other = self.file('b', 1)
        for name in ('a.enc', 'b.enc'):
            (self.root / name).write_bytes(b'abc')
        files = [('a', self.row), ('b', other)]
        with self.api._zip_stream_response(files, [], 'test.zip', 'test', 'slot') as response:
            self.assertIn(b'abc', next(iter(response.response)))
        self.db.session.expire_all()
        self.assertEqual((self.row.download_count, other.download_count), (1, 0))
        self.assertIsNotNone(self.row.pending_delete_at)
        self.assertIsNone(other.pending_delete_at)
        self.assertEqual(self.api.ZipDownloadReservation.query.count(), 0)

    def test_stream_skips_missing_and_refunds_never_started(self):
        other = self.file('b', None)
        (self.root / 'b.enc').write_bytes(b'abc')
        files = [('a', self.row), ('b', other)]
        def response():
            return self.api._zip_stream_response(files, [], 'test.zip', 'test', 'slot')
        unopened = response()
        unopened.close()
        self.assertEqual((self.row.download_count, other.download_count), (0, 0))
        archive = response()
        data = b''.join(archive.response)
        archive.close()
        self.db.session.expire_all()
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            self.assertEqual(z.read('b'), b'abc')
            self.assertIn(b'PAYLOAD NOT AVAILABLE', z.read('_DOWNLOAD_ERRORS.txt'))
        self.assertEqual((self.row.download_count, other.download_count), (0, 1))
        self.assertEqual(self.api.ZipDownloadReservation.query.count(), 0)
