// node --test files_upload.test.cjs
const { test } = require('node:test')
const assert = require('node:assert/strict')
const { readFileSync } = require('node:fs')
const vm = require('node:vm')
const crypto = require('./static/crypto.js')

// Exercise both real upload transports and link helpers without booting the page.
const sessionScript = readFileSync(__dirname + '/static/upload-session.js', 'utf8')
const script = readFileSync(__dirname + '/static/files.js', 'utf8').replace(/\}\)\(\)\s*$/, `
  reload = function () {}
  window.upload = uploadFiles
  window.create = function (name) { newFolder(7, true); return nameCb(name) }
})()`)
const id = '8d4f7000-bdcd-4c1d-a5ab-22a772d71b42'
const shared = { file_id: id, needs_link_key: true, ancestor_folder_id: 7, ancestor_share_token: 'shared-parent' }
// The fixture's /upload/limits leaves four bytes for a one-shot body.
const sample = (large = false) => new File([large ? 'parts' : 'test'], 'example.txt')
const json = data => ({ ok: true, json: async () => data })

async function fixture (replies, store = (url, data) => json({ success: true, keyed: Object.keys(data.keys), failed: [] })) {
  const master = await crypto.generateMasterKey()
  const rows = [], uploads = [], requests = [], messages = []
  const saved = new Map(), sessions = [], parts = [], completions = [], forgotten = []
  const elements = {}
  class Classes extends Set {
    contains (name) { return this.has(name) }
    remove (name) { this.delete(name) }
    toggle (name, on = !this.has(name)) { if (on) this.add(name); else this.delete(name); return on }
  }
  function element () {
    const fields = {}
    return {
      classList: new Classes(), style: {}, children: [], insertBefore (row) { rows.push(row) },
      appendChild (child) { this.children.push(child) },
      setAttribute (name, value) { this[name] = String(value) }, focus () {}, select () {},
      querySelector (s) { return fields[s] ||= element() }
    }
  }
  class XHR {
    upload = {}
    open (method, url) { this.method = method; this.url = url }
    setRequestHeader (name, value) { this[name] = value }
    send (form) {
      if (this.method === 'PUT') {
        parts.push({ body: form, token: this['X-Upload-Token'], url: this.url })
        this.upload.onprogress({ loaded: form.byteLength })
        this.status = 200
        this.onload(); this.onloadend()
        return
      }
      uploads.push({ form, header: this['X-Upload-Id'], url: this.url })
      const data = replies.shift()
      this.status = data.status || 200
      this.responseText = typeof data === 'string' ? data : JSON.stringify(data)
      if (data.file_id) saved.set(data.file_id, Object.fromEntries(form))
      this.onload()
    }
  }
  async function fetch (url, options) {
    const data = typeof options.body === 'string' ? JSON.parse(options.body) : options.body
    if (url === '/upload/limits') return json({ signed_in: true, oneshot_max_bytes: 1024 * 1024 + 4, max_bytes: 1024, remote_backup_max_bytes: 1024 })
    if (url === '/upload/sessions') {
      sessions.push({ data, token: options.headers['X-Upload-Token'] })
      if (typeof replies[0] === 'string') return new Response(replies.shift())
      return Response.json({ state: 'open', session_id: 'session', chunk_count: data.chunk_count, parts_received: [] })
    }
    if (url === '/upload/sessions/session/complete') {
      completions.push(options.headers['X-Upload-Token'])
      const result = replies.shift()
      if (result instanceof Error) throw result
      if (result && result.file_id) saved.set(result.file_id, sessions.at(-1).data)
      return Response.json({ state: 'committed', result })
    }
    requests.push({ url, data })
    if (url === '/f/batch-key-info') {
      const keys = {}
      for (const key of data.file_ids) {
        const form = saved.get(key)
        keys[key] = { encrypted_file_key: form.encrypted_file_key, file_key_nonce: form.file_key_nonce }
      }
      return json({ keys })
    }
    return store(url, data)
  }
  const window = {
    matchMedia: () => ({}), addEventListener () {}, removeEventListener () {},
    showToast (msg, type) { messages.push({ msg, type }) }
  }
  const document = { readyState: 'loading', addEventListener () {}, getElementById: id => elements[id] ||= element(), createElement: element, querySelector: () => null }
  const context = vm.createContext({
    window, document, XMLHttpRequest: XHR, File, FormData, fetch, navigator: {}, AbortController, performance,
    crypto: globalThis.crypto, TextEncoder, TextDecoder, clearTimeout,
    setTimeout: (fn, ms) => setTimeout(fn, ms >= 60000 ? ms : 0),
    OneGyCrypto: { ...crypto, hasSessionKeys: () => true, getMasterKeyFromSession: () => master, generateThumbnail: () => null }
  })
  vm.runInContext(sessionScript, context)
  context.OneGyUpload = { ...window.OneGyUpload, start (options) {
    const job = window.OneGyUpload.start(options)
    return { ...job, forget () { forgotten.push(options.source.name); return job.forget() } }
  } }
  vm.runInContext(script, context)
  return { ...window, master, rows, uploads, requests, messages, sessions, parts, completions, forgotten }
}

