// ─── ONE.GY player shell (top window, templates/shell.html) ────────────
// The top window of a signed-in app page owns the music player and shows the
// page in one same-origin iframe, so moving between pages never unloads the
// player (src/app/227_player_shell.py, docs/music-player-shell.md). The page
// side is static/shell-bridge.js. It hands this window plain data only, never
// its own functions: those stop working once the iframe navigates.
//
// window.OneGyShell, used by the bridge (every call there is guarded, so a
// page from a newer build still works in an older shell):
//   uid          the session user this shell plays for
//   page()       the page's window while its bridge is active, else null
//   ready(info)  a page finished loading: {url, title, mirror, build, breaking, csrf, theme}
//   url(info)    its URL changed (pushState, replaceState, popstate, hashchange, pageshow)
//   input(kind)  a click ('click', 'devices': on the page's Devices button) or a key ('key') in the page
//   space()      a Space the page left alone: play/pause; true if it was used
//   leave(href)  load href in the top window (the page is not this shell's user's)
//   busy()       playing, or decrypting: no update reload now
;(function() {
  'use strict'

  if (window.top !== window) return
  var script = document.currentScript
  var frame = document.getElementById('shellFrame')
  var buildMeta = document.querySelector('meta[name="onegy-build"]')
  var BUILD = buildMeta ? buildMeta.content : ''
  var BREAKING = buildMeta ? buildMeta.getAttribute('data-breaking') : ''
  var THEMES = ['frost', 'frost-dark']
  var IDLE_MS = 5 * 60 * 1000          // as core.js: no input this long is idle
  var STALE_CHECK_MS = 30 * 1000

  var pending = null      // the last ready() info, applied once the player scripts ran
  var stale = null        // {breaking}: the page is from a newer build than this shell
  var staleTimer = null
  var lastInput = Date.now()

  function page() {
    try {
      var w = frame.contentWindow
      return w && w.__onegyBridge ? w : null
    } catch (e) { return null }
  }

  function sameOrigin(href) {
    try { return new URL(href, location.href).origin === location.origin } catch (e) { return false }
  }

  // The top URL follows the page (reload and deep links land there again);
  // history.state stays (the fullscreen player's entry marker)
  function mirror(info) {
    if (!info) return
    if (info.mirror && typeof info.url === 'string' && sameOrigin(info.url)) {
      try { history.replaceState(history.state, '', info.url) } catch (e) {}
    }
    if (typeof info.title === 'string') {
      document.title = info.title || 'ONE.GY'
      frame.title = document.title
    }
    // Flask-WTF tokens expire: the player posts with the newest page's
    if (typeof info.csrf === 'string' && info.csrf) {
      var m = document.querySelector('meta[name="csrf-token"]')
      if (m) m.setAttribute('content', info.csrf)
    }
    if (THEMES.indexOf(info.theme) >= 0) document.documentElement.setAttribute('data-theme', info.theme)
  }

  function ready(info) {
    pending = info
    mirror(info)
    if (document.readyState !== 'loading') apply()
  }

  // After DOMContentLoaded the deferred player scripts have run
  document.addEventListener('DOMContentLoaded', function() { if (pending) apply() })

  function apply() {
    var w = page(), mp = window.MusicPlayer
    if (!w || !pending) return
    try { if (mp && mp.pageChanged) mp.pageChanged(w.document) } catch (e) {}
    announce()
    checkBuild(pending)
    try { w.focus() } catch (e) {}
  }

  // A page that loaded after the player's events missed them: tell it the current state
  function announce() {
    var mp = window.MusicPlayer
    if (!mp || !mp.isActive || !mp.isActive()) return
    var list = mp.getPlaylist(), track = list[mp.getCurrentIndex()]
    if (track) forward('musicplayer:trackchange', { id: track.id, name: track.name }, null)
    forward('musicplayer:playpause', { playing: mp.isPlaying() }, null)
  }

  function forward(type, detail, rect) {
    var w = page()
    if (!w) return
    try { w.__onegyBridge.dispatch(type, detail, rect) } catch (e) {}
  }

  // The player's events reach the page (music.js listens on its own document).
  // detail.button is an element here: the page gets its position instead.
  ;['musicplayer:trackchange', 'musicplayer:playpause', 'musicplayer:likechanged', 'musicplayer:fslike', 'musicplayer:fsadd'].forEach(function(type) {
    document.addEventListener(type, function(e) {
      var d = e.detail || {}, plain = {}, rect = null
      Object.keys(d).forEach(function(k) { if (k !== 'button') plain[k] = d[k] })
      if (d.button && d.button.getBoundingClientRect) {
        var r = d.button.getBoundingClientRect()
        rect = { left: r.left, top: r.top, right: r.right, bottom: r.bottom, width: r.width, height: r.height }
      }
      // The add-to-playlist menu opens in the page, which the fullscreen player covers
      var core = window._mpCore
      if (type === 'musicplayer:fsadd' && core && core._isFullscreen) core._collapseFullscreen()
      forward(type, plain, rect)
    })
  })

  function url(info) {
    mirror(info)
    // A page entry pushed above the fullscreen player's: collapsing must not pop it
    var core = window._mpCore
    if (info && info.push && core && core._isFullscreen) core._fsHistoryStale = true
  }

  // Back from the fullscreen player's entry restores the URL it was pushed with
  window.addEventListener('popstate', function() {
    var w = page()
    if (w && w.__onegyBridge.mirror) mirror({ mirror: true, url: w.location.href })
  })

  function input(kind) {
    lastInput = Date.now()
    var mp = window.MusicPlayer
    if (mp && mp.frameInput) mp.frameInput(kind)
  }

  // The same keydown the player and the catalog preview handle on this document
  function space() {
    var ev = new KeyboardEvent('keydown', { key: ' ', code: 'Space', bubbles: true, cancelable: true })
    document.body.dispatchEvent(ev)
    return ev.defaultPrevented
  }

  function leave(href) {
    if (sameOrigin(href)) location.replace(href)
  }

  function busy() {
    if ([].some.call(document.querySelectorAll('audio, video'), function(m) { return !m.paused })) return true
    return !!(window.OneGyCrypto && OneGyCrypto.busy && OneGyCrypto.busy())
  }

  // ─── Update reloads ────────────────────────────────────────────
  // The page polls /api/build and reloads this window when it sees a new build
  // (core.js). A page loaded after a promote already is the new build: this
  // shell is then the stale one. Reload when nothing plays and the page is not
  // busy, and someone is away (hidden or idle) unless the build is breaking.
  function checkBuild(info) {
    if (!info.build || !BUILD || info.build === BUILD) return
    stale = { breaking: info.breaking !== BREAKING }
    if (!staleTimer) staleTimer = setInterval(reloadIfSafe, STALE_CHECK_MS)
    reloadIfSafe()
  }

  function reloadIfSafe() {
    if (!stale || busy()) return
    var core = window._mpCore
    if (core && core._isFullscreen) return
    var w = page(), u = w && w.OneGyUpdate
    try { if (u && u.busy && u.busy()) return } catch (e) { return }
    if (!stale.breaking && !document.hidden && Date.now() - lastInput < IDLE_MS) return
    try { if (u && u.keepPlace) u.keepPlace() } catch (e) {}
    location.reload()
  }
  document.addEventListener('visibilitychange', reloadIfSafe)
  document.addEventListener('musicplayer:playpause', function(e) { if (stale && e.detail && !e.detail.playing) reloadIfSafe() })

  // ─── This document ─────────────────────────────────────────────
  ;['pointerdown', 'keydown'].forEach(function(t) {
    document.addEventListener(t, function() { lastInput = Date.now() }, { capture: true, passive: true })
  })
  window.addEventListener('storage', function(e) {
    if (e.key === 'onegy_theme' && THEMES.indexOf(e.newValue) >= 0) document.documentElement.setAttribute('data-theme', e.newValue)
  })
  // A pointer click on the player hands the keyboard back to the page (its shortcuts)
  document.addEventListener('click', function(e) {
    if (e.detail > 0 && !(e.target.closest && e.target.closest('input, select, textarea'))) {
      var w = page()
      if (w) try { w.focus() } catch (err) {}
    }
  })
  // A file dropped on the player must not open in the top window (that leaves the app)
  ;['dragover', 'drop'].forEach(function(t) {
    document.addEventListener(t, function(e) { e.preventDefault() })
  })

  window.OneGyShell = {
    uid: script ? script.getAttribute('data-uid') || '' : '',
    page: page,
    ready: ready,
    url: url,
    input: input,
    space: space,
    leave: leave,
    busy: busy,
  }

  // Path, query and hash (E2E share keys, music deep links). Set once: the
  // page navigates itself from here on.
  frame.src = location.pathname + location.search + location.hash
})()
