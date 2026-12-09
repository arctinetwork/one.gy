# ── Persistent player shell ───────────────────────────────────────────────
# A top-level load of a signed-in app page gets templates/shell.html instead
# of the page: the music player plus one same-origin iframe that shows the
# page (static/player-shell.js in the top window, static/shell-bridge.js in
# the page; docs/music-player-shell.md). Navigation stays inside the iframe,
# so the player and its <audio> never unload and music plays on across pages
# (iOS cannot start audio on a newly loaded page without a tap).

_SHELL_ENDPOINTS = frozenset({
    'files', 'trash', 'notes_page', 'music_page', 'account', 'account_devices', 'admin', 'prompts_page',
})
SHELL_OPT_OUT_COOKIE = 'onegy_shell'  # 'off': always the plain page (testsv2, devtools/shoot.py)


def _player_shell_user():
    """The user a request gets the shell for, else None (the view runs as before)."""
    if request.method != 'GET' or request.endpoint not in _SHELL_ENDPOINTS:
        return None
    # Exactly 'document': a browser without fetch metadata (Safari < 16.4),
    # curl and the test client keep getting the page itself.
    if request.headers.get('Sec-Fetch-Dest') != 'document':
        return None
    if request.cookies.get(SHELL_OPT_OUT_COOKIE) == 'off' or _is_desktop_app_request():
        return None
    if not get_setting('music_player_shell') or not get_setting('allow_music'):
        return None
    user = _current_session_user()
    if not user or (request.endpoint == 'admin' and not user.is_admin):
        return None
    return user


@app.before_request
def _serve_player_shell():
    # Runs after the session, CSRF, rate-limit and nonce hooks (earlier parts).
    # The view does not run for the shell: it runs once, for the iframe.
    if _player_shell_user():
        return render_template('shell.html')
    return None


@app.after_request
def _vary_player_shell(response):
    # Shell and page share the URL (both no-store HTML)
    if request.endpoint in _SHELL_ENDPOINTS:
        response.vary.add('Sec-Fetch-Dest')
    return response


@app.context_processor
def _inject_player_shell():
    """player_framed: the page is shown in a frame (the shell's) and carries the
    bridge instead of a player of its own, whatever the kill switch says now, so
    a shell opened before it was turned off never gets a second player.
    shell_uid: the validated session user, '' when signed out; the bridge
    leaves the shell when the page's user is not the shell's."""
    from flask import has_request_context
    if not has_request_context():
        return {'player_framed': False, 'shell_uid': ''}
    user = _current_session_user() if session.get('logged_in_user_id') is not None else None
    return {
        'player_framed': request.headers.get('Sec-Fetch-Dest') == 'iframe',
        'shell_uid': str(user.id) if user else '',
    }
