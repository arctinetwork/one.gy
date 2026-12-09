// ─── ONE.GY Music Player: catalog previews (music page; loaded on first use) ───
// A song the library does not hold yet (music-catalog.js) plays its 30 s
// preview on a side element of its own. The bar shows it with a label while
// the queue's track is paused and stays current: a preview never enters the
// queue, the listening history (music-player-listen.js), the cross-device
// sync or the Media Session. When the full song reaches the library it plays
// in the preview's place, from where the preview had got to, unless the user
// moved on. Anything that starts the queue's element ends the preview.
;(function(mp) {
  'use strict'

  const { audio } = mp

  var pv = null   // { id, el, label (the bar label it covers), ready: { track, offsetMs, ctx } }
  var PLAY = '<svg width="18" height="18" viewBox="0 0 24 24" fill="currentColor"><path d="M8 5v14l11-7z"/></svg>'
  var PAUSE = '<svg width="18" height="18" viewBox="0 0 24 24" fill="currentColor"><rect x="6" y="4" width="4" height="16" rx="1"/><rect x="14" y="4" width="4" height="16" rx="1"/></svg>'

  // The bar's play buttons follow the preview (not mp.isPlaying: the page's lists follow that)
  function _buttons(playing) {
    ;[mp.playBtn, mp.miniPlayBtn].forEach(function(b) {
      if (!b) return
      b.innerHTML = playing ? PAUSE : PLAY
      b.title = playing ? 'PAUSE' : 'PLAY'
    })
  }

  function _progress() {
    var el = pv && pv.el
    if (!el) return
    el.volume = mp._desiredVolume
    el.muted = audio.muted
    var d = el.duration
    if (mp.durationEl) mp.durationEl.textContent = mp._formatTime(d)
    if (mp.currentTimeEl) mp.currentTimeEl.textContent = mp._formatTime(el.currentTime)
    if (mp.progressEl && d > 0 && isFinite(d)) mp.progressEl.value = Math.round(el.currentTime / d * 1000)
    mp._updateProgressFill()
  }

  // t: { id: 'dz:N', dz_id, title, artists: [{id, name}], album_id, cover_url, label }
  function _paintBar(t) {
    var esc = mp._escMp
    if (mp.titleInner) mp.titleInner.textContent = t.title || ''
    if (mp.titleEl) {
      mp.titleEl.title = t.title || ''
      mp.titleEl.classList.toggle('mp-title-clickable', !!t.album_id)
      if (t.album_id) mp.titleEl.dataset.albumId = t.album_id; else delete mp.titleEl.dataset.albumId
    }
    if (mp.artistEl) {
      mp.artistEl.innerHTML = (t.artists || []).map(function(a) {
        return '<span class="mp-artist-link" data-artist-id="' + esc(a.id || '') + '">' + esc(a.name == null ? '' : a.name) + '</span>'
      }).join('<span class="mp-artist-sep">, </span>')
      mp.artistEl.style.display = ''
    }
    var art = mp.playerEl.querySelector('.music-player-art')
    // Catalog covers come through the same-origin proxy only
    if (art && /^\/music\/catalog\/cover\?/.test(t.cover_url || '')) {
      var img = document.createElement('img')
      img.src = t.cover_url
      img.alt = ''
      img.style.cssText = 'width:100%;height:100%;object-fit:cover;border-radius:8px'
      art.textContent = ''
      art.appendChild(img)
    } else mp._updatePlayerArt(null)
    if (mp.phantomLabel) mp.phantomLabel.textContent = t.label || 'Preview'
    if (mp.progressEl) mp.progressEl.value = 0
    if (mp.currentTimeEl) mp.currentTimeEl.textContent = '0:00'
    if (mp.durationEl) mp.durationEl.textContent = '0:30'
    mp._updateProgressFill()
  }

  function _playPreview(t) {
    if (pv && pv.id === t.id) { _toggle(); return }
    _stop(true)
    // The queue's track pauses (and stays current) as on a user pause
    if (!audio.paused) {
      mp._wasPlayingBeforeBackground = false
      mp._stopIOSBackgroundKeepalive()
      audio.pause()
    }
    var el = new Audio('/music/catalog/preview/' + encodeURIComponent(t.dz_id))
    var label = mp.phantomLabel ? mp.phantomLabel.textContent : ''
    pv = { id: t.id, el: el, label: label, ready: null }
    mp._showPlayer()
    mp.playerEl.classList.add('mp-previewing')
    _paintBar(t)
    el.addEventListener('timeupdate', _progress)
    el.addEventListener('loadedmetadata', _progress)
    el.addEventListener('play', function() { if (pv && pv.el === el) _buttons(true) })
    el.addEventListener('pause', function() { if (pv && pv.el === el) _buttons(false) })
    // Ended, it stays on the bar: a full song arriving now still plays
    el.addEventListener('ended', function() { if (pv && pv.el === el && pv.ready) _swap() })
    el.addEventListener('error', function() {
      if (!pv || pv.el !== el || !el.getAttribute('src')) return
      if (typeof showToast === 'function') showToast('Preview not available', 'error')
      _stop(false)
    })
    _progress()
    el.volume = mp._desiredVolume
    el.play().catch(function() { if (pv && pv.el === el) _buttons(false) })
  }

  function _toggle() {
    if (!pv) return
    if (pv.ready && pv.el.paused) { _swap(); return }
    if (pv.el.paused) pv.el.play().catch(function() {})
    else pv.el.pause()
  }

  // keepBar: something else paints the bar next (another preview, the full song, closing)
  function _stop(keepBar) {
    if (!pv) return
    var p = pv
    pv = null
    p.el.pause()
    p.el.removeAttribute('src')
    p.el.load()
    mp.playerEl.classList.remove('mp-previewing')
    if (mp.phantomLabel) mp.phantomLabel.textContent = p.label
    if (keepBar) return
    var track = mp.playlist[mp.currentIndex]
    if (!track) { mp.closePlayer(); return }
    mp._setTitle(track.name)
    mp._updatePlayerArt(track)
    mp._updatePlayButton()
    var d = audio.duration
    if (mp.durationEl) mp.durationEl.textContent = mp._formatTime(d)
    if (mp.currentTimeEl) mp.currentTimeEl.textContent = mp._formatTime(audio.currentTime)
    if (mp.progressEl) mp.progressEl.value = d > 0 && isFinite(d) ? Math.round(audio.currentTime / d * 1000) : 0
    mp._updateProgressFill()
  }

  // The full song: from the preview's place in it (offsetMs: where the
  // preview starts in the song, when known), else from the start
  function _swap() {
    var r = pv.ready, start = r.offsetMs != null && r.offsetMs >= 0 ? r.offsetMs / 1000 + pv.el.currentTime : 0
    _stop(true)
    window.MusicPlayer.playMusicLibrary([r.track], 0, { context: r.ctx })
    if (!(start > 0)) return
    var seq = mp._loadSeq
    audio.addEventListener('loadedmetadata', function() {
      if (seq !== mp._loadSeq || !(audio.duration > start + 1)) return
      mp._listenAdopt()   // a programmatic seek, not the user's
      audio.currentTime = start
    }, { once: true })
  }

  // id's full song is in the library (track: a playMusicLibrary track). Swaps
  // now while the preview plays or has ended; paused by the user, on resume.
  function _previewReady(id, track, offsetMs, ctx) {
    if (!pv || pv.id !== id) return false
    pv.ready = { track: track, offsetMs: offsetMs, ctx: ctx }
    if (!pv.el.paused || pv.el.ended) _swap()
    return true
  }

  function _previewLabel(id, text) {
    if (pv && pv.id === id && mp.phantomLabel) mp.phantomLabel.textContent = text
  }

  // The bar's controls act on the preview while it shows (capture phase, ahead
  // of their own handlers); Previous / Next start the queue, which ends it.
  mp.playerEl.addEventListener('click', function(e) {
    if (!pv) return
    if (e.target.closest('#mpPlay, #mpMiniPlay')) { e.stopPropagation(); _toggle(); return }
    if (e.target.closest('#mpClose, #mpMobileClose')) _stop(true)
  }, true)
  ;['input', 'change'].forEach(function(type) {
    mp.playerEl.addEventListener(type, function(e) {
      if (!pv || e.target !== mp.progressEl) return
      e.stopPropagation()
      var d = pv.el.duration
      if (d > 0 && isFinite(d)) pv.el.currentTime = mp.progressEl.value / 1000 * d
      _progress()
    }, true)
  })
  // Space with nothing focused (the player's own key handler would resume the queue)
  window.addEventListener('keydown', function(e) {
    if (!pv || e.key !== ' ' || (e.target !== document.body && e.target !== document.documentElement)) return
    e.preventDefault()
    e.stopPropagation()
    _toggle()
  }, true)
  // The queue's element starting (a pick, Next, a remote command, phantom mode) ends the preview
  audio.addEventListener('play', function() { if (pv) _stop(audio.loop) })

  Object.assign(mp, {
    _playPreview,
    _previewReady,
    _previewLabel,
    _previewId: function() { return pv ? pv.id : null },
  })
})(window._mpCore)
