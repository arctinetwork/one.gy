'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { safeToRestart } = require('../src/main/updater');
const { MainWindow } = require('../src/main/window');
const { siteModeFor } = require('../src/main/site-mode');

const origin = 'https://one.gy';

test('cold start selects the configured website without device sign-in for another origin', () => {
  const account = { signed_in: true, server: `${origin}/`, app_locked: false };
  assert.equal(siteModeFor({ account }, origin), 'device');
  assert.equal(siteModeFor({ account }, `${origin}:9443`), 'other');
  assert.equal(siteModeFor({ account }, 'https://example.org'), 'other');
  assert.equal(siteModeFor({ account: { ...account, server: null } }, origin), 'other');
  assert.equal(siteModeFor({ account: { ...account, lock_enabled: true, app_locked: true } }, 'https://example.org'), 'locked');
  assert.equal(siteModeFor({ account: { signed_in: false } }, origin), 'plain');
  assert.equal(siteModeFor({ account: null }, origin), null);
});

test('a mismatched ticket fails before navigation, leaving the fallback path intact', () => {
  const w = new MainWindow({ serverOrigin: () => origin });
  w.resumePath = '/music';
  const loads = [];
  w.site = { webContents: { once() {}, loadURL: (...args) => loads.push(args) } };
  assert.throws(() => w.unlockSite({ url: 'https://example.org/desktop/session', ticket: 'sample' }), /origin/);
  assert.equal(loads.length, 0);
  assert.equal(w.resumePath, '/music');
  w.unlockSite({ url: `${origin}/desktop/session`, ticket: 'sample' });
  assert.equal(loads[0][0], `${origin}/desktop/session?next=%2Fmusic`);
  assert.equal(loads[0][1].extraHeaders, 'X-Onegy-Desktop-Ticket: sample\n');
});

test('a fresh status prevents restarts behind issues, paused or offline, and fails closed', async () => {
  for (const state of ['issues', 'paused', 'offline']) {
    let active = false;
    const engine = { call: async (method) => {
      assert.equal(method, 'engine.status');
      return { state, active_work: active };
    } };
    const opts = { engine, eligible: () => true, siteBusy: async () => false };
    assert.equal(await safeToRestart(opts), true);
    opts.siteBusy = async () => { active = true; return false; };
    assert.equal(await safeToRestart(opts), false);
  }
  const opts = { eligible: () => true, siteBusy: async () => false };
  for (const call of [async () => ({}), async () => { throw new Error('disconnected'); }]) {
    assert.equal(await safeToRestart({ ...opts, engine: { call } }), false);
  }
});

test('a busy site or activity during the shutdown check defers restart', async () => {
  let idle = true;
  const opts = {
    engine: { call: async () => { idle = false; return { active_work: false, state: 'paused' }; } },
    eligible: () => idle, siteBusy: async () => true,
  };
  assert.equal(await safeToRestart(opts), false);
  assert.equal(idle, true);
  assert.equal(await safeToRestart({ ...opts, siteBusy: async () => false }), false);
  assert.equal(idle, false);
});