test('a proxy page and an invalid 200 retry the same encrypted upload; only the receipt confirms it', async () => {
  const fx = await fixture(['<html>Sign in</html>', { success: true }, { file_id: id }])
  await fx.upload([sample()])
  assert.equal(fx.uploads.length, 3)
  const first = fx.uploads[0].form
  assert.ok(first.get('upload_id'))
  for (const { form, header, url } of fx.uploads) {
    assert.equal(url, '/upload')
    assert.equal(header, first.get('upload_id'))
    for (const field of ['upload_id', 'file_id', 'files', 'encrypted_file_key']) assert.equal(form.get(field), first.get(field))
  }
  assert.equal(fx.requests.length, 0)
  assert.ok(fx.rows[0].classList.has('is-done'))
  assert.deepEqual(fx.messages, [{ msg: 'UPLOAD COMPLETE', type: 'success' }])
})

test('exhausted invalid receipts and client errors never mark the row done', async () => {
  for (const replies of [[{ file_id: {} }, { file_id: ' ' }, { file_id: id, error: 'failed' }], [{ status: 400, error: 'quota' }]]) {
    const attempts = replies.length
    const fx = await fixture(replies)
    await fx.upload([sample()])
    assert.equal(fx.uploads.length, attempts)
    assert.ok(fx.rows[0].classList.has('is-err'))
    assert.ok(!fx.rows[0].classList.has('is-done'))
    assert.equal(fx.messages[0].type, 'error')
  }
})

test('small and large queues use the returned file ID and ancestor token, not the destination ID', async () => {
  for (const large of [false, true]) {
    const fx = await fixture(['<html>Proxy</html>', shared])
    const file = sample(large)
    await fx.upload([file], 19)
    let metadata
    if (large) {
      assert.equal(fx.uploads.length, 0)
      assert.equal(fx.sessions.length, 2, JSON.stringify(fx.messages))
      assert.deepEqual(fx.sessions[0], fx.sessions[1])
      const { data, token } = fx.sessions[0]
      assert.ok(token && data.upload_id)
      assert.equal(data.folder_id, 19)
      assert.equal(data.mode, 'e2ee')
      assert.equal(data.is_temp, false)
      assert.equal(data.plain_size, file.size)
      assert.equal(fx.parts.length, 1)
      assert.ok(fx.parts[0].body.byteLength > file.size)
      assert.equal(fx.parts[0].url, '/upload/sessions/session/parts/0')
      assert.equal(fx.parts[0].token, token)
      assert.deepEqual(fx.completions, [token])
      assert.deepEqual(fx.forgotten, [file.name])
      metadata = data
    } else {
      assert.equal(fx.sessions.length, 0)
      assert.equal(fx.uploads.length, 2)
      assert.equal(fx.uploads[0].header, fx.uploads[1].header)
      const form = fx.uploads[0].form
      assert.equal(form.get('folder_id'), '19')
      metadata = Object.fromEntries(form)
    }
    assert.notEqual(metadata.upload_id, id)
    assert.deepEqual(fx.requests[0].data.file_ids, [id])
    assert.deepEqual(fx.requests.map(r => r.url), ['/f/batch-key-info', '/f/batch-link-key'])
    const { scope, keys } = fx.requests[1].data
    assert.equal(scope, 'folder')
    const { linkSecret } = await crypto.deriveLinkSecret(fx.master, 'folder', shared.ancestor_share_token)
    const key = await crypto.unwrapFileKeyFromLink(keys[id].encrypted_file_key, keys[id].file_key_nonce, linkSecret)
    assert.equal(await crypto.decryptFileName(metadata.encrypted_name, metadata.name_nonce, key), file.name)
    assert.ok(fx.rows[0].classList.has('is-done'))
    assert.equal(fx.rows[0].querySelector('.fx-up-bar')['aria-valuenow'], '100')
    assert.equal(fx.messages[0].type, 'success')
  }
})

test('lost completion response retries only the same session, not the file or share', async () => {
  const fx = await fixture([new Error('connection lost'), shared])
  const file = sample(true)
  await fx.upload([file], 19)
  assert.equal(fx.sessions.length, 1)
  assert.equal(fx.parts.length, 1)
  assert.equal(fx.uploads.length, 0)
  assert.deepEqual(fx.completions, [fx.sessions[0].token, fx.sessions[0].token])
  assert.deepEqual(fx.forgotten, [file.name])
  assert.deepEqual(fx.requests.map(r => r.url), ['/f/batch-key-info', '/f/batch-link-key'])
  assert.deepEqual(fx.messages, [{ msg: 'UPLOAD COMPLETE', type: 'success' }])
})

