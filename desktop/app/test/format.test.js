'use strict';

const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const path = require('path');

// src/ui is plain ES modules without a package "type"; format.js has no imports.
const load = () => import(`data:text/javascript,${encodeURIComponent(fs.readFileSync(path.join(__dirname, '../src/ui/components/format.js'), 'utf8'))}`);

test('transferStatus: short, and no byte counts that change with the phase', async () => {
  const { transferStatus } = await load();
  const t = { state: 'active', direction: 'up', size: 1e8, done: 5e7, bps: 0, phase: 'preparing', note: null };
  assert.strictEqual(transferStatus(t), 'Preparing');
  assert.strictEqual(transferStatus({ ...t, phase: 'transferring' }), 'Uploading');
  assert.strictEqual(transferStatus({ ...t, phase: 'transferring', bps: 5e6 }), '5.0 MB/s · 10 s left');
  assert.strictEqual(transferStatus({ ...t, phase: 'finishing', direction: 'down' }), 'Checking the download');
  assert.strictEqual(transferStatus({ ...t, phase: 'retrying', note: 'Server busy, next try in 8 s' }), 'Server busy, next try in 8 s');
  assert.strictEqual(transferStatus({ ...t, phase: 'transferring', note: 'Nothing moved for 20 s' }), 'Uploading · Nothing moved for 20 s');
  assert.strictEqual(transferStatus({ ...t, state: 'paused', phase: '' }), 'Paused');
  assert.strictEqual(transferStatus({ ...t, state: 'queued', phase: '' }), 'Queued');
  assert.strictEqual(transferStatus({ ...t, state: 'queued', phase: '', note: 'Uploads are paused' }), 'Uploads are paused');
});

test('backupInfo: the engine\'s word for finished uploads only, unknown shows nothing', async () => {
  const { backupInfo } = await load();
  const t = { state: 'done', direction: 'up', result: { backup_status: 'size' } };
  assert.strictEqual(backupInfo(t).label, 'Local only');
  assert.strictEqual(backupInfo({ ...t, result: { backup_status: 'pending' } }).label, 'Backup pending');
  for (const status of ['', 'new_word', 'constructor', undefined]) assert.strictEqual(backupInfo({ ...t, result: { backup_status: status } }), null);
  assert.strictEqual(backupInfo({ ...t, result: undefined }), null);
  assert.strictEqual(backupInfo({ ...t, state: 'active' }), null);
  assert.strictEqual(backupInfo({ ...t, direction: 'down' }), null);
});

test('localOnlyNote: the site\'s words and units', async () => {
  const { localOnlyNote } = await load();
  assert.strictEqual(localOnlyNote(5 * 1024 ** 3), 'Local only — files over 5 GB are not remotely backed up. Keep another copy.');
  assert.strictEqual(localOnlyNote(1.5 * 1024 ** 3), 'Local only — files over 1.5 GB are not remotely backed up. Keep another copy.');
  assert.strictEqual(localOnlyNote(0), 'Local only — files are not remotely backed up. Keep another copy.');
});

test('keepSlots: rows keep their place, a new one takes a freed place', async () => {
  const { keepSlots } = await load();
  assert.deepStrictEqual(keepSlots([], ['a', 'b']), ['a', 'b']);
  assert.deepStrictEqual(keepSlots(['a', 'b', 'c'], ['d', 'c', 'a']), ['a', 'd', 'c']);
  assert.deepStrictEqual(keepSlots(['a', 'b', 'c'], ['c']), ['c']);
  assert.deepStrictEqual(keepSlots(['a'], ['c', 'b', 'a']), ['a', 'c', 'b']);
});
