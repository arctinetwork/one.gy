// node --test note_editor.test.cjs. Fake DOM, keys and HTTP; no app or network.
const test = require('node:test')
const assert = require('node:assert/strict')
const vm = require('node:vm')
const source = require('node:fs').readFileSync(require.resolve('./static/notes.js'), 'utf8')
const ok = data => ({ ok: true, json: async () => data })
const saved = version => ok({ success: true, content_version: version, etag: 'v' + version })
const ciphertext = text => Buffer.concat([Buffer.alloc(17), Buffer.from(text)]).toString('base64')
const version = ok({ id: 4, encrypted_content: ciphertext('history') })
function deferred () {
  let resolve
  const promise = new Promise(r => { resolve = r })
  return { promise, resolve }
}

function editor (...responses) {
  const calls = [], messages = [], items = {}, head = {}
  const body = { isConnected: true, text: 'working copy', querySelectorAll: () => [], replaceChildren (f) { this.text = f.textContent } }
  const elements = { ntBody: body, ntTitle: { isConnected: true, value: 'Title' }, ntSearch: {} }
  const env = {
    window: { confirm: () => true, showToast: (m, kind) => messages.push([m, kind]) },
    document: {
      readyState: 'loading', addEventListener () {}, querySelector () {}, getElementById: id => elements[id],
      createElement: () => ({ content: { childNodes: [] }, set innerHTML (s) { this.content.textContent = s } })
    },
    list: { querySelector: s => s === '.nt-items' ? items : s === '.nt-list-head' ? head : null,
      querySelectorAll: () => [], classList: { toggle () {}, remove () {} } },
    TextEncoder, TextDecoder, btoa, atob, CSS: { escape: String }, location: { href: 'https://example.invalid/notes' },
    setTimeout (fn, delay) { if (!delay) queueMicrotask(fn) }, clearTimeout () {},
    OneGyCrypto: {
      hasSessionKeys: () => true, getMasterKeyFromSession: () => ({}), unwrapFileKeyWithMasterKey: () => ({}),
      encryptFileData: bytes => Buffer.concat([Buffer.alloc(17), bytes]), decryptFileData: bytes => bytes.slice(17),
      encryptFileName: text => ({ encryptedName: text, nameNonce: 'nonce' }), decryptFileName: text => text,
      unwrapFolderNameKey: () => ({}), decryptFolderName: text => text
    },
    fetch (url, init) {
      calls.push({ url, method: init.method || 'GET', headers: init.headers, fields: init.body && JSON.parse(init.body) })
      if (!responses.length) throw new Error('Unexpected request: ' + url)
      return responses.shift()
    }
  }
  vm.runInNewContext(source.replace(/\}\)\(\)\s*$/, `
    listEl = list; editorEl = {}
    sanitizeElementHtml = editorText = el => el.text
    window.test = { S, cacheNote, noteCache, putMetadata, fetchNote, saveNote, restoreVersion, markDirty,
      loadNotes, renderList, indexBodies, indexedBody, setBodyText, changeTrashedNotebook, emptyTrash }
  })()`), env)
  const api = env.window.test
  const n = { id: 'a', content_version: 1, _title: 'Title' }
  Object.assign(api.S, { noteId: 'a', noteKey: {}, ver: 1, meta: { ...n }, currentType: 'document', editorReady: true, notes: [n] })
  return { ...api, calls, messages, items, head, body, n, window: env.window }
}

test('pin from list v2 cannot promote a closed v1 body to v3', async () => {
  const e = editor(saved(3), ok({ id: 'a', content_version: 3, encrypted_content: ciphertext('current') }))
  e.cacheNote('a', 'v1', e.S.meta, 'stale')
  e.setBodyText('a', 'stale', 1)
  e.S.noteId = e.S.meta = null
  e.n.content_version = 2
  await e.putMetadata('a', { is_pinned: true })
  assert.equal(e.calls[0].fields.expected_content_version, 2)
  assert.equal(e.n.content_version, 3)
  assert.equal(e.indexedBody(e.n), null)
  assert.equal((await e.fetchNote('a')).d.encrypted_content, ciphertext('current'))
  assert.equal(e.calls[1].headers['If-None-Match'], undefined)
})

test('metadata keeps a matching open cached body and search version', async () => {
  const e = editor(saved(2))
  e.cacheNote('a', 'v1', e.S.meta, 'same')
  e.setBodyText('a', 'same', 1)
  await e.putMetadata('a', { is_pinned: true })
  assert.equal(e.noteCache.get('a').etag, 'v2')
  assert.equal(e.indexedBody(e.n).text, 'same')
  assert.equal(e.S.ver, 2)
})

test('non-JSON, empty and incorrect success responses cannot acknowledge a save', async () => {
  for (const response of [{ ok: true, json: async () => JSON.parse('<html>') }, ok({}), ok(null), ok({ content_version: 2 }), saved(3)]) {
    const e = editor(response)
    e.markDirty()
    await e.saveNote()
    assert.equal(e.calls.length, 1)
    assert.equal(e.S.dirty, true)
    assert.equal(e.S.ver, 1)
    assert.equal(e.S.saveFailures, 1)
  }
})