test('a committed session without a valid receipt is not forgotten, shared or marked done', async () => {
  for (const result of [null, { ...shared, file_id: ' ' }, { ...shared, success: false }, { ...shared, error: 'failed' }]) {
    const fx = await fixture([result])
    await fx.upload([sample(true)], 19)
    assert.equal(fx.sessions.length, 1)
    assert.equal(fx.parts.length, 1)
    assert.equal(fx.completions.length, 1)
    assert.equal(fx.uploads.length, 0)
    assert.equal(fx.forgotten.length, 0)
    assert.equal(fx.requests.length, 0)
    assert.ok(fx.rows[0].classList.has('is-err'))
    assert.ok(!fx.rows[0].classList.has('is-done'))
    assert.equal(fx.rows[0].querySelector('.fx-up-actions').children.length, 0)
    assert.match(fx.messages[0].msg, /invalid upload receipt/i)
    assert.equal(fx.messages[0].type, 'error')
  }
})

test('partial batch acknowledgements flag only the unconfirmed row without re-uploading', async () => {
  const other = { ...shared, file_id: '1682c72d-2f89-44ca-aa5d-b4b8ff3aba15' }
  const fx = await fixture([shared, other], () => json({ success: true, keyed: [id, 'unrelated'], failed: [] }))
  await fx.upload([sample(), sample()], 19)
  assert.equal(fx.uploads.length, 2)
  assert.equal(fx.requests.length, 2)
  assert.equal(fx.rows.filter(row => row.classList.has('is-done')).length, 1)
  assert.equal(fx.rows.filter(row => row.querySelector('.fx-up-pct').textContent === 'SHARE INCOMPLETE').length, 1)
  assert.match(fx.messages[0].msg, /UPLOADED 2 OF 2.*SHARE-LINK.*1 UPLOADED/)
  assert.equal(fx.messages[0].type, 'error')
})

test('missing ancestor token or failed link storage is not a failed file transfer', async () => {
  for (const large of [false, true]) {
    for (const token of [null, 'shared-parent']) {
      const fx = await fixture([{ ...shared, ancestor_share_token: token }], () => { throw new Error('offline') })
      await fx.upload([sample(large)], 19)
      assert.equal(fx.uploads.length, large ? 0 : 1)
      assert.equal(fx.sessions.length, large ? 1 : 0)
      assert.equal(fx.parts.length, large ? 1 : 0)
      assert.equal(fx.completions.length, large ? 1 : 0)
      assert.equal(fx.forgotten.length, large ? 1 : 0)
      assert.equal(fx.requests.length, token ? 2 : 0)
      assert.equal(fx.rows[0].querySelector('.fx-up-pct').textContent, 'SHARE INCOMPLETE')
      assert.equal(fx.rows[0].querySelector('.fx-up-actions').children.length, 0)
      assert.match(fx.messages[0].msg, /UPLOADED 1 OF 1.*SHARE-LINK/)
      assert.equal(fx.messages[0].type, 'error')
    }
  }
})

test('a fresh shared subfolder wraps its stored name key and requires its own acknowledgement', async () => {
  for (const acknowledged of [true, false]) {
    const fx = await fixture([], (url, data) => {
      if (url === '/folder/create') return json({
        success: true, folder_id: 19, needs_link_keys: true, ancestor_share_token: shared.ancestor_share_token,
        folders: [{ id: 19, encrypted_name_key: data.get('encrypted_name_key'), name_key_nonce: data.get('name_key_nonce') }]
      })
      return json({ success: true, keyed: acknowledged ? [19] : [], failed: [] })
    })
    await fx.create('Subfolder')
    assert.deepEqual(fx.requests.map(r => r.url), ['/folder/create', '/folder/batch-name-link-key'])
    const form = fx.requests[0].data
    const wrap = fx.requests[1].data.items[0]
    assert.equal(wrap.folder_id, 19)
    const { linkSecret } = await crypto.deriveLinkSecret(fx.master, 'folder', shared.ancestor_share_token)
    const key = await crypto.unwrapFolderNameKeyFromLink(wrap.encrypted_name_key, wrap.nonce, linkSecret)
    assert.equal(await crypto.decryptFolderName(form.get('encrypted_name'), form.get('name_nonce'), key), 'Subfolder')
    assert.equal(fx.messages[0].type, acknowledged ? 'success' : 'error')
    assert.match(fx.messages[0].msg, /^FOLDER CREATED/)
  }
})
