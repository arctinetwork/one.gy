// node --test music_playback.test.cjs
const { test } = require('node:test')
const assert = require('node:assert/strict')
const { readFileSync } = require('node:fs')
const vm = require('node:vm')

const noop = () => {}
const json = data => ({ ok: true, json: async () => data })
const privateKey = 'onegy_music_private_until'

function player (prefs = {}) {
  const requests = [], listens = [], handlers = {}, saved = new Map()
  const clock = { now: Date.now(), advance (ms) { this.now += ms } }
  class Audio {
    currentTime = 0
    readyState = 1
    paused = false
    addEventListener () {}
    play () { this.paused = false; return Promise.resolve() }
    pause () { this.paused = true }
  }
  const mp = {
    audio: new Audio(), _context: 'music-library', currentIndex: 0, _loadSeq: 1, _desiredVolume: 1,
    shuffleMode: false, shuffleOrder: [0, 1, 2], shufflePos: 0, repeatMode: 'none', _suggestedStartIndex: 1,
    playlist: ['a', 'b', 'c'].map(id => ({ id, name: id, sourceUrl: 'fixture:' + id, suggested: id !== 'a' })),
    _lsGet: k => prefs[k] || null, _lsSet: (k, v) => { prefs[k] = v }, _jsonHeaders: noop,
    _ssGet: k => saved.get(k), _ssSet: (k, v) => saved.set(k, v), _ssRemove: k => saved.delete(k),
    _applyOutputVolume: noop, _resumeAudioContext: noop, _highlightPlaylistItem: noop, _updatePlayerArt: noop,
    _updatePlayButton: noop, _renderPlaylist: noop, _syncResetForLocalPlayback: noop, _updateProgressFill: noop,
    _setTitle: title => { mp.title = title }, _updateMediaSession: track => { mp.metadata = track.id }
  }
  mp.audio.src = mp.playlist[0].sourceUrl
  const addEventListener = (type, cb) => { handlers[type] = cb }
  const fetch = (url, options) => {
    if (url === '/music/api/suggest') return new Promise(resolve => requests.push(resolve))
    if (url === '/music/api/taste/prefs') return Promise.resolve(json({ autoplay: prefs.mp_autoplay !== '0', private_until: prefs[privateKey] }))
    assert.equal(url, '/music/api/listen')
    listens.push(...JSON.parse(options.body).listens)
    return Promise.resolve(json({}))
  }
  const ctx = vm.createContext({
    window: { _mpCore: mp, addEventListener }, document: { addEventListener, getElementById: noop },
    Audio, HTMLMediaElement: Audio, setInterval: () => 1, clearInterval: noop, fetch,
    Date: { now: () => clock.now, parse: Date.parse }
  })
  for (const part of ['playback', 'queue', 'listen']) {
    vm.runInContext(readFileSync(__dirname + '/static/music-player-' + part + '.js', 'utf8'), ctx)
  }
  return { mp, requests, listens, handlers, clock, saved }
}

test('crossfade commits only its own queue entry, metadata and listen', () => {
  const { mp } = player()
  mp._startCrossfade()
  mp._crossfadeAudio.currentTime = 3
  mp._onTrackEnded()
  assert.equal(mp.audio.src, 'fixture:b')
  assert.equal(mp.title, 'b')
  assert.equal(mp.metadata, 'b')
  assert.equal(mp._listenSnapshot().song_id, 'b')
  assert.equal(mp._listenSnapshot().ms_played, 3000)
})

test('changing shuffle cancels the fade; a reordered queue advances normally', () => {
  const { mp } = player()
  mp._startCrossfade()
  const side = mp._crossfadeAudio
  mp.toggleShuffle()
  assert.equal(side.paused, true)
  assert.equal(mp._crossfadeActive, false)
  assert.equal(mp.currentIndex, 0)
  assert.equal(mp.audio.src, 'fixture:a')
  mp.shuffleOrder = [0, 1, 2]
  mp._loadTrack(0)
  mp._startCrossfade()
  assert.equal(mp._crossfadeAudio.src, 'fixture:b')
  mp.shuffleOrder = [0, 2, 1]
  mp._onTrackEnded()
  assert.equal(mp.currentIndex, 2)
  assert.equal(mp.audio.src, 'fixture:c')
  assert.equal(mp.metadata, 'c')
  assert.equal(mp._listenSnapshot().song_id, 'c')
  assert.equal(mp._listenSnapshot().ms_played, 0)
})

test('disabled autoplay rejects pending suggestions and preserves newer requests', async () => {
  const { mp, requests } = player()
  const pending = mp._autoQueueSuggested()
  assert.equal(mp._autoQueueSuggested(), pending)
  mp._setAutoplay(false)
  assert.equal(await mp._autoQueueSuggested(), false)
  mp._setAutoplay(true)
  const newer = mp._autoQueueSuggested()
  requests.shift()(json({ songs: [{ id: 'stale' }] }))
  assert.equal(await pending, false)
  assert.equal(mp.playlist.length, 3)
  assert.equal(mp._autoQueuePromise, newer)
  requests.shift()(json({ songs: [{ id: 'fresh' }] }))
  assert.equal(await newer, true)
  assert.equal(mp.playlist.at(-1).id, 'fresh')
  assert.equal(mp._autoQueueLoading, false)
})

test('an autoplay response cannot start a song after disable at queue end', async () => {
  const { mp, requests } = player()
  mp.currentIndex = 2
  mp.playNext('auto')
  const pending = mp._autoQueuePromise
  mp._setAutoplay(false)
  requests.shift()(json({ songs: [{ id: 'stale' }] }))
  assert.equal(await pending, false)
  assert.equal(mp.currentIndex, 2)
  assert.equal(mp.audio.paused, true)
  assert.equal(mp.playlist.length, 3)
})

test('private playback never becomes a snapshot, checkpoint or delayed final report', () => {
  const { mp, handlers, clock, listens, saved } = player({ [privateKey]: new Date(Date.now() + 60000).toISOString() })
  mp._listenStart('pick', mp.playlist[0], 2000)
  assert.equal(mp._listenSnapshot(), null)
  clock.advance(65000)
  mp._listenEnd('done')
  mp._listenStart('pick', mp.playlist[1], 2000)
  const before = mp._listenSnapshot()
  assert.ok(before)
  handlers['musicplayer:privacy']({ detail: new Date(clock.now + 60000).toISOString() })
  assert.equal(mp._listenSnapshot(), null)
  mp._listenResume(before, mp.playlist[1])
  mp._listenCheckpoint()
  handlers.storage({ key: privateKey, newValue: null })
  mp._listenEnd('done')
  assert.equal(listens.length, 0)
  assert.equal(saved.size, 0)
  clock.advance(3000)
  mp._listenStart('pick', mp.playlist[2], 2000)
  clock.advance(1000)
  mp._listenCheckpoint()
  assert.equal(listens[0].ended_at, clock.now)
  clock.advance(3000)
  mp._listenEnd('done')
  assert.equal(listens[1].ended_at, clock.now)
  assert.equal(listens[1].song_id, 'c')
})
