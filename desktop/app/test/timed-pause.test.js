'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { SettingsStore } = require('../src/main/settings-store');
const { createPauseController } = require('../src/main/timed-pause');

const device = { server: 'https://sync.example.org', device_id: 'device1' };

function fixture(t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'onegy-pause-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const settings = new SettingsStore(dir);
  const calls = [];
  const engine = { call: async (method, params) => {
    calls.push([method, params]);
    return { changed: 1 };
  } };
  const opts = { engine, settings, account: () => ({ ...device, signed_in: true }), changed() {}, failed: assert.fail };
  return { dir, engine, calls, settings, pauses: createPauseController(opts), opts };
}

test('tray timed pause, extension and early resume share ownership, never resume all', async (t) => {
  const { settings, calls, pauses } = fixture(t);
  await pauses.pause(30000);
  const first = pauses.until;
  assert.ok(first > Date.now());
  assert.deepEqual(settings.get().paused_device, device);
  await pauses.pause(60000);
  const second = pauses.until;
  await pauses.resume(true); // stale expiry during a later pause
  assert.equal(calls.length, 2);
  await Promise.all([pauses.resume(), pauses.resume()]);
  assert.deepEqual(calls, [
    ['syncs.timedPause', { ...device, previous: 0, until: first }],
    ['syncs.timedPause', { ...device, previous: first, until: second }],
    ['syncs.timedPause', { ...device, previous: second, until: 0 }],
  ]);
  assert.equal(settings.get().paused_until, null);
  assert.equal(settings.get().paused_device, null);
});

test('restored expiry retries only the recorded device, including duplicate reconnects', async (t) => {
  const { dir, settings, engine, calls, opts } = fixture(t);
  const previous = Date.now() - 1;
  settings.set({ paused_device: device, paused_until: previous });
  const pauses = createPauseController({ ...opts, settings: new SettingsStore(dir) });
  const call = engine.call;
  engine.call = async () => { throw new Error('engine unavailable'); };
  pauses.restore();
  await pauses.resume(true);
  assert.equal(pauses.until, previous);
  engine.call = call;
  await Promise.all([pauses.resume(true), pauses.resume(true)]);
  assert.deepEqual(calls, [['syncs.timedPause', { ...device, previous, until: 0 }]]);
  assert.equal(new SettingsStore(dir).get().paused_until, null);
});

test('signing out or switching devices cancels automatic resume', async (t) => {
  const { settings, calls, opts } = fixture(t);
  for (const a of [{ signed_in: false }, { ...device, signed_in: true, device_id: 'different' }]) {
    settings.set({ paused_device: device, paused_until: Date.now() - 1 });
    const pauses = createPauseController({ ...opts, account: () => a });
    pauses.restore();
    await pauses.resume(true);
    assert.equal(pauses.until, null);
    assert.equal(calls.length, 0);
  }
});

test('unowned legacy deadlines cannot resume syncs; explicit indefinite actions still work', async (t) => {
  const { settings, calls, pauses } = fixture(t);
  settings.set({ paused_until: Date.now() - 1 });
  assert.deepEqual(settings.set({ paused_device: { server: 'invalid', device_id: '' } }).errors, ['invalid paused_device']);
  pauses.restore();
  await pauses.resume(true);
  assert.equal(calls.length, 0);
  await pauses.pause(null);
  await pauses.resume();
  assert.deepEqual(calls, [['syncs.pause', {}], ['syncs.resume', {}]]);
});
