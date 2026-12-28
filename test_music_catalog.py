"""Catalog matching and progress with private SQLite fixtures, no catalog calls."""
import sqlite3
import unittest
from contextlib import closing
from unittest.mock import Mock

import test_music_recovery as recovery


class CatalogTest(unittest.TestCase):
    def setUp(self):
        fixture = recovery.RecoveryTest()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.indexed()
        app = fixture.readers()
        self.lib = fixture.db
        self.ns = ns = fixture.ns
        self.ctx = app.app_context()
        self.ctx.push()
        self.addCleanup(self.ctx.pop)
        self.session = ns['db'].session
        ns.update(classify=lambda *args: 'original', song_norm_key=lambda *args: '9:key',
                  same_length=lambda a, b: abs(a - b) <= .1 * max(a, b), album_kind=lambda *args: 'album',
                  _music_taste_signals=Mock(), _music_over_daily_limit=lambda *args: False)
        ns['_scan_available_songs']()
        self.track = dict(id=8, title='Intro', duration=195, isrc='DEF', artist=dict(id=9, name='Artist'))

    def add(self, model, **fields):
        row = self.ns[model](**fields)
        self.session.add(row)
        self.session.flush()
        return row

    def test_similar_titles_do_not_authorize_promotion(self):
        with closing(sqlite3.connect(self.lib)) as conn:
            conn.execute("UPDATE songs SET duration_ms = 180000 WHERE id = 'one'")
            conn.commit()
        ns = self.ns
        tracks = [dict(self.track, id=7, isrc='ABC', duration=180), dict(self.track, rank=10)]
        held = ns['_music_held'](tracks)
        self.assertEqual(held, {7: 'one'})
        self.assertEqual(ns['_music_collapse'](tracks, held), (tracks, held))
        self.assertEqual(ns['_music_held']([dict(self.track, isrc=None)]), {})
        job = self.add('MusicJob', dedupe_key='dz:8', payload='{"req":true}', norm_key='9:key',
                       state='duplicate', error_code='have', song_id='one')
        like = self.add('MusicLike', user_id=1, song_id='dz:8')
        self.session.commit()
        self.assertEqual(ns['_music_promote_dz_rows'](), 0)
        self.assertEqual(like.song_id, 'dz:8')
        self.assertEqual(ns['_music_queue_tracks'](1, [self.track], 10)[8], ('adding', None))
        self.assertEqual((job.state, job.song_id), ('ready', None))

    def test_multiple_catalog_ids_can_share_exact_recording(self):
        tracks = [dict(self.track, id=i, isrc='abc') for i in (8, 9)]
        ns = self.ns
        self.assertEqual(ns['_music_held'](tracks), {8: 'one', 9: 'one'})
        self.assertEqual(len(ns['_music_collapse'](tracks, {})[0]), 1)
        ns['_music_queue_tracks'](1, tracks, 10)
        self.assertEqual(ns['_music_resolved']([8, 9]), {8: 'one', 9: 'one'})

    def test_exact_match_can_finish_discovery_but_not_replace_a_lease(self):
        ns = self.ns
        ready = self.add('MusicJob', dedupe_key='dz:8', payload='{}', state='ready')
        active = self.add('MusicJob', dedupe_key='dz:9', payload='{}', state='leased', lease_owner='current')
        tracks = [dict(self.track, id=i, isrc='ABC') for i in (8, 9)]
        ns['_music_queue_tracks'](1, tracks, 10)
        self.session.commit()
        self.assertEqual((ready.state, ready.song_id), ('duplicate', 'one'))
        self.assertEqual((active.state, active.lease_owner), ('leased', 'current'))

    def test_finished_jobs_keep_polling_until_inventory_catches_up(self):
        ns = self.ns
        req = self.add('MusicRequest', user_id=1, kind='song', dz_id=7, title='Intro', tracks_json='[7]')
        job = self.add('MusicJob', dedupe_key='dz:7', state='done', song_id='one', attempts=2, payload='{}')
        ns['_music_request_resolve'] = Mock(side_effect=AssertionError('unexpected catalog lookup'))
        for state, code in [('done', None), ('duplicate', 'worker_exact'), ('duplicate', 'catalog_exact')]:
            with self.subTest(state=state, code=code):
                job.state, job.error_code = state, code
                self.session.commit()
                ns['_AVAILABLE_SONG_IDS'] = {'two'}
                self.assertEqual(ns['_music_track_state'](job, None, None), ('adding', None))
                self.assertEqual(ns['_music_resolved']([7]), {})
                reply, status = ns['_music_request_submit'](1, 'song', 7, 'search', 'add')
                self.assertEqual((status, reply['state'], reply['request_id']), (200, 'adding', req.id))
                self.assertNotIn('song_id', reply)
                self.assertEqual(ns['_music_queue_tracks'](1, [dict(self.track, id=7)], 10)[7], ('adding', None))
                self.assertEqual((job.state, job.song_id, job.attempts, job.error_code), (state, 'one', 2, code))
                ns['_scan_available_songs']()
                self.assertEqual(ns['_music_track_state'](job, None, None), ('ready', 'one'))
                self.assertEqual(ns['_music_resolved']([7]), {7: 'one'})

    def test_unblocked_approved_request_queues_again(self):
        ns = self.ns
        artist = self.add('MusicArtist', deezer_id=9, name='Artist', rule_mode='blocked')
        job = self.add('MusicJob', dedupe_key='dz:8', payload='{}', artist_dz=9, state='skipped',
                       attempts=5, error_code='blocked')
        req = self.add('MusicRequest', user_id=1, kind='song', dz_id=8, title='Intro', tracks_json='[8]')
        self.assertEqual(ns['_music_requests_progress']([req])[req.id]['state'], 'unavailable')
        self.assertEqual(ns['_music_queue_tracks'](1, [self.track], 10)[8][0], 'unavailable')
        artist.rule_mode = None
        self.session.commit()
        fields = dict(title='Intro', subtitle='Artist', artist_dz=9, duration_ms=195000, cover_url=None)
        ns['_music_request_resolve'] = lambda *args: (fields, [self.track])
        reply, code = ns['_music_request_submit'](1, 'song', 8, 'search', 'add')
        self.assertEqual((code, reply['state'], job.state, job.bucket, job.attempts), (200, 'adding', 'ready', 0, 0))
        self.assertEqual(req.norm_key, '9:key')

    def test_owner_specific_placeholder_and_etag(self):
        ns = self.ns
        recovery.load(ns, 'app', '410')
        for uid, state in [(1, 'pending'), (2, 'rejected')]:
            self.add('MusicRequest', user_id=uid, kind='song', dz_id=8, title='Intro', tracks_json='[8]', state=state)
        etags = set()
        for uid, state in [(1, 'pending'), (2, 'rejected'), (3, 'new')]:
            songs = ns['_enrich_songs_from_library'](['dz:8'], uid)
            self.assertEqual(songs[0]['state'], state)
            etags.add(ns['_music_song_list_etag']('ml', ['dz:8'], None, uid))
        self.assertEqual(len(etags), 3)

    def test_unresolved_prefix_does_not_starve_likes_or_playlists(self):
        ns = self.ns
        ns['_MUSIC_PROMOTE_BATCH'] = 2
        playlist = self.add('MusicPlaylist', name='list', user_id=1)
        for i in (8, 9, 7):
            like = self.add('MusicLike', song_id=f'dz:{i}', user_id=1)
            entry = self.add('MusicPlaylistSong', song_id=f'dz:{i}', playlist_id=playlist.id)
        self.session.commit()
        self.assertEqual(ns['_music_promote_dz_rows'](), 0)
        self.session.remove()
        self.assertEqual(ns['_music_promote_dz_rows'](), 2)
        self.assertEqual(ns['MusicLike'].query.order_by(ns['MusicLike'].id.desc()).first().song_id, 'one')
        self.assertEqual(ns['MusicPlaylistSong'].query.order_by(ns['MusicPlaylistSong'].id.desc()).first().song_id, 'one')
        self.assertEqual(ns['_music_promote_dz_rows'](), 0)

    def test_truncated_album_cannot_be_recorded_as_complete(self):
        ns = self.ns
        ns['_music_dz_album'] = Mock(return_value=dict(id=10, artist=dict(id=9), nb_tracks=2,
                                                        tracks=dict(data=[self.track])))
        with self.assertRaises(ns['_MusicCatalogDown']):
            ns['_music_request_submit'](1, 'album', 10, 'search', 'add')
        self.assertEqual(ns['MusicRequest'].query.count(), 0)

    def test_readding_truncated_approved_album_rechecks_membership(self):
        ns = self.ns
        req = self.add('MusicRequest', user_id=1, kind='album', dz_id=10, title='A', tracks_json='[7]',
                       state='approved')
        album = dict(id=10, title='A', artist=dict(id=9), nb_tracks=2, tracks=dict(data=[dict(self.track, id=7)]))
        ns['_music_dz_album'] = Mock(return_value=album)
        self.assertEqual(ns['_music_album_objects'](1, [album])[0]['state'], 'new')
        with self.assertRaises(ns['_MusicCatalogDown']):
            ns['_music_request_submit'](1, 'album', 10, 'search', 'add')
        self.assertEqual(req.tracks_json, '[7]')
        self.assertEqual(ns['MusicJob'].query.count(), 0)
        album['tracks']['data'].append(self.track)
        reply, status = ns['_music_request_submit'](1, 'album', 10, 'search', 'add')
        self.assertEqual((status, reply), (200, dict(request_id=req.id, state='adding', tracks=[7, 8])))
        self.assertEqual(ns['_music_json_ids'](req.tracks_json), [7, 8])
        self.assertEqual(ns['_music_album_objects'](1, [album])[0]['progress'], {'done': 1, 'total': 2})
        self.assertEqual(ns['_music_jobs']([8])[8].state, 'ready')
        ns['_music_request_queue'] = Mock(side_effect=AssertionError('duplicate queue'))
        self.assertEqual(ns['_music_request_submit'](1, 'album', 10, 'search', 'add'), (reply, status))

    def test_album_needs_all_tracks_and_preserves_terminal_state(self):
        ns = self.ns
        with closing(sqlite3.connect(self.lib)) as conn:
            conn.execute("INSERT INTO albums (id, name, deezer_id, total_tracks) VALUES ('a', 'A', 10, 2)")
            conn.execute("UPDATE songs SET album_id = 'a', track_number = 1 WHERE id = 'one'")
            conn.commit()
            self.assertNotIn(10, ns['_music_library_dz']([10], [])[0])
            conn.execute("UPDATE songs SET album_id = 'a', track_number = 2 WHERE id = 'two'")
            conn.commit()
            self.assertIn(10, ns['_music_library_dz']([10], [])[0])
        req = self.add('MusicRequest', user_id=1, kind='album', dz_id=10, title='A', tracks_json='[7,8]')
        self.add('MusicJob', dedupe_key='dz:8', state='ready', bucket=0, attempts=5, payload='{}')
        obj = ns['_music_album_objects'](1, [dict(id=10, nb_tracks=2)])[0]
        self.assertEqual((obj['state'], obj['progress'], obj['request_id']), ('unavailable', {'done': 1, 'total': 2}, req.id))
        self.assertEqual(ns['_music_request_queue'](req, [dict(self.track, id=7), self.track])[0], 'unavailable')
