'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const vm = require('node:vm');
const { readIgnoreRules } = require('../src/main/read-ignore-rules');

test('root rules distinguish missing, empty, exact UTF-8 text and unsafe files', async (t) => {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'onegy-rules-'));
  t.after(() => fs.rm(root, { recursive: true, force: true }));
  const file = path.join(root, '.onegyignore');
  await assert.rejects(readIgnoreRules('relative'));
  assert.equal(await readIgnoreRules(root), null);
  for (const text of ['', '\uFEFF# café\r\n-:*.tmp']) {
    await fs.writeFile(file, text);
    assert.equal(await readIgnoreRules(root), text);
  }
  await fs.writeFile(file, Buffer.from([0xff]));
  await assert.rejects(readIgnoreRules(root));
  await fs.unlink(file);
  if (process.platform !== 'win32') {
    await fs.symlink('missing', file);
    await assert.rejects(readIgnoreRules(root), /regular file/);
    await fs.unlink(file);
  }
  await fs.mkdir(file);
  await assert.rejects(readIgnoreRules(root), /regular file/);
});

// Drive the real step handlers without Electron, a browser or a live engine.
async function wizard(original, type = 'full') {
  const source = await fs.readFile(path.join(__dirname, '../src/ui/screens/wizard.js'), 'utf8');
  const state = { original, local: '/a', remote: 1, files: 1, calls: [] };
  const nodes = [];
  const document = { activeElement: null };
  const h = (tag, attrs, ...children) => {
    const el = {
      tag, ...attrs, children, textContent: children[0],
      focus() { document.activeElement = this; },
      contains(node) { return node === this || children.includes(node); },
      append(...items) { children.push(...items); },
    };
    nodes.push(el);
    return el;
  };
  const noop = () => {};
  const timers = [];
  const context = {
    document, h, icon: noop, clear: noop, append: noop, fill: noop, field: () => ({}), row: () => ({}), switchInput: noop,
    callout: noop, pageHead: noop, syncOptionsForm: noop, toast: noop, navigate: noop, loadSyncs: async () => {},
    newSyncConfig: () => ({ name: '', encryption: 'e2ee' }), newRules: () => 'defaults',
    describeRules: noop, parseRules: noop, count: noop, bytes: noop, basename: (p) => path.basename(p),
    SYNC_TYPES: { full: {}, two_way: {}, mirror: {}, backup: {} },
    store: { account: { signed_in: true }, syncs: new Map() },
    treePicker: ({ onChange }) => {
      state.select = onChange;
      onChange(null);
      queueMicrotask(() => onChange({ id: state.remote, path: '/remote' }));
      return {};
    },
    syncFilter: (options) => { state.filter = options; return {}; },
    setTimeout: (fn) => timers.push(fn), clearTimeout: noop,
    bridge: async (name, root) => {
      if (name === 'pickFolder') return state.local;
      assert.equal(name, 'readIgnoreRules');
      assert.equal(root, state.local);
      if (state.original instanceof Error) throw state.original;
      return state.original;
    },
    rpc: async (method, params) => {
      state.calls.push({ method, ...params });
      if (method === 'syncs.validate') {
        if (state.validating) state.validating();
        return { ok: true, local: { files: state.files }, remote: { files: 1 } };
      }
      return {};
    },
  };
  vm.runInNewContext(source.replace(/^import [^;]+;/gm, '').replace(/^export /gm, ''), context);
  const flush = async () => {
    await new Promise(setImmediate);
    while (timers.length) await timers.shift()();
  };
  state.flush = flush;
  context.mount({}, { type, localPath: state.local });
  await flush();
  state.button = (label) => nodes.findLast((n) => n.tag === 'button' && n.textContent === label);
  state.click = async (...labels) => {
    for (const label of labels) {
      const button = state.button(label);
      assert.ok(button && !button.disabled, label);
      await button.onclick();
      await flush();
    }
  };
  state.choose = async (value) => {
    nodes.findLast((n) => n.name === 'initial' && n.value === value).onchange();
    await flush();
  };
  state.changeType = (label) => nodes.findLast((n) => n.role === 'radio' && n.children[1].textContent === label).onclick();
  state.approve = () => { nodes.findLast((n) => n.type === 'checkbox').checked = true; };
  state.last = (method) => state.calls.findLast((c) => c.method === `syncs.${method}`);
  return state;
}

