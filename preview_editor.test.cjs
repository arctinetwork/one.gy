'use strict'

// Run the browser entrypoints with local responses only. No account or server needed.
const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const os = require('node:os')
const { execFileSync } = require('node:child_process')

async function exercise(temp, encrypted) {
  const check = (ok, message) => { if (!ok) throw Error(message) }
  const find = s => document.querySelector(s)
  const wait = async fn => {
    for (let i = 0; i < 60; i++) {
      if (fn()) return
      await new Promise(resolve => setTimeout(resolve, 10))
    }
    throw Error('Timed out: ' + fn)
  }
  const dirty = () => !window.dispatchEvent(new Event('beforeunload', { cancelable: true }))
  const first = '1'.repeat(64), second = '2'.repeat(64)
  const calls = [], uploads = []
  let resolveSave, filename
  const original = new Blob(['original\r\nline'])
  const blobs = new Map()
  URL.createObjectURL = blob => { const url = 'blob:test-' + Math.random(); blobs.set(url, blob); return url }
  URL.revokeObjectURL = url => blobs.delete(url)
  window.OneGyCrypto = {
    hasSessionKeys: () => true, getMasterKeyFromSession: async () => ({}),
    unwrapFileKeyWithMasterKey: async () => ({}), decryptResponse: async r => r.blob(),
    decryptFileName: async () => 'encrypted_report.txt',
    encryptFileName: async name => { filename = name; return { encryptedName: 'name', nameNonce: 'nonce' } },
    encryptFileForUpload: async bytes => ({ encryptedBlob: new Blob([bytes]), encryptedFileKey: 'key', fileKeyNonce: 'nonce' })
  }
  window.fetch = async (url, options = {}) => {
    calls.push(url)
    if (url.endsWith('/key-info')) return Response.json({ encrypted_name: 'name', name_nonce: 'nonce', encrypted_file_key: 'key', file_key_nonce: 'nonce' })
    if (url.endsWith('/manage-data')) return Response.json({})
    if (url.endsWith('/save-content')) {
      uploads.push(options)
      if (uploads.length === 1) return new Promise(resolve => { resolveSave = resolve })
      if (uploads.length === 2) return Response.json({ error: 'File changed elsewhere' }, { status: 409 })
      if (uploads.length === 3) return new Response('<html>bad receipt</html>')
      return Response.json({ success: true, revision: '3'.repeat(64) })
    }
    if (url.endsWith('/preview') || url.endsWith('/encrypted?preview=1')) return new Response(original, { headers: { 'X-File-Revision': first } })
    throw Error('Unexpected request: ' + url)
  }
  const name = 'encrypted_report.txt'
  if (temp) {
    find('.temp-browser-row').dataset.e2e = String(encrypted)
    find('.file-icon-preview').click()
  } else {
    window.FxPreview.open({ id: 'a', name, extension: 'txt', size: 14, is_e2e: encrypted })
  }
  const editor = temp ? '.preview-editor-code' : '.preview-ed-ta'
  await wait(() => find(editor))
  const field = find(editor), save = find(temp ? '.preview-editor-save' : '.preview-ed-save')
  const download = find('#previewDownloadBtn'), oldUrl = download.href
  if (encrypted) check(calls.includes('/f/a/encrypted?preview=1'), 'missing owner preview')
  const type = str => {
    if (temp) field.textContent = str + '\n'
    else field.value = str
    field.dispatchEvent(new Event('input', { bubbles: true }))
  }
  check(!dirty(), 'clean on open')
  type('submitted\nline')
  check(dirty(), 'missing unload guard')
  if (temp) check(find('[data-update-hold]'), 'missing reload hold')
  save.click()
  await wait(() => resolveSave)
  check(uploads[0].headers['X-File-Revision'] === first, 'missing initial revision')
  if (encrypted) check(filename === name, 'legitimate encrypted_ name rejected')
  type('later edit')
  resolveSave(Response.json({ success: true, revision: second }))
  await wait(() => !save.disabled)
  check(dirty(), 'edit during save lost')
  if (encrypted || !temp) {
    check(!blobs.has(oldUrl), 'old blob retained')
    check(await blobs.get(download.href).text() === 'submitted\r\nline', 'download differs from submitted text')
  }
  for (const count of [2, 3, 4]) {
    save.click()
    await wait(() => uploads.length === count && !save.disabled || count === 4 && !dirty())
    check(uploads[count - 1].headers['X-File-Revision'] === second, 'revision changed without valid receipt')
    check(dirty() === (count < 4), 'wrong unsaved state after response ' + count)
  }
  if (temp) check(!find('[data-update-hold]'), 'save did not release reload hold')
}

for (const temp of [false, true]) for (const encrypted of [false, true]) {
  test(`${temp ? 'temporary' : 'drive'} ${encrypted ? 'encrypted' : 'plain'} editor`, t => {
    const root = fs.mkdtempSync(path.join(os.tmpdir(), 'onegy-preview-'))
    t.after(() => fs.rmSync(root, { recursive: true, force: true }))
    const script = fs.readFileSync(path.join(__dirname, 'static', temp ? 'temp-preview.js' : 'preview.js'), 'utf8')
    const page = path.join(root, 'editor.html')
    fs.writeFileSync(page, `<!doctype html><meta charset="utf-8"><title>pending</title>
      <div class="temp-browser-row" data-file-id="a" data-file-name="encrypted_report.txt" data-extension="txt" data-size="14" data-previewable="true"><button class="file-icon-preview">Open</button></div>
      <div id="previewModal"><div id="previewActions"></div><div id="previewBody"></div>
        <span id="previewFileName"></span><span id="previewResolution"></span><a id="previewDownloadBtn"></a>
        <button id="previewPrev"></button><button id="previewNext"></button><span id="previewCount"></span><div id="previewStrip"></div></div>
      <script>window.onerror = m => { document.title = String(m) }</script>
      <script>${script}</script><script>addEventListener('load', () => (${exercise})(${temp}, ${encrypted}).then(() => document.title = 'passed', e => document.title = String(e)))</script>`)
    const args = ['--headless', '--disable-gpu', '--disable-background-networking', '--disable-component-update',
      '--host-resolver-rules=MAP * ~NOTFOUND', '--user-data-dir=' + path.join(root, 'profile'),
      '--virtual-time-budget=4000', '--dump-dom', 'file://' + page]
    const dom = execFileSync(process.env.CHROMIUM || 'chromium', args, { encoding: 'utf8', timeout: 20000, stdio: ['ignore', 'pipe', 'pipe'] })
    assert.equal(dom.match(/<title>(.*?)<\/title>/s)?.[1], 'passed')
  })
}
