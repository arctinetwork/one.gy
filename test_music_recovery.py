"""Music inventory recovery in temporary storage. No app startup or network."""
import hashlib
import json
import re
import os
import secrets
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
from collections import OrderedDict
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from flask import Flask, g, has_request_context, jsonify, request
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import event
from sqlalchemy.dialects.mysql import LONGTEXT


SRC = Path(__file__).parent / 'src'


def load(ns, folder, *parts):
    for part in parts:
        module = next((SRC / folder).glob(part + '_*.py'))
        exec(compile(module.read_bytes(), str(module), 'exec'), ns)


class RecoveryTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / 'library.db'
        self.ns = dict(globals(), LIB_DIR=temp.name, LIB_DB=str(self.db), MUSIC_LIBRARY_PATH=temp.name,
                       WORKER_NAME='test', now=lambda: datetime.now(timezone.utc), log=Mock())
        for name in ('songs', 'covers', 'artists', 'tmp'):
            self.ns[name.upper() + '_DIR'] = str(self.root / name)
        load(self.ns, 'music_worker', '050', '070')

    def audio(self, song, ext='opus'):
        path = self.root / 'songs' / song / ('audio.' + ext)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'fixture')
        return path

    def legacy(self):
        with closing(sqlite3.connect(self.db)) as conn:
            conn.executescript(self.ns['_LIB_TABLES'].split('CREATE TABLE IF NOT EXISTS song_isrcs')[0])
            conn.execute("INSERT INTO _meta VALUES ('schema_version', '6')")
            conn.executemany('INSERT INTO songs (id, title) VALUES (?, ?)', [(i, i) for i in ('one', 'two', 'gone')])
            conn.commit()
        self.audio('one')
        self.audio('two', 'm4a')
        self.audio('unknown')

    def readers(self):
        app = Flask(__name__)
        app.config.update(TESTING=True, SQLALCHEMY_DATABASE_URI='sqlite://')
        db = SQLAlchemy(app)
        identity = lambda f: f
        self.ns.update(app=app, db=db, login_required=identity, desktop_lock_free=identity,
                       limiter=SimpleNamespace(limit=lambda *a, **kw: identity), _count_uncached_thumbnail=None,
                       music_api_rate_limit=None, music_stream_rate_limit=None, music_cover_rate_limit=None,
                       music_detail_rate_limit=None, DEFAULT_USER_STORAGE_GB=1, same_length=lambda a, b: a == b,
                       allow_registration=False, captcha_enabled=False, allow_temp_uploads=False,
                       allow_api_keys=True, welcome_folder_enabled=False, allow_music=True)
        load(self.ns, 'app', '040', '390')
        self.ns['_music_required'] = identity
        load(self.ns, 'app', '400', '412')
        self.addCleanup(self.ns['_MUSIC_DZ_POOL'].shutdown)
        with app.app_context():
            db.create_all()
        return app

    def indexed(self):
        self.legacy()
        self.ns['lib_init']()
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("UPDATE songs SET norm_key = '9:key' WHERE id = 'one'")
            conn.execute("INSERT INTO song_isrcs VALUES ('ABC', 'one')")
            conn.execute("INSERT INTO song_aliases VALUES ('dz', '7', 'one')")
            conn.execute("UPDATE files SET sha256 = 'digest', source_ref = 'ref' WHERE song_id = 'one'")
            conn.commit()
        return self.root / 'songs' / 'one' / 'audio.opus'

    def test_missing_or_empty_database_does_not_initialize_over_storage(self):
        audio = self.audio('unindexed')
        for empty in (False, True):
            if empty:
                self.db.touch()
            with self.assertRaisesRegex(RuntimeError, 'restore'):
                self.ns['lib_init']()
            self.assertEqual(self.db.exists(), empty)
            self.assertEqual(audio.read_bytes(), b'fixture')

    def test_sweep_preserves_old_unindexed_directories(self):
        self.ns['lib_init']()
        audio = self.audio('unindexed')
        temp = self.root / 'tmp' / 'stale'
        temp.mkdir()
        for path in (audio.parent, temp):
            os.utime(path, (0, 0))
        self.ns['lib_sweep']()
        self.assertTrue(audio.exists())
        self.assertFalse(temp.exists())
        self.db.unlink()
        with self.assertRaises(sqlite3.OperationalError):
            self.ns['lib_connect']()
        self.assertFalse(self.db.exists())

    def test_publish_collision_never_rolls_back_an_unknown_directory(self):
        self.ns['lib_init']()
        audio = self.audio('unknown')
        card = dict(id=7, isrc='ABC', artists=[(9, 'Artist', 'primary')])
        with patch.dict(self.ns, _new_id=lambda conn, table: 'unknown', album_kind=lambda *args: 'album'):
            with self.assertRaises(FileExistsError):
                self.ns['lib_publish'](card, dict(id=2, title='Fixture'), dict(sha256='digest'), dict(artist_images={}))
        self.assertEqual(audio.read_bytes(), b'fixture')

    def test_upgrade_inventory_atomic_and_idempotent(self):
        self.legacy()
        reconcile = self.ns['_lib_reconcile']

        def interrupt(conn):
            reconcile(conn)
            with closing(sqlite3.connect(self.db)) as reader:
                self.assertFalse(reader.execute('PRAGMA table_info(files)').fetchall())
            raise RuntimeError('interrupted')

        with patch.dict(self.ns, _lib_reconcile=interrupt), self.assertRaisesRegex(RuntimeError, 'interrupted'):
            self.ns['lib_init']()
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertFalse(conn.execute('PRAGMA table_info(files)').fetchall())
        for _ in range(2):
            self.ns['lib_init']()
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute('SELECT song_id, path, size FROM files ORDER BY song_id').fetchall(),
                             [('one', 'songs/one/audio.opus', 7), ('two', 'songs/two/audio.m4a', 7)])
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM songs').fetchone()[0], 3)

    def test_legacy_and_upgraded_scans_follow_real_files_and_invalidate_cache(self):
        self.legacy()
        app = self.readers()
        self.assertEqual(self.ns['_AVAILABLE_SONG_IDS'], {'one', 'two'})
        self.ns['lib_init']()
        self.ns['_scan_available_songs']()
        old_key = self.ns['_MUSIC_CATALOG_KEY']
        self.assertEqual(self.ns['_AVAILABLE_SONG_IDS'], {'one', 'two'})
        client = app.test_client()
        self.assertEqual(client.get('/music/stream/two').mimetype, 'audio/mp4')
        (self.root / 'songs' / 'two' / 'audio.m4a').unlink()
        self.assertEqual(client.get('/music/stream/two').status_code, 404)
        self.ns['_scan_available_songs']()
        self.assertNotEqual(old_key, self.ns['_MUSIC_CATALOG_KEY'])
        self.assertEqual(self.ns['_AVAILABLE_SONG_IDS'], {'one'})
        self.audio('two')
        self.ns['lib_init']()
        self.ns['_scan_available_songs']()
        self.assertEqual(self.ns['_AVAILABLE_SONG_IDS'], {'one', 'two'})
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT path FROM files WHERE song_id = 'two'").fetchone()[0],
                             'songs/two/audio.opus')

    def test_finished_jobs_and_aliases_cannot_hide_missing_audio(self):
        audio = self.indexed()
        app = self.readers()
        ns = self.ns
        with app.app_context():
            job = ns['MusicJob'](dedupe_key='dz:7', state='done', song_id='one', payload='{}', norm_key='9:key')
            ns['db'].session.add(job)
            ns['db'].session.commit()
            self.assertEqual(ns['_music_resolved']([7]), {7: 'one'})
            audio.unlink()  # Even before the next background scan.
            self.assertFalse(ns['_music_resolved']([7]))
            self.assertFalse(ns['_music_held']([{'id': 7, 'isrc': 'ABC', '_key': '9:key'}]))
            req = SimpleNamespace(id=1, kind='song', user_id=1, dz_id=7, tracks_json='[7]', state='approved')
            progress = ns['_music_requests_progress']([req])[1]
            self.assertFalse(progress['complete'])
            self.assertEqual(progress['done'], 0)
            self.assertIsNone(progress['song_id'])
            for state in ('done', 'duplicate'):
                job.state, job.song_id, job.attempts = state, 'one', 5
                self.assertEqual(ns['_music_track_state'](job, 'one', None), ('new', None))
                self.assertEqual(ns['_music_raise_job'](job, 100, ns['now']()), 'adding')
                self.assertEqual((job.state, job.song_id, job.attempts), ('ready', None, 0))
            job.state, job.song_id = 'duplicate', 'one'
            ns['db'].session.commit()
        row = dict(dedupe_key='dz:7', bucket=2, priority=10, payload={})
        self.assertEqual(ns['jobs_upsert']([row]), 1)
        with app.app_context():
            job = ns['MusicJob'].query.one()
            self.assertEqual((job.state, job.song_id), ('ready', None))

    def repair_fixture(self):
        path = self.indexed()
        path.write_bytes(b'')
        source = self.root / 'tmp' / 'fixture'
        source.write_bytes(b'restored')
        audio = dict(path=str(source), ext='opus', codec='opus', bitrate=1, duration_ms=1, size=8,
                     sha256='new-digest', video_id='new-ref', fp_ber=0)
        return path, dict(id=7, isrc='ABC'), audio

    def test_empty_owned_audio_rolls_back_on_commit_failure_then_repairs(self):
        path, card, audio = self.repair_fixture()
        original = path.stat()
        sidecar = path.with_name('cover.jpg')
        sidecar.write_bytes(b'keep')
        ns = self.ns
        conn = Mock(wraps=ns['lib_connect']())
        conn.commit.side_effect = sqlite3.OperationalError('interrupted commit')
        with patch.dict(ns, lib_connect=lambda: conn), self.assertRaisesRegex(sqlite3.OperationalError, 'interrupted'):
            ns['lib_publish'](card, {}, audio, {})
        self.assertTrue(os.path.samestat(original, path.stat()))
        self.assertEqual(path.read_bytes(), b'')
        self.assertEqual(set(path.parent.iterdir()), {path, sidecar})
        with closing(sqlite3.connect(self.db)) as reader:
            self.assertEqual(reader.execute("SELECT sha256 FROM files WHERE song_id = 'one'").fetchone(), ('digest',))
        self.assertEqual(ns['lib_publish'](card, {}, audio, {}), 'one')
        self.assertEqual(ns['lib_find'](deezer_id=7), 'one')
        self.assertEqual(path.read_bytes(), b'restored')
        self.assertEqual(sidecar.read_bytes(), b'keep')
        self.assertEqual(set(path.parent.iterdir()), {path, sidecar})
        with closing(sqlite3.connect(self.db)) as reader:
            self.assertEqual(reader.execute("SELECT path, sha256, size FROM files WHERE song_id = 'one'").fetchone(),
                             ('songs/one/audio.opus', 'new-digest', 8))

    def test_empty_audio_stays_in_place_when_hard_links_are_unsupported(self):
        path, card, audio = self.repair_fixture()
        original = path.stat()
        with patch.object(os, 'link', side_effect=OSError('no links')), self.assertRaisesRegex(OSError, 'no links'):
            self.ns['lib_publish'](card, {}, audio, {})
        self.assertEqual(list(path.parent.iterdir()), [path])
        self.assertTrue(os.path.samestat(original, path.stat()))
        self.assertEqual(path.read_bytes(), b'')

    def test_repair_rollback_does_not_remove_an_unrelated_replacement(self):
        path, card, audio = self.repair_fixture()
        path.unlink()
        ns = self.ns
        conn = Mock(wraps=ns['lib_connect']())

        def interrupt():
            path.unlink()
            path.write_bytes(b'unrelated')
            raise sqlite3.OperationalError('interrupted commit')

        conn.commit.side_effect = interrupt
        with patch.dict(ns, lib_connect=lambda: conn), self.assertRaisesRegex(sqlite3.OperationalError, 'interrupted'):
            ns['lib_publish'](card, {}, audio, {})
        self.assertEqual(path.read_bytes(), b'unrelated')
        with closing(sqlite3.connect(self.db)) as reader:
            self.assertEqual(reader.execute("SELECT sha256 FROM files WHERE song_id = 'one'").fetchone(), ('digest',))

    def test_empty_audio_repair_refuses_unknown_paths_and_links(self):
        path, card, audio = self.repair_fixture()
        ns = self.ns
        unknown = path.with_suffix('.m4a')
        unknown.touch()
        with self.assertRaises(FileExistsError):
            ns['lib_publish'](card, {}, dict(audio, ext='m4a'), {})
        self.assertEqual(unknown.read_bytes(), b'')
        path.unlink()
        path.symlink_to(unknown)
        with self.assertRaises(FileExistsError):
            ns['lib_publish'](card, {}, audio, {})
        self.assertTrue(path.is_symlink())
        path.unlink()
        os.link(unknown, path)
        with self.assertRaises(FileExistsError):
            ns['lib_publish'](card, {}, audio, {})
        self.assertTrue(path.samefile(unknown))
        path.unlink()
        path.touch()
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("DELETE FROM files WHERE song_id = 'one'")
            conn.commit()
        with self.assertRaises(FileExistsError):
            ns['lib_publish'](card, {}, audio, {})
        self.assertEqual(path.read_bytes(), b'')
        self.assertEqual(unknown.read_bytes(), b'')

    def test_repair_retains_id_and_sidecars_and_rolls_back_safely(self):
        path = self.indexed()
        ns = self.ns
        self.assertEqual(ns['lib_find'](isrc='ABC'), 'one')
        path.unlink()
        for identity in (dict(isrc='ABC'), dict(deezer_id=7), dict(video_id='ref')):
            self.assertIsNone(ns['lib_find'](**identity))
        self.assertFalse(ns['lib_songs_by_norm']('9:key'))
        self.assertFalse(ns['lib_norm_keys'](9))
        sidecar = path.with_name('cover.jpg')
        sidecar.write_bytes(b'keep')
        source = self.root / 'tmp' / 'fixture'
        source.write_bytes(b'fixture')
        audio = dict(path=str(source), ext='m4a', codec='aac', bitrate=1, duration_ms=1, size=7,
                     sha256='digest', video_id='ref', fp_ber=0)
        card = dict(id=7, isrc='ABC')
        with patch.dict(ns, _lib_record_audio=Mock(side_effect=RuntimeError('interrupted'))):
            with self.assertRaisesRegex(RuntimeError, 'interrupted'):
                ns['lib_publish'](card, {}, audio, {})
        self.assertFalse(path.with_suffix('.m4a').exists())
        self.assertEqual(ns['lib_publish'](card, {}, audio, {}), 'one')
        self.assertEqual(sidecar.read_bytes(), b'keep')
        self.assertEqual(path.with_suffix('.m4a').read_bytes(), b'fixture')
        self.assertEqual(ns['lib_find'](deezer_id=7), 'one')
        self.assertIn('9:key', ns['lib_norm_keys'](9))
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("DELETE FROM files WHERE song_id = 'one'")
            conn.commit()
        with self.assertRaises(ns['Duplicate']):
            ns['lib_publish'](card, {}, audio, {})
        self.assertEqual(ns['lib_find'](isrc='ABC'), 'one')


if __name__ == '__main__':
    unittest.main()
