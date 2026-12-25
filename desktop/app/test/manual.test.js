'use strict';

const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const path = require('path');
const { UI_METHODS, POPOVER_METHODS, pickedFiles, mayUsePaths } = require('../src/main/ui-methods');
const { createMockEngine } = require('../dev/mock-core');

const ui = (f) => fs.readFileSync(path.join(__dirname, '../src/ui/components', f), 'utf8');
const asUrl = (code) => `data:text/javascript,${encodeURIComponent(code)}`;

// manual.js with its real words (format.js) and everything around it taken from globalThis.ctx.
const load = () => {
  const stub = asUrl(['h', 'pickRemote', 'confirmDialog', 'toast', 'toastError', 'rpc', 'bridge']
    .map((n) => `export const ${n} = (...a) => globalThis.ctx.${n}(...a);`).join('\n') + '\nexport const store = {};');
  const code = ui('manual.js').replace(/from '([^']+)'/g, (_, from) => `from ${JSON.stringify(from === './format.js' ? asUrl(ui('format.js')) : stub)}`);
  return import(asUrl(code));
};

function setup({ confirm = true, backupMax, check } = {}) {
  const engine = createMockEngine({ backupMax });
  const log = { calls: [], dialogs: [], errors: [] };
  globalThis.ctx = {
    h: (tag, attrs, ...children) => ({ tag, attrs, children }),
    pickRemote: async () => ({ id: 12, path: '/Work' }),
    confirmDialog: async (d) => { log.dialogs.push(d); return confirm; },
    toast: () => {},
    toastError: (err) => log.errors.push(err.message),
    bridge: async () => [],
    rpc: async (method, params) => {
      log.calls.push([method, params.paths]);
      return method === 'manual.check' && check ? check() : engine.call(method, params);
    },
  };
  return log;
}
const methods = (log) => log.calls.map(([m]) => m);

test('manual upload: over the backup limit asks first, exactly at it does not', async () => {
  const { manualUpload } = await load();
  let log = setup();
  await manualUpload(['/a/edge.img', '/a/small.txt']);
  assert.deepStrictEqual(methods(log), ['manual.check', 'manual.upload']);
  assert.strictEqual(log.dialogs.length, 0);

  log = setup();
  await manualUpload(['/a/big.iso', '/a/small.txt']);
  assert.deepStrictEqual(log.calls, [['manual.check', ['/a/big.iso', '/a/small.txt']], ['manual.upload', ['/a/big.iso', '/a/small.txt']]]);
  assert.strictEqual(log.dialogs[0].title, 'big.iso');
  assert.strictEqual(log.dialogs[0].message, 'Local only — files over 5 GB are not remotely backed up. Keep another copy.');
  assert.strictEqual(log.dialogs[0].confirmLabel, 'Upload anyway');
});

test('manual upload: a no uploads nothing, several files are named', async () => {
  const { manualUpload } = await load();
  const log = setup({ confirm: false });
  await manualUpload(['/a/one.iso', '/a/two.iso', '/a/small.txt']);
  assert.deepStrictEqual(methods(log), ['manual.check']);
  assert.strictEqual(log.dialogs[0].title, '2 files');
  assert.deepStrictEqual(log.dialogs[0].extra.children[0].map((li) => li.children[0]), ['one.iso', 'two.iso']);
  assert.deepStrictEqual(log.errors, []);
});

test('manual upload: backups off (limit 0) asks for every file', async () => {
  const { manualUpload } = await load();
  const log = setup({ confirm: false, backupMax: 0 });
  await manualUpload(['/a/small.txt']);
  assert.deepStrictEqual(methods(log), ['manual.check']);
  assert.strictEqual(log.dialogs[0].message, 'Local only — files are not remotely backed up. Keep another copy.');
});

test('manual upload: a failed or unreadable check uploads nothing', async () => {
  const { manualUpload } = await load();
  for (const check of [() => { throw new Error('not enough storage'); }, () => ({})]) {
    const log = setup({ check });
    await manualUpload(['/a/small.txt']);
    assert.deepStrictEqual(methods(log), ['manual.check']);
    assert.strictEqual(log.errors.length, 1);
  }
});

test('the UI may only check and upload files picked in a native dialog', () => {
  assert.ok(UI_METHODS.has('manual.check') && UI_METHODS.has('manual.upload'));
  assert.ok(!UI_METHODS.has('manual.discard'));
  assert.ok(![...POPOVER_METHODS].some((m) => m.startsWith('manual.')));
  pickedFiles.add('/a/picked.txt');
  for (const m of ['manual.check', 'manual.upload']) {
    assert.strictEqual(mayUsePaths(m, { paths: ['/a/picked.txt'] }), true);
    for (const params of [undefined, {}, { paths: '/a/picked.txt' }, { paths: ['/a/picked.txt', '/etc/passwd'] }, { paths: ['/a/../a/picked.txt'] }]) {
      assert.strictEqual(mayUsePaths(m, params), false);
    }
  }
  assert.strictEqual(mayUsePaths('transfers.list', {}), true);
});
