// Synthetic DOM, timer and fetch only. No browser storage or server needed.
const test = require('node:test')
const assert = require('node:assert/strict')
const vm = require('node:vm')
const fs = require('node:fs')
const core = fs.readFileSync(require.resolve('./static/core.js'), 'utf8')
const admin = fs.readFileSync(require.resolve('./static/admin.js'), 'utf8')
const flush = () => new Promise(resolve => setImmediate(resolve))
const ok = data => ({ ok: true, json: async () => data })

async function banners (items, replies = []) {
  const bars = [], calls = [], timers = new Map(), errors = []
  let now = 1000
  const host = {
    hasAttribute: () => false,
    appendChild (bar) { bars.push(bar); bar.parentNode = this },
    removeChild (bar) { bars.splice(bars.indexOf(bar), 1); bar.parentNode = null }
  }
  const storage = { getItem: () => '[1,2]' }
  const env = {
    localStorage: storage, sessionStorage: storage,
    window: { fetch: true, addEventListener () {}, showToast: m => errors.push(m) },
    document: {
      getElementById: () => host, querySelector: () => ({ getAttribute: () => 'synthetic' }),
      createElement () {
        const button = { addEventListener (k, cb) { this[k] = cb } }
        return { button, style: {}, querySelector: key => key === '.rd-notif-x' ? button : null }
      }
    },
    async fetch (url, opts) {
      if (url === '/api/notifications/active') return ok(items)
      calls.push([url, opts])
      const reply = replies.shift()
      if (reply instanceof Error) throw reply
      return reply
    },
    Date: class extends Date { static now () { return now } },
    setTimeout (fn, ms) { timers.set(fn, ms); return fn }, clearTimeout: fn => timers.delete(fn)
  }
  vm.runInNewContext(core.slice(core.indexOf('function initNotifs ('), core.indexOf('// ---- Reveal on scroll')) + '\ninitNotifs()', env)
  await flush()
  return { calls, bars, errors, timers, advance (ms) {
    now += ms
    for (const [fn, delay] of [...timers]) if (delay <= ms) { timers.delete(fn); fn() }
  } }
}

test('notification title and message are both rendered as text', async () => {
  const { bars } = await banners([{ id: 7, title: 'Maintenance <today>', message: 'Files & notes' }])
  assert.match(bars[0].innerHTML, /Maintenance &lt;today&gt;/)
  assert.match(bars[0].innerHTML, /Files &amp; notes/)
})

test('server list wins over previous browser dismissals; failure permits retry', async () => {
  const { bars, calls, errors } = await banners([
    { id: 1, display_trigger: 'always', message: 'News' },
    { id: 2, display_trigger: 'once_login', message: 'Welcome' }
  ], [{ ok: false }, ok({ success: false }), new Error('offline'), ok({ success: true })])
  assert.equal(bars.length, 2)
  const button = bars[0].button
  for (let i = 1; i <= 3; i++) {
    button.click(); button.click()
    await flush()
    assert.equal(calls.length, i)
    assert.equal(errors.length, i)
    assert.equal(bars.length, 2)
    assert.equal(button.disabled, false)
  }
  button.click()
  await flush()
  assert.equal(bars.length, 1)
  assert.equal(calls[3][0], '/api/notifications/1/dismiss')
  assert.equal(calls[3][1].headers['X-CSRFToken'], 'synthetic')
})

test('open pages respect expiry, including long delays, without recording a dismissal', async () => {
  const { bars, timers, advance, calls } = await banners([1000, 2000, 5000000000].map((ms, id) =>
    ({ id, message: 'News', expires_at: new Date(ms).toISOString() })))
  assert.equal(bars.length, 2)
  assert.ok([...timers.values()].every(ms => ms <= 2147483647))
  advance(1000)
  assert.equal(bars.length, 1)
  advance(2147483647)
  assert.equal(bars.length, 1)
  advance(5000000000)
  assert.equal(bars.length, 0)
  assert.equal(calls.length, 0)
})

test('auto-hide only closes this page and releases the expiry timer', async () => {
  const { bars, timers, advance, calls } = await banners([
    { id: 5, message: 'News', auto_dismiss: true, dismiss_seconds: 2, expires_at: new Date(5000).toISOString() }
  ])
  advance(2000)
  assert.equal(bars.length, 0)
  assert.equal(timers.size, 0)
  assert.equal(calls.length, 0)
})

test('admin rejects invalid and past expiry, and submits local input as UTC', () => {
  const calls = [], errors = []
  const expiry = { value: '', validity: { valid: false } }
  const env = {
    $: key => key === 'admNotifExpires' ? expiry : { value: 'Test' },
    jsend: async (method, url, body) => calls.push(body), toast: msg => errors.push(msg), refreshTab () {}
  }
  vm.runInNewContext(admin.slice(admin.indexOf('function createNotif ('), admin.indexOf('function saveSettings (')), env)
  env.createNotif()
  expiry.validity.valid = true
  expiry.value = '2000-01-01T00:00'
  env.createNotif()
  assert.equal(calls.length, 0)
  assert.equal(errors.length, 2)
  expiry.value = '2099-01-01T12:00'
  env.createNotif()
  assert.equal(calls[0].expires_at, new Date(expiry.value).toISOString())
})
