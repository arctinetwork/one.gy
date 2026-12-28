'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

// Run the picker with a stub bridge and DOM, without Electron or a live engine.
function load(rpc) {
  const context = {
    rpc,
    h: (tag, attrs, ...children) => ({ tag, ...attrs, children }),
    append: (node, ...children) => node.children.push(...children),
    clear: (node) => { node.children.length = 0; },
    bytes: String,
    icon: () => null,
  };
  for (const file of ['dialog', 'tree-picker']) {
    const source = fs.readFileSync(path.join(__dirname, `../src/ui/components/${file}.js`), 'utf8');
    vm.runInNewContext(source.replace(/^import [^;]+;/gm, '').replace(/^export /gm, ''), context);
  }
  return context;
}

async function picker(rpc, mode = 'items') {
  const { el } = load(rpc).treePicker({ mode });
  await new Promise(setImmediate);
  return { rows: el.children[1].children, status: el.children[2].textContent };
}

test('picker merges folders and files from every page', async () => {
  const calls = [];
  const { rows, status } = await picker(async (method, params) => {
    calls.push([method, params.folder_id, params.folders_only, params.offset]);
    if (!params.offset) return { folders: [{ id: 1, name: 'Work' }], files: [], next_offset: 1 };
    return { folders: [], files: [{ id: 'a', name: 'Report' }] };
  });
  assert.deepEqual(calls, [['remote.list', null, false, 0], ['remote.list', null, false, 1]]);
  assert.equal(status, '');
  assert.deepEqual(rows.map((row) => row.children[1].children[1].children[0]), ['Work', 'Report']);
});

test('folder picker stops on a repeated offset without showing partial results', async () => {
  const { rows, status } = await picker(async (_, params) => {
    assert.equal(params.folders_only, true);
    return { folders: [{ id: 1, name: 'Work' }], files: [], next_offset: 1 };
  }, 'folder');
  assert.match(status, /offset/);
  assert.equal(rows.some((row) => row.role === 'listitem'), false);
});

test('dialog cannot confirm the previous folder while navigating or after a failed load', async () => {
  const pending = [];
  const context = load(() => new Promise((resolve, reject) => pending.push({ resolve, reject })));
  context.document = { body: { append() {} } };
  const h = context.h;
  context.h = (...args) => ({ ...h(...args), addEventListener() {}, showModal() {}, close() {}, remove() {} });
  const open = context.openDialog;
  let dialog;
  let body;
  context.openDialog = (options) => {
    body = options.body;
    dialog = open(options);
    return dialog;
  };
  const result = context.pickRemote({ title: 'Upload here' });
  const confirm = dialog.buttons[1];
  assert.equal(confirm.disabled, true);
  const root = { folders: [{ id: 727, name: 'Chosen' }], files: [] };
  pending.shift().resolve(root);
  await new Promise(setImmediate);
  assert.equal(confirm.disabled, false);
  const [bar, list, status] = body.children;
  list.children[0].children[1].onclick();
  assert.equal(confirm.disabled, true);
  bar.children[1].children[0].oninput({ target: { value: '' } });
  assert.equal(list.children.length, 0);
  await confirm.onclick(); // also guard a queued click
  assert.equal(confirm.disabled, true);
  pending.shift().reject(new Error('Offline'));
  await new Promise(setImmediate);
  assert.equal(status.textContent, 'Offline');
  assert.equal(confirm.disabled, true);
  bar.children[0].children[0].onclick();
  pending.shift().resolve(root);
  await new Promise(setImmediate);
  list.children[0].children[1].onclick();
  pending.shift().resolve({ folders: [], files: [] });
  await new Promise(setImmediate);
  assert.equal(confirm.disabled, false);
  await confirm.onclick();
  assert.deepEqual({ ...await result }, { id: 727, path: '/Chosen' });
});
