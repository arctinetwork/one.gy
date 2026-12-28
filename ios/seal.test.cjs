// macOS: node ios/seal.test.cjs
const assert = require('node:assert/strict');
const {execFileSync} = require('node:child_process');
const {createHash, randomBytes} = require('node:crypto');
const fs = require('node:fs');
const {tmpdir} = require('node:os');
const {join} = require('node:path');
const c = require('../static/crypto.js');

const chunk = 4 * 1024 * 1024;
const cases = [['.hidden', 0], ['a.private-name', 21], ['été.HEIC', chunk], ['夏.trip.MP4', 2 * chunk + 31]];

async function test(root) {
  const bin = join(root, 'SealTests');
  execFileSync('swiftc', ['Seal.swift', 'SealTests.swift', '-o', bin], {cwd: __dirname});
  for (const [i, [name, size]] of cases.entries()) {
    const dir = join(root, String(i));
    fs.mkdirSync(dir);
    fs.writeFileSync(join(dir, 'name'), name);
    fs.writeFileSync(join(dir, 'source'), randomBytes(size));
  }
  execFileSync(bin, [root, String(cases.length)]);
  const master = await c.importRecoveryKey(Buffer.from(Array.from({length: 32}, (_, i) => i)).toString('base64'));
  for (const [i, [name, size]] of cases.entries()) {
    const read = path => fs.readFileSync(join(root, String(i), path));
    const m = JSON.parse(read('session.json'));
    assert.equal(m.mode, 'e2ee');
    assert.ok(!('folder_id' in m || 'upload_id' in m || 'name' in m));
    assert.equal(m.stored_extension, c.extractExtension(name));
    const key = await c.unwrapFileKeyWithMasterKey(m.encrypted_file_key, m.file_key_nonce, master);
    assert.equal(await c.decryptFileName(m.encrypted_name, m.name_nonce, key), name);
    const header = Buffer.from(m.header_b64, 'base64');
    assert.equal(header.length, 17);
    assert.equal(header[0], 2);
    assert.equal(header.readUInt32BE(1), m.chunk_count);
    assert.equal(m.chunk_count, Math.ceil(size / chunk) || 1);
    const parts = Array.from({length: m.chunk_count}, (_, j) => read(`${j}.part`));
    const wire = Buffer.concat([header, ...parts]);
    assert.equal(wire.length, m.cipher_size);
    assert.equal(createHash('sha256').update(wire).digest('hex'), m.cipher_sha256);
    const decrypted = await c.decryptFileData(Uint8Array.from(wire).buffer, key);
    assert.ok(read('source').equals(Buffer.from(decrypted)), `decryption mismatch: ${name}`);
  }
}

const root = fs.mkdtempSync(join(tmpdir(), 'seal-'));
test(root).then(() => console.log('BackupSeal: Swift to crypto.js passed'))
  .finally(() => fs.rmSync(root, {recursive: true, force: true}));