test('unchanged defaults, empty files and existing rules stay out of both requests', async () => {
  for (const original of [null, '', '-:private\r\n']) {
    const w = await wizard(original);
    await w.click('Continue');
    assert.equal(w.filter.text, original ?? 'defaults');
    await w.click('Continue', 'Start sync');
    assert.ok(!('ignore_rules' in w.last('preview').config));
    assert.ok(!('ignore_rules' in w.last('create').config));
    assert.equal(w.last('create').expected_ignore_rules, original);
    assert.ok(!('expected_ignore_rules' in w.last('preview')));
  }
});

test('existing rules need explicit replacement approval, including clearing them', async () => {
  const w = await wizard('-:private');
  await w.click('Continue');
  w.filter.onChange('');
  await w.click('Continue', 'Start sync');
  assert.equal(w.last('preview').config.ignore_rules, '');
  assert.equal(w.last('create'), undefined);
  w.approve();
  await w.click('Start sync');
  assert.equal(w.last('create').config.ignore_rules, '');
  assert.equal(w.last('create').expected_ignore_rules, '-:private');
});

test('edited rules send the exact reviewed file or explicit absence to create', async () => {
  for (const original of [null, '', '\uFEFF-:private\r\n']) {
    const w = await wizard(original);
    await w.click('Continue');
    w.filter.onChange('-:draft');
    await w.click('Continue');
    if (original !== null) w.approve();
    await w.click('Start sync');
    assert.equal(w.last('create').config.ignore_rules, '-:draft');
    assert.equal(w.last('create').expected_ignore_rules, original);
  }
});

test('failed reads stop setup and newly appeared rules cannot be overwritten', async () => {
  const failed = await wizard(new Error('read failed'));
  await failed.click('Continue');
  assert.ok(failed.button('Continue').disabled);
  const w = await wizard(null);
  await w.click('Continue');
  w.filter.onChange('-:draft');
  await w.click('Continue');
  assert.equal(w.last('preview').config.ignore_rules, '-:draft');
  w.original = '-:new';
  await w.click('Start sync');
  assert.equal(w.last('create'), undefined);
  await w.click('Back');
  assert.equal(w.filter.text, '-:new');
});

test('changing local root drops draft rules and hidden source strategy', async () => {
  const w = await wizard('-:a');
  await w.click('Continue');
  w.filter.onChange('-:draft');
  await w.click('Continue');
  await w.choose('remote_source');
  assert.equal(w.last('preview').initial, 'remote_source');
  await w.click('Back', 'Back');
  w.local = '/b';
  w.original = '-:b';
  w.files = 0;
  await w.click('Change…', 'Continue');
  assert.equal(w.filter.text, '-:b');
  await w.click('Continue', 'Start sync');
  assert.equal(w.last('preview').initial, 'merge');
  assert.equal(w.last('create').initial, 'merge');
  assert.ok(!('ignore_rules' in w.last('create').config));
});

test('switching to mirror drops a hidden source strategy', async () => {
  const w = await wizard(null);
  await w.click('Continue', 'Continue');
  await w.choose('local_source');
  await w.click('Back', 'Back', 'Back');
  w.changeType('Mirror a one.gy folder here');
  await w.click('Continue', 'Continue', 'Continue', 'Continue', 'Start sync');
  assert.equal(w.last('preview').config.type, 'mirror');
  assert.equal(w.last('preview').initial, 'merge');
  assert.equal(w.last('create').initial, 'merge');
});

test('remote navigation invalidates completed and in-flight wizard checks', async () => {
  const w = await wizard(null, 'two_way');
  await w.click('Continue');
  assert.equal(w.button('Continue').disabled, false);
  w.select(null);
  assert.equal(w.button('Continue').disabled, true);
  await w.button('Continue').onclick();
  assert.equal(w.filter, undefined);
  w.validating = () => w.select(null);
  w.select({ id: 2, path: '/next' });
  await w.flush();
  assert.equal(w.button('Continue').disabled, true);
  w.validating = null;
  w.select({ id: 3, path: '/chosen' });
  await w.flush();
  await w.click('Continue');
  assert.equal(w.filter.remoteFolderId, 3);
});

test('changing remote root resets strategy even if both sides still have files', async () => {
  const w = await wizard(null, 'two_way');
  await w.click('Continue', 'Continue', 'Continue');
  await w.choose('local_source');
  assert.equal(w.last('preview').initial, 'local_source');
  w.remote = 2;
  await w.click('Back', 'Back', 'Continue', 'Continue', 'Start sync');
  assert.equal(w.last('preview').config.remote_folder_id, 2);
  assert.equal(w.last('preview').initial, 'merge');
  assert.equal(w.last('create').initial, 'merge');
});
