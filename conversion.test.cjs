// Run both manage-modal entrypoints with synthetic files and a stub server.
const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const vm = require('node:vm')
const source = fs.readFileSync(require.resolve('./static/manage-e2e.js'), 'utf8')

async function convert ({ folder, encrypt, missing, stale, reject }) {
  const files = (folder ? ['a', 'b'] : ['a']).map(id => ({
    id, name: id, size: 3, is_e2e: !encrypt, revision: id.repeat(64),
    encrypted_file_key: 'wrapped', file_key_nonce: 'nonce', encrypted_name: 'name', name_nonce: 'nonce'
  }))
  const target = folder ? { id: 5, name: 'encrypted_folder_5', file_count: 2, e2e_count: encrypt ? 0 : 2 } : files[0]
  const gets = [], posts = [], flags = [], messages = []
  const context = {
    window: { crypto: { subtle: {} } }, history: {}, document: { getElementById: () => ({ style: {} }) },
    File, Blob, FormData, setTimeout () {}, console: { error () {}, log () {} },
    OneGyCrypto: {
      hasSessionKeys: () => true, getMasterKeyFromSession: async () => ({}),
      generateFileKey: async () => ({}), encryptFileData: async () => 'payload', generateThumbnail: async () => null,
      wrapFileKeyWithMasterKey: async () => ({ encryptedFileKey: 'key', nonce: 'nonce' }),
      encryptFileName: async () => ({ encryptedName: 'name', nameNonce: 'nonce' }), extractExtension: () => '',
      unwrapFileKeyWithMasterKey: async () => ({}), decryptFileName: async () => 'real', decryptResponse: async () => 'old'
    },
    async fetch (url, options) {
      if (options?.method === 'POST') {
        posts.push([url, options.headers['X-File-Revision']])
        return Response.json(reject ? { error: 'FILE CHANGED' } : { success: true }, { status: reject ? 409 : 200 })
      }
      if (url.endsWith('/files')) return Response.json({ files })
      if (url.endsWith('/key-info')) return Response.json(files[0])
      gets.push(url)
      const file = files.find(f => url.includes('/' + f.id + '/'))
      return new Response('old', { headers: missing ? {} : { 'X-File-Revision': stale ? 'c'.repeat(64) : file.revision } })
    }
  }
  vm.runInNewContext(source, context)
  const modal = context.window.ManageModalE2E({
    refs: { e2eToggle: {} }, current: () => ({ data: target, id: target.id, type: folder ? 'folder' : 'file' }),
    cfg: () => ({ showConfirm: async () => true, getCSRFToken: () => 'fixture', showToast: (msg, kind) => messages.push(kind) }),
    beginConversion () {}, endConversion () {}, closeInternal () {}, setCurrent () {},
    saveManageSetting: async (_, value) => flags.push(value)
  })
  await (folder ? modal.handleFolderE2EToggle(encrypt) : modal.handleFileE2EToggle(encrypt))
  return { gets, posts, flags, messages }
}

for (const folder of [false, true]) {
  for (const encrypt of [true, false]) {
    test(`${folder ? 'folder' : 'file'}: ${encrypt ? 'make private' : 'make public'} uses each preview revision`, async () => {
      const { gets, posts, flags, messages } = await convert({ folder, encrypt })
      const ids = folder ? ['a', 'b'] : ['a']
      assert.deepEqual(gets.sort(), ids.map(id => encrypt ? `/file/${id}/preview` : `/f/${id}/encrypted?preview=1`))
      assert.deepEqual(posts.sort(), ids.map(id => [`/f/${id}/make-${encrypt ? 'private' : 'public'}`, id.repeat(64)]))
      assert.deepEqual(flags, folder ? [encrypt] : [])
      assert.deepEqual(messages, ['success'])
    })
  }
}

test('missing revisions, stale names and server conflicts cannot complete conversion', async () => {
  for (const options of [{ missing: true }, { stale: true }, { reject: true }]) {
    for (const folder of [false, true]) {
      for (const encrypt of [false, true]) {
        const { posts, flags, messages } = await convert({ folder, encrypt, ...options })
        assert.equal(posts.length, options.reject ? (folder ? 2 : 1) : 0)
        assert.deepEqual(flags, [])
        assert.deepEqual(messages, ['error'])
      }
    }
  }
})
