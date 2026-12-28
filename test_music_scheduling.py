"""Worker scheduling only. Temporary queue, stub app, no network or library."""
import json
import random
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

import test_music_recovery as fixtures


class QueueTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.app = fixtures.Flask(__name__)
        self.app.config.update(TESTING=True, SQLALCHEMY_DATABASE_URI=f'sqlite:///{temp.name}/queue.db')
        self.db = fixtures.SQLAlchemy(self.app)
        self.t = datetime(2026, 1, 1, tzinfo=timezone.utc)
        ns = self.ns = dict(vars(fixtures), app=self.app, db=self.db, DEFAULT_USER_STORAGE_GB=1,
                            allow_registration=False, captcha_enabled=False, allow_temp_uploads=False,
                            allow_api_keys=True, welcome_folder_enabled=False, allow_music=True,
                            now=lambda: self.t, log=Mock(), random=random, sys=sys, STOP=threading.Event())
        fixtures.load(ns, 'app', '040')
        fixtures.load(ns, 'music_worker', '070', '075', '100')
        self.Job = ns['MusicJob']
        with self.app.app_context():
            self.Job.__table__.create(self.db.engine)
            self.addCleanup(self.db.engine.dispose)

    def enqueue(self, *ids):
        self.ns['jobs_upsert']([dict(dedupe_key=f'dz:{i}', norm_key=None, artist_dz=i, bucket=2,
                                     priority=i, payload=dict(track_id=i, rank=i, reason=2)) for i in ids])

    def get(self, i):
        with self.app.app_context():
            return self.Job.query.filter_by(dedupe_key=f'dz:{i}').one()

    def promote(self, i):
        with self.app.app_context():
            row = self.Job.query.filter_by(dedupe_key=f'dz:{i}').one()
            row.priority, row.bucket = 1e12, 0
            row.payload = json.dumps(dict(json.loads(row.payload), req=True, reason=0))
            self.db.session.commit()

    def test_racing_claims_and_stale_thread_after_reap(self):
        ns = self.ns
        self.enqueue(1)
        barrier = threading.Barrier(2, timeout=5)

        def claim():
            barrier.wait()
            return ns['jobs_lease']()

        with ThreadPoolExecutor(2) as pool:
            a, b = pool.submit(claim), pool.submit(claim)
            old, = a.result() + b.result()
            self.t += timedelta(seconds=ns['LEASE_SECONDS'])
            self.assertFalse(ns['job_renew'](old))
            self.assertFalse(ns['job_finish'](old, 'done'))
            self.assertEqual(ns['jobs_reap'](), 1)
            new, = pool.submit(ns['jobs_lease']).result()
            self.assertNotEqual(old['lease_owner'], new['lease_owner'])
            self.assertLessEqual(len(new['lease_owner']), 100)
            for action, args in [('job_finish', ('done',)), ('job_retry', ('error',)),
                                 ('job_park', (time.time(),)), ('job_renew', ())]:
                self.assertFalse(pool.submit(ns[action], old, *args).result())
            ns['jobs_release_mine'](old)
            self.assertEqual(self.get(1).lease_owner, new['lease_owner'])
            self.assertTrue(ns['job_renew'](new))
            self.assertTrue(ns['job_finish'](new, 'done', song_id='test'))
            self.assertEqual(self.get(1).song_id, 'test')

    def test_release_only_this_incarnation(self):
        self.enqueue(1, 2)
        with patch.dict(self.ns, _LEASE_PREFIX='other:'):
            foreign, = self.ns['jobs_lease']()
        self.assertFalse(self.ns['job_renew'](foreign))
        self.ns['jobs_lease']()
        self.ns['jobs_release_mine']()
        self.assertEqual(self.get(1).state, 'ready')
        self.assertEqual(self.get(2).lease_owner, foreign['lease_owner'])

    def test_publish_completion_cannot_close_a_replacement_lease(self):
        ns = self.ns
        fixtures.load(ns, 'music_worker', '090')
        self.addCleanup(ns['ALIGN_POOL'].shutdown)
        self.enqueue(1)
        old, = ns['jobs_lease']()
        ns['jobs_release_mine'](old)
        new, = ns['jobs_lease']()
        self.assertFalse(ns['_finish_published'](old, 'stale'))
        self.assertTrue(ns['_finish_published'](new, 'current'))
        self.assertEqual(self.get(1).song_id, 'current')

    def test_promotion_between_snapshot_and_score_or_skip_wins(self):
        ns = self.ns
        self.enqueue(1, 2, 3, 4, 5)
        batches = ns['_open_batches']

        def interleave(*args):
            for rows in batches(*args):
                self.promote(1)
                self.promote(2)
                ns['jobs_lease'](dedupe_key='dz:3')
                yield rows

        cfg = dict(reason={2: 2}, listened_ids=set())
        with patch.dict(ns, _open_batches=interleave, artist_weights=lambda: ({}, {2, 5})):
            self.assertEqual(ns['jobs_rescore'](cfg=cfg), 2)
        ns['jobs_refresh']({self.get(1).id: {'rank': 88}}, cfg, {})
        ns['jobs_skip']([self.get(2).id], 'unwanted')
        self.enqueue(1, 2)
        for i in (1, 2):
            row = self.get(i)
            self.assertEqual((row.state, row.bucket, row.priority), ('ready', 0, 1e12))
            self.assertEqual(json.loads(row.payload), dict(track_id=i, rank=i, req=True, reason=0))
        self.assertEqual(self.get(3).priority, 3)
        self.assertEqual(self.get(4).priority, 8)
        self.assertEqual(self.get(5).state, 'skipped')

    def test_retry_does_not_replace_a_promoted_payload(self):
        self.enqueue(1)
        job, = self.ns['jobs_lease']()
        self.promote(1)
        self.assertTrue(self.ns['job_retry'](job, 'error', payload=dict(job['payload'], deny=['old'])))
        row = self.get(1)
        self.assertEqual((row.state, row.bucket, row.attempts), ('ready', 0, 1))
        self.assertEqual(json.loads(row.payload), dict(track_id=1, rank=1, req=True, reason=0, deny=['old']))

    def test_explicit_cli_claim_does_not_touch_other_jobs_or_steal(self):
        ns = self.ns
        self.enqueue(1, 2, 3)
        existing, = ns['jobs_lease'](dedupe_key='dz:2')
        delayed, = ns['jobs_lease'](dedupe_key='dz:1')
        ns['job_retry'](delayed, 'retry')
        self.promote(3)

        def check_claim(job):
            self.assertEqual(job['id'], delayed['id'])
            self.assertEqual(self.get(3).state, 'ready')
            self.assertEqual(self.get(2).lease_owner, existing['lease_owner'])
            ns['job_finish'](job, 'done', song_id='test')

        with patch.dict(ns, acquire=Mock(side_effect=check_claim), lib_init=Mock(),
                        egress_refresh=Mock(), flush_budgets=Mock(), _out=Mock()):
            with patch.object(sys, 'argv', ['worker', 'acquire', '2']), self.assertRaisesRegex(SystemExit, 'lease'):
                ns['main']()
            ns['acquire'].assert_not_called()
            with patch.object(sys, 'argv', ['worker', 'acquire', '1']):
                ns['main']()
            ns['acquire'].assert_called_once()
        self.assertEqual(self.get(1).state, 'done')
        self.assertEqual(self.get(2).lease_owner, existing['lease_owner'])


