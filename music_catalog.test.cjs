const { test } = require('node:test')
const assert = require('node:assert/strict')
const vm = require('node:vm')
const fs = require('node:fs')

async function album (state) {
  const head = {}, calls = []
  let timer, current
  const boot = { request_level: 'add' }
  const context = {
    window: { MU_BOOT: boot }, MU_BOOT: boot,
    document: { addEventListener () {}, getElementById: id => id === 'muCatHead' ? head : null },
    setTimeout (fn) { timer = fn; return 1 }, clearTimeout () { timer = null },
    fetch: async (url, options) => {
      calls.push(JSON.parse(options.body))
      return { ok: true, json: async () => ({ requests: { 12: { state: 'unavailable', done: 1, total: 2 } } }) }
    }
  }
  vm.runInNewContext(fs.readFileSync('static/music-catalog.js', 'utf8'), context)
  const data = { dz_id: 9, state, request_id: 12, total_tracks: 2, progress: { done: 1, total: 2 } }
  const noop = () => ''
  const api = context.window.MuCatalog({
    S: { at: ['catalog-album', 9] }, view: { querySelector: s => s === '#muCatHead', querySelectorAll: () => [] },
    jget: async () => ({ album: data, tracks: [{ id: 'dz:1', state: 'ready', library: { id: 'one' } }] }),
    setCur (c) { current = c }, cur: () => current, isCurrentView: () => true, render: h => { head.innerHTML = h },
    playButton: h => h, setActive: noop, startView: noop, wash: noop, hero: noop, cover: noop, typeLabel: noop,
    facts: noop, artistLinks: noop, esc: noop, plural: noop, totalDur: noop, trackList: noop, empty: noop, csrf: noop
  })
  await api.views['catalog-album'](9)
  api.afterRender()
  return { head, api, data, calls, timer: () => timer }
}

test('one visible track does not complete a partial album', async () => {
  const { head, api, data } = await album('new')
  assert.match(head.innerHTML, /Add to library/)
  assert.match(api.cardAction(data, 'album'), /data-cat-act/)
})

test('album request resumes polling after reload and stops when unavailable', async () => {
  const { timer, head, api, calls, data } = await album('adding')
  assert.match(head.innerHTML, /Adding/)
  await timer()()
  assert.deepEqual(calls, [{ songs: [], requests: [12] }])
  assert.match(head.innerHTML, /Not available/)
  assert.equal(api.cardNote(data, 'album'), 'Not available')
  assert.equal(timer(), null)
})
