'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('fs');
const path = require('path');

const ui = (f) => fs.readFileSync(path.join(__dirname, '../src/ui', f), 'utf8');
const asUrl = (code) => `data:text/javascript,${encodeURIComponent(code)}`;
const h = (tag, attrs, ...children) => ({ tag, attrs, children: children.flat() });
const walk = (node) => [node, ...(node?.children || []).flatMap(walk)];

// Mount the real screen with its formatters, recording dialogs and RPC calls.
async function setup(issues) {
  const root = h('main');
  const log = { calls: [], dialogs: [], errors: [], messages: [] };
  globalThis.ctx = {
    h, icon: () => null, pageHead: () => null,
    append: (el, ...children) => el.children.push(...children),
    clear: (el) => { el.children = []; },
    store: {
      issues: new Map(issues.map((i, id) => [id, { id, ...i }])),
      syncs: new Map(['a', 'b', 'c', ''].map((id) => [id, { issue_mode: 'smart' }]).concat([['d', { issue_mode: 'advanced' }]])),
    },
    loadIssues: async () => {}, on: () => () => {},
    confirmDialog: async (options) => { log.dialogs.push(options); return log.confirm; },
    toast: (msg) => log.messages.push(msg), toastError: (err) => log.errors.push(err.message),
    rpc: async (method, params) => {
      log.calls.push([method, params]);
      if (log.fail) throw new Error('offline');
      return { resolved: params.sync_id === 'a' ? 2 : 1 };
    },
  };
  const stub = asUrl(`export const { h, icon, append, clear, pageHead, store, loadIssues, on, confirmDialog, toast, toastError, rpc,
    bridge, navigate, loadSyncs, loadTransfers, promptDialog } = globalThis.ctx;\n// ${++setup.id}`);
  const code = ui('screens/issues.js').replace(/from '([^']+)'/g, (_, from) => `from ${JSON.stringify(from.endsWith('/format.js') ? asUrl(ui('components/format.js')) : stub)}`);
  const { mount } = await import(asUrl(code));
  mount(root);
  log.text = () => walk(root).filter((n) => typeof n === 'string').join(' ');
  log.button = (label) => walk(root).find((n) => n?.tag === 'button' && n.children.includes(label));
  log.click = (label) => {
    const button = log.button(label);
    const event = { currentTarget: button };
    const done = button.attrs.onclick(event);
    event.currentTarget = null;
    return done;
  };
  return log;
}
setup.id = 0;

test('mass deletion names the affected side, keeps the engine question and requires confirmation', async () => {
  for (const [side, label, keep, message] of [
    ['local', 'Move to one.gy trash', 'Keep items on one.gy', '60 items on one.gy are not on this computer. Move them to the one.gy trash?'],
    ['remote', 'Delete from this computer', 'Keep items on this computer', '60 items on this computer are not on one.gy. Delete them here?'],
  ]) {
    const issue = { sync_id: 'a', kind: 'mass_delete', detail: { side, count: 60 }, message, actions: ['keep_local', 'keep_remote', 'open'] };
    const log = await setup([issue]);
    assert.ok(log.text().includes(message));
    assert.doesNotMatch(log.text(), /were deleted|Resolve all/);
    assert.match(log.button(label).attrs.class, /rd-btn-danger/);
    assert.doesNotMatch(log.button(keep).attrs.class, /rd-btn-danger/);
    await log.click(label);
    assert.equal(log.dialogs[0].danger, true);
    assert.equal(log.dialogs[0].confirmLabel, label);
    assert.deepEqual(log.calls, []);
    log.confirm = true;
    await log.click(label);
    assert.deepEqual(log.calls, [['issues.resolve', { id: 0, action: `keep_${side}` }]]);
    const safe = await setup([issue]);
    await safe.click(keep);
    assert.deepEqual(safe.dialogs, []);
    assert.deepEqual(safe.calls, [['issues.resolve', { id: 0, action: side === 'local' ? 'keep_remote' : 'keep_local' }]]);
  }
});

test('Resolve all counts eligible issues, scopes each smart sync once and recovers from errors', async () => {
  const log = await setup([
    { sync_id: 'a', kind: 'conflict', actions: ['keep_both'] },
    ...['a', 'b', 'd', '', 'missing'].map((sync_id) => ({ sync_id, kind: 'locked', actions: ['retry'] })),
    { sync_id: 'c', kind: 'mass_delete', actions: ['retry'] },
    { sync_id: 'c', kind: 'invalid_name', actions: ['rename'] },
  ]);
  assert.match(log.text(), /3 issues in Smart mode/);
  log.fail = true;
  await log.click('Resolve all');
  assert.deepEqual(log.errors, ['offline']);
  assert.equal(log.button('Resolve all').attrs.disabled, false);
  log.fail = false;
  log.calls = [];
  await log.click('Resolve all');
  assert.deepEqual(log.calls, [['issues.resolveAll', { sync_id: 'a' }], ['issues.resolveAll', { sync_id: 'b' }]]);
  assert.deepEqual(log.messages, ['3 issues resolved']);
});
