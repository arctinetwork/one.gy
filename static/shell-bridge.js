// ─── ONE.GY player shell bridge (pages shown in the shell's iframe) ────
// Loaded first in <head> when the page is framed (player_framed,
// src/app/227_player_shell.py). Ties the page to the player shell in the top
// window (static/player-shell.js, docs/music-player-shell.md):
//   - a page of another user (or of nobody: signed out) leaves the shell;
//   - window.MusicPlayer forwards to the shell's player (data-player=1);
//   - URL and title changes show in the top window (unless data-mirror=0:
//     POST answers, download preparation);
//   - the clicks, keys and Space the player needs reach it.
// Only plain data crosses to the top window, never functions of this page.
// Inactive (does nothing) anywhere but directly in the shell's iframe.
;(function() {
  'use strict'

  var me = document.currentScript
  var T = null, shell = null
  try {
    if (window.name === 'onegy-shell' && window.parent === window.top && window.top !== window && window.top.OneGyShell) {
      T = window.top
      shell = T.OneGyShell
    }
  } catch (e) {}
  if (!shell) return

  function call(name) {
    var fn = shell[name]
    if (typeof fn !== 'function') return undefined
    try { return fn.apply(shell, [].slice.call(arguments, 1)) } catch (e) { return undefined }
  }

  // ─── Not this shell's user: load the page in the top window ─────
  // (signed out, session expired, another account signed in elsewhere). Once
  // per URL within a few seconds, so a mismatch can never loop.
  if ((me.getAttribute('data-uid') || '') !== shell.uid) {
    var KEY = 'onegy_shell_leave', last = null, now = Date.now()
    try { last = JSON.parse(sessionStorage.getItem(KEY)) } catch (e) {}
    if (!(last && last.href === location.href && now - last.t < 5000)) {
      try { sessionStorage.setItem(KEY, JSON.stringify({ href: location.href, t: now })) } catch (e) {}
      call('leave', location.href)
      return
    }
  }

  var mirror = me.getAttribute('data-mirror') === '1'

  // ─── window.MusicPlayer: the shell's player ─────────────────────
  // A method exists only while the shell's player has it (pages test for them).
  // Calls stay synchronous: a click's user activation must reach play() (iOS).
  // Arguments are copied into the top window: what this page made dies with it.
  function copy(v) {
    if (v === null || typeof v !== 'object') return v
    try { return T.structuredClone(v) } catch (e) {}
    try { return T.JSON.parse(JSON.stringify(v)) } catch (e) {}
    return v
  }
  if (me.getAttribute('data-player') === '1' && typeof Proxy === 'function') {
    window.MusicPlayer = new Proxy({}, {
      get: function(_, name) {
        var mp = T.MusicPlayer
        if (typeof name !== 'string' || !mp || typeof mp[name] !== 'function') return undefined
        return function() { return mp[name].apply(mp, [].map.call(arguments, copy)) }
      },
    })
  }

  // ─── The shell's player events, dispatched on this document ─────
  window.__onegyBridge = {
    mirror: mirror,
    dispatch: function(type, detail, rect) {
      var d = {}
      for (var k in detail) d[k] = detail[k]
      // The player's button lives in the top window: its position (same viewport origin)
      if (rect) d.button = { getBoundingClientRect: function() { return { left: rect.left, top: rect.top, right: rect.right, bottom: rect.bottom, width: rect.width, height: rect.height } } }
      document.dispatchEvent(new CustomEvent(type, { detail: d }))
    },
  }

  // ─── URL and title ──────────────────────────────────────────────
  function report(push) {
    call('url', { url: location.href, title: document.title, mirror: mirror, push: !!push })
  }
  // Wrapped before the page's scripts run: pushState/replaceState fire no event
  ;['pushState', 'replaceState'].forEach(function(m) {
    var orig = history[m]
    history[m] = function() {
      var r = orig.apply(this, arguments)
      report(m === 'pushState')
      return r
    }
  })
  // Back/forward through this page's entries, hash links, a restored page
  window.addEventListener('popstate', function() { report() })
  window.addEventListener('hashchange', function() { report() })
  window.addEventListener('pageshow', function(e) { if (e.persisted) report() })

  document.addEventListener('DOMContentLoaded', function() {
    // After the page's own DOMContentLoaded work
    setTimeout(function() {
      // autofocus is processed once per top-level document: later pages in the frame lose it
      var af = document.querySelector('[autofocus]')
      if (af && (!document.activeElement || document.activeElement === document.body)) {
        try { af.focus({ preventScroll: true }) } catch (e) {}
      }
      var build = document.querySelector('meta[name="onegy-build"]')
      var csrf = document.querySelector('meta[name="csrf-token"]')
      call('ready', {
        url: location.href,
        title: document.title,
        mirror: mirror,
        build: build ? build.content : '',
        breaking: build ? build.getAttribute('data-breaking') : '',
        csrf: csrf ? csrf.content : '',
        theme: document.documentElement.getAttribute('data-theme'),
      })
    }, 0)
  })

  // ─── Input the player needs ─────────────────────────────────────
  // Clicks close its panels and prime autoplay inside the gesture (synchronously);
  // keys count as activity for listening history
  document.addEventListener('click', function(e) {
    var t = e.target
    call('input', t && t.closest && t.closest('#muDevicesBtn') ? 'devices' : 'click')
  }, true)
  document.addEventListener('keydown', function() { call('input', 'key') }, true)

  // Space the page did not use toggles play, with the player's own rules
  // (music-player-playback.js _onGlobalKeydown). On window: after the page's
  // document handlers.
  window.addEventListener('keydown', function(e) {
    if (e.key !== ' ' || e.defaultPrevented || e.ctrlKey || e.metaKey || e.altKey) return
    var t = e.target
    if (!t || t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName)) return
    if (t.closest && t.closest('button, a[href], select, [role="button"], .preview-modal, .modal, .music-modal-overlay')) return
    if (call('space')) e.preventDefault()
  })

  // A link to another site opens in the top window: the shell may only frame this origin
  document.addEventListener('click', function(e) {
    if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return
    var a = e.target && e.target.closest && e.target.closest('a[href]')
    if (!a || a.hasAttribute('download') || (a.getAttribute('target') && a.getAttribute('target') !== '_self')) return
    if (!/^https?:$/.test(a.protocol) || a.origin === location.origin) return
    e.preventDefault()
    T.location.href = a.href
  })
})()
