"""Playback reports in isolated Flask workers sharing a temporary database."""
import re
import sqlite3
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from flask import Flask, g, has_request_context, jsonify, request
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import event
from sqlalchemy.dialects.mysql import LONGTEXT


BASE = datetime(2026, 1, 1, tzinfo=timezone.utc)


def play(key, start, end, song='song'):
    return dict(client_id=key, song_id=song, started_at=int(BASE.timestamp() + start) * 1000,
                ended_at=int(BASE.timestamp() + end) * 1000, ms_played=30000,
                start_reason='pick', end_reason='done')


class PlaybackTest(unittest.TestCase):
    def setUp(self):
        self.uri = f'file:music-{id(self)}?mode=memory&cache=shared'
        self.clock = Mock(wraps=datetime)
        self.at(0)
        self.reader, self.ns = self.worker()
        self.writer, _ = self.worker()

    def worker(self):
        app = Flask(__name__)
        app.config.update(TESTING=True, SQLALCHEMY_DATABASE_URI='sqlite://',
                          SQLALCHEMY_ENGINE_OPTIONS={'creator': lambda: sqlite3.connect(self.uri, uri=True)})
        db = SQLAlchemy(app)
        identity = lambda f: f
        ns = dict(globals(), app=app, db=db, datetime=self.clock, session={'logged_in_user_id': 1},
                  limiter=SimpleNamespace(limit=lambda *a, **kw: identity), _count_uncached_thumbnail=None,
                  music_api_rate_limit=None, music_stream_rate_limit=None, music_detail_rate_limit=None,
                  DEFAULT_USER_STORAGE_GB=1, allow_registration=False, captcha_enabled=False, allow_temp_uploads=False,
                  allow_api_keys=True, welcome_folder_enabled=False, allow_music=True,
                  _music_required=identity, _music_valid_song_id=lambda s: bool(s),
                  _utc_aware=lambda dt: dt.replace(tzinfo=timezone.utc) if dt else None)
        for part in ('040_models.py', '415_music_taste.py'):
            path = Path(__file__).parent / 'src' / 'app' / part
            exec(compile(path.read_bytes(), str(path), 'exec'), ns)
        ns.update(get_setting=lambda _: True, get_numeric_setting=lambda _: 0, get_float_setting=lambda _: 7)
        ns['_music_song_meta'] = Mock(side_effect=lambda ids: {s: (None, 30000, [], [], []) for s in ids})
        with app.app_context():
            db.create_all()
            self.addCleanup(db.engine.dispose)
        return app.test_client(), ns

    def at(self, seconds):
        self.clock.now.return_value = BASE + timedelta(seconds=seconds)

    def private(self, minutes):
        self.assertEqual(self.writer.put('/music/api/taste/prefs', json={'private_minutes': minutes}).status_code, 200)

    def report(self, *items):
        self.assertEqual(self.reader.post('/music/api/listen', json={'listens': items}).status_code, 204)

    def test_privacy_boundaries_keep_player_precision(self):
        from sqlalchemy.dialects.mysql import dialect
        from sqlalchemy.dialects.mysql.mariadb import MariaDBDialect
        from sqlalchemy.schema import CreateTable

        table = self.ns['MusicPrivacyInterval'].__table__
        self.assertEqual(table.name, 'music_privacy_interval')
        for engine in (dialect(), MariaDBDialect()):
            with self.subTest(engine=engine.name):
                ddl = str(CreateTable(table).compile(dialect=engine))
                self.assertIn('started_at DATETIME(3)', ddl)
                self.assertIn('ended_at DATETIME(3)', ddl)

    def test_private_windows_survive_expiry_manual_end_and_other_workers(self):
        self.assertIsNone(self.reader.get('/music/api/taste/prefs').json['private_until'])
        self.private(2)
        self.at(40)
        self.assertIsNotNone(self.reader.get('/music/api/taste/prefs').json['private_until'])
        self.report(play('private', 0, 30))
        self.ns['_music_song_meta'].assert_not_called()
        self.at(180)
        self.private(60)
        self.at(240)
        self.private(0)
        self.at(360)
        self.report(play('before', -60, -30), play('overlap-start', -25, 5), play('expired', 10, 40),
                    play('overlap-end', 100, 130), play('between', 120, 150), play('manual', 181, 211),
                    play('after', 240, 270), play('spanning', 160, 260))
        with self.ns['app'].app_context():
            self.assertEqual({r.client_id for r in self.ns['MusicListen'].query}, {'before', 'between', 'after'})
            self.assertEqual(self.ns['MusicAffinity'].query.one().plays, 3)
            self.ns['_prune_music_taste'](BASE + timedelta(days=7, seconds=200), time.monotonic() + 5)
            self.assertEqual(self.ns['MusicPrivacyInterval'].query.count(), 1)
            self.ns['_delete_music_taste_of'](1)
            self.assertEqual(self.ns['MusicPrivacyInterval'].query.count(), 0)

    def test_legacy_private_deadline_remains_protected_after_early_end(self):
        with self.ns['app'].app_context():
            self.ns['db'].session.add(self.ns['MusicUserPref'](user_id=1, private_until=BASE + timedelta(hours=1)))
            self.ns['db'].session.commit()
        self.at(60)
        self.private(0)
        self.at(120)
        legacy = play('during', 1, 31)
        del legacy['ended_at']
        self.report(legacy, play('after', 65, 95))
        with self.ns['app'].app_context():
            self.assertEqual(self.ns['MusicListen'].query.one().client_id, 'after')

    def test_delayed_batch_replay_uses_event_end_and_nonnegative_gap(self):
        self.at(3600)
        legacy = play('legacy', 2000, 2030)
        del legacy['ended_at']
        self.report(play('overlap', 40, 70), play('first', 0, 50), play('immediate', 70, 100),
                    play('late', 701, 731), play('negative', 910, 900), play('future', 950, 4000), legacy)
        with self.ns['app'].app_context():
            rows = {r.client_id: r for r in self.ns['MusicListen'].query}
            self.assertEqual(set(rows), {'first', 'overlap', 'immediate', 'late', 'legacy'})
            self.assertEqual(rows['first'].ended_at, (BASE + timedelta(seconds=50)).replace(tzinfo=None))
            self.assertEqual(rows['legacy'].ended_at, (BASE + timedelta(seconds=2030)).replace(tzinfo=None))
            self.assertEqual(rows['overlap'].weight, 1.0)
            self.assertEqual(rows['immediate'].weight, 1.75)
            self.assertEqual(rows['late'].weight, 0.6)