test('restore waits for in-flight save, flushes the latest edit and waits for a retained snapshot', async () => {
  const initial = deferred(), restore = deferred()
  const e = editor(initial.promise, saved(3), version, restore.promise)
  e.markDirty()
  const saving = e.saveNote()
  e.body.text = 'latest edit'
  e.markDirty()
  const restoring = e.restoreVersion('a', 4, 'then')
  await new Promise(setImmediate)
  assert.equal(e.calls.length, 1)
  initial.resolve(saved(2))
  await saving
  await new Promise(setImmediate)
  assert.deepEqual(e.calls.map(x => x.method), ['PUT', 'PUT', 'GET', 'PUT'])
  assert.equal(e.calls[1].fields.encrypted_content, ciphertext('latest edit'))
  assert.equal(e.calls[3].fields.expected_content_version, 3)
  assert.equal(e.calls[3].fields.force_version, true)
  assert.equal(e.calls[3].fields.encrypted_content, ciphertext('history'))
  assert.equal(e.body.text, 'latest edit')
  assert.equal(e.messages.length, 0)
  restore.resolve(ok({ success: true, content_version: 4, version_saved: true }))
  await restoring
  assert.equal(e.S.ver, 4)
  assert.equal(e.body.text, 'history')
  assert.equal(e.messages.at(-1)[1], 'success')
})

test('invalid flush or refused restore leaves the original editor intact', async () => {
  const e = editor(ok({}))
  e.markDirty()
  await e.restoreVersion('a', 4, 'then')
  assert.equal(e.calls.length, 1)
  assert.equal(e.S.dirty, true)
  assert.equal(e.body.text, 'working copy')
  for (const response of [saved(2), { ok: false, status: 413, json: async () => ({ error: 'NO ROOM' }) }]) {
    const f = editor(version, response)
    await f.restoreVersion('a', 4, 'then')
    assert.equal(f.calls.length, 2)
    assert.equal(f.S.ver, 1)
    assert.equal(f.body.text, 'working copy')
    assert.equal(f.messages.at(-1)[1], 'error')
  }
})

test('typing while a version loads cancels restore', async () => {
  const read = deferred(), e = editor(read.promise)
  const restoring = e.restoreVersion('a', 4, 'then')
  await new Promise(setImmediate)
  e.markDirty()
  read.resolve(version)
  await restoring
  assert.equal(e.calls.length, 1)
  assert.equal(e.S.dirty, true)
  assert.equal(e.body.text, 'working copy')
})

test('late restore cannot overwrite a newer edit or authorize another mount of the old body', async () => {
  for (const reopen of [true, false]) {
    const write = deferred(), e = editor(version, write.promise)
    const restoring = e.restoreVersion('a', 4, 'then')
    await new Promise(setImmediate)
    assert.equal(e.calls.length, 2)
    if (reopen) {
      e.S.openSeq++
      e.cacheNote('a', 'v1', e.S.meta, e.body.text)
    } else {
      e.body.text = 'new work'
      e.markDirty()
    }
    write.resolve(ok({ success: true, version_saved: true, content_version: 2, etag: 'v2' }))
    await restoring
    assert.equal(e.body.text, reopen ? 'working copy' : 'new work')
    assert.equal(e.S.ver, reopen ? 1 : 2)
    assert.equal(e.S.dirty, !reopen)
    assert.equal(e.noteCache.has('a'), false)
  }
})

test('search drops stale matches, ignores mismatched bulk results and retries transient failures', async () => {
  const old = ok({ notes: [{ id: 'a', content_version: 1, encrypted_search_text: 'stale' }] })
  const e = editor(old, { ok: false }, ok({ notes: [] }), ok({ id: 'a', content_version: 2, encrypted_content: ciphertext('fresh') }))
  e.setBodyText('a', 'stale', 1)
  e.n.content_version = 2
  e.renderList('stale')
  assert.doesNotMatch(e.items.innerHTML, /data-note=/)
  await e.indexBodies()
  assert.equal(e.calls.length, 2)
  assert.equal(e.indexedBody(e.n), null)
  e.renderList('fresh')
  await e.indexBodies()
  assert.equal(e.calls.length, 4)
  assert.match(e.items.innerHTML, /data-note="a"/)
  assert.equal(e.indexedBody(e.n).text, 'fresh')
})

test('late bulk search response cannot replace a newer save', async () => {
  const read = deferred(), e = editor(read.promise, saved(2))
  e.S.query = 'working'
  const indexing = e.indexBodies()
  await new Promise(setImmediate)
  e.markDirty()
  await e.saveNote()
  read.resolve(ok({ notes: [{ id: 'a', content_version: 1, encrypted_search_text: 'stale' }] }))
  await indexing
  assert.equal(e.indexedBody(e.n).text, 'working copy')
})

test('notebook-only trash renders escaped names, restores or confirms permanent deletion, refreshes counts', async () => {
  for (const permanent of [false, true]) {
    const e = editor(ok({ items: [{ type: 'notebook', id: 8, encrypted_name: 'A < B' }] }), ok({ success: true }), ok({ items: [] }), ok({ notebooks: [], trash_count: 0 }))
    e.S.view = 'trash'
    await e.loadNotes()
    assert.equal(e.calls[0].url, '/notes/api/trash')
    assert.match(e.items.innerHTML, /A &lt; B/)
    assert.match(e.items.innerHTML, /data-restore-notebook/)
    assert.match(e.items.innerHTML, /data-delete-notebook/)
    assert.match(e.head.outerHTML, /ntEmptyTrash/)
    assert.equal(e.S.trashCount, 1)
    if (permanent) {
      e.window.confirm = () => false
      await e.changeTrashedNotebook(8, true)
      assert.equal(e.calls.length, 1)
      e.window.confirm = () => true
    }
    await e.changeTrashedNotebook(8, permanent)
    assert.equal(e.calls[1].method, permanent ? 'DELETE' : 'POST')
    assert.equal(e.calls[1].url, '/notes/api/notebooks/8' + (permanent ? '?permanent=true' : '/restore'))
    assert.equal(e.S.trashCount, 0)
    assert.match(e.items.innerHTML, /Trash is empty/)
  }
})