class AdmissionTest(unittest.TestCase):
    def setUp(self):
        self.t = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.ns = dict(globals(), now=lambda: self.t, STOP=threading.Event(), setting_int=lambda key: 1,
                       log=Mock(), USER_AGENT='test')
        with patch.dict(sys.modules, app=SimpleNamespace(fernet=None, MusicProxy=None)):
            fixtures.load(self.ns, 'music_worker', '020')
        self.src = self.ns['Source']('test', 1, daily_setting='cap')

    def test_cap_lookup_does_not_hold_reservation_lock(self):
        def cap(key):
            self.assertFalse(self.src.lock.locked())
            return 1

        self.ns['setting_int'] = cap
        self.src.check()
        self.src.wait()
        self.assertTrue(self.src.capped())

    def test_last_slot_is_reserved_once_even_after_both_checks_pass(self):
        barrier = threading.Barrier(2, timeout=5)

        def reserve():
            self.src.check()
            barrier.wait()
            try:
                self.src.wait()
                return 1
            except self.ns['SourcePaused']:
                return 0

        with ThreadPoolExecutor(2) as pool:
            a, b = pool.submit(reserve), pool.submit(reserve)
            self.assertEqual(a.result() + b.result(), 1)
        self.assertEqual(self.src.used, 1)
        self.t += timedelta(days=1)
        self.assertFalse(self.src.capped())
        self.assertEqual(self.src.used, 0)

    def test_stop_or_pause_while_queued_never_consumes_slot(self):
        ns = self.ns
        for reason in ('source', 'egress', 'stop'):
            with self.subTest(reason=reason), ThreadPoolExecutor(1) as pool:
                eg = ns['Egress']('direct')
                self.addCleanup(eg.session.close)
                src = eg.sources['youtube']
                src.next_at = time.time() + 60
                waiting = threading.Event()
                wait = src.turn.wait

                def notify(timeout):
                    waiting.set()
                    return wait(timeout)

                with patch.object(src.turn, 'wait', notify):
                    future = pool.submit(src.wait, True)
                    self.assertTrue(waiting.wait(5))
                    if reason == 'source':
                        with self.assertRaises(ns['SourcePaused']):
                            src.penalize('test')
                    elif reason == 'egress':
                        eg.broken('test')
                    else:
                        ns['STOP'].set()
                    with src.turn:
                        src.next_at = 0
                        src.turn.notify_all()
                    with self.assertRaises(ns['SourcePaused']):
                        future.result(timeout=5)
                self.assertEqual((src.used, src.priority_waiting, src.next_at), (0, 0, 0))


if __name__ == '__main__':
    unittest.main()
