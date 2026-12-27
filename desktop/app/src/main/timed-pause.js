// The engine atomically marks the rows this timer paused. Reconnects,
// expiry and tray actions share a queue so an old retry cannot end a new pause.
'use strict';

const RETRY_MIN_MS = 5 * 1000;
const RETRY_MAX_MS = 5 * 60 * 1000;
const MAX_PAUSE_MS = 24 * 60 * 60 * 1000;

function createPauseController({ settings, engine, account, changed, failed }) {
  let timer;
  let owner = null;
  let until = null;
  let pending = Promise.resolve();
  const enqueue = (fn) => {
    pending = pending.then(fn);
    return pending;
  };
  const schedule = (delay = Math.min(MAX_PAUSE_MS, until - Date.now()), retry = RETRY_MIN_MS) => {
    clearTimeout(timer);
    if (until) timer = setTimeout(() => resume(true, retry), Math.max(0, delay));
  };
  const set = (deadline, device) => {
    until = deadline;
    owner = device;
    schedule();
    try { settings.set({ paused_until: until, paused_device: owner }); } catch (err) {
      console.error(`[APP] saving the pause failed: ${err.message}`);
    }
    changed(until);
  };
  const pause = (ms) => enqueue(async () => {
    try {
      if (!ms) {
        await engine.call('syncs.pause', {});
        set(null, null);
        return;
      }
      const a = account();
      if (!a?.signed_in || !a.server || !a.device_id) throw new Error('Sign in to pause syncing.');
      const device = { server: a.server, device_id: a.device_id };
      const previous = owner?.server === a.server && owner.device_id === a.device_id ? until : 0;
      const deadline = Date.now() + ms;
      const result = await engine.call('syncs.timedPause', { ...device, previous, until: deadline });
      if (result.changed) set(deadline, device);
      else set(null, null);
    } catch (err) {
      failed('pause', err);
    }
  });
  const resume = (timed = false, retry = RETRY_MIN_MS, target = until) => enqueue(async () => {
    // A second click queued behind expiry must never turn into Resume all.
    if (target !== until || (timed && !until)) return;
    if (timed && until > Date.now()) return schedule();
    try {
      // The tray's early Resume also releases just this timer's rows.
      if (owner) {
        const a = account();
        if (!a || (a.signed_in && owner.server === a.server && owner.device_id === a.device_id)) {
          await engine.call('syncs.timedPause', { ...owner, previous: until, until: 0 });
        }
      } else {
        await engine.call('syncs.resume', {});
      }
      set(null, null);
    } catch (err) {
      if (!timed) failed('resume', err);
      else schedule(retry, Math.min(retry * 2, RETRY_MAX_MS));
    }
  });
  const restore = () => {
    const saved = settings.get();
    // Old settings only held a deadline. They prove no ownership.
    if (saved.paused_until && saved.paused_device) {
      until = saved.paused_until;
      owner = saved.paused_device;
      schedule();
      changed(until);
    } else if (saved.paused_until || saved.paused_device) set(null, null);
  };
  return { restore, pause, resume, get until() { return until; } };
}

module.exports = { createPauseController, MAX_PAUSE_MS };
