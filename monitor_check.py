#!/usr/bin/env python3
"""
monitor_check.py - ONE.GY external alert check
===============================================

Reads the app's /metrics page and posts to a chat webhook when the set of open
critical/warning issues changes (new or resolved), plus a daily reminder while
anything stays open. The issue rules live in the app (src/app/355_monitoring.py,
exported as `onegy_issue` lines); this script only adds the one thing the app
cannot report about itself: that its metrics cannot be read (unreachable,
timeout, TLS failure, rejected token, an HTTP error or a response without the
onegy_issues counters, each reported as such).

Run it from cron OUTSIDE the app's service (so it still fires when the app is
down), every 5 minutes:

    */5 * * * * cd /path/to/app && venv/bin/python monitor_check.py

Configuration (read from .env next to this file, then the environment):
    METRICS_TOKEN          required; the same token the app serves /metrics with
    MONITOR_WEBHOOK_URL    Discord/Slack-compatible webhook; empty = print only
    MONITOR_METRICS_URL    default https://127.0.0.1:<WEB_PORT>/metrics

Exit status: 0 nothing critical open, 1 a critical issue is open, 2 misconfigured,
3 an alert was due but the webhook post failed.
State is kept in instance/monitor_check_state.json.
"""
import fcntl
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

APP_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.path.join(APP_DIR, 'instance', 'monitor_check_state.json')
REMIND_AFTER_SECONDS = 24 * 3600
FETCH_TIMEOUT_SECONDS = 30
_ISSUE_RE = re.compile(r'^onegy_issue\{(.*)\}\s+1\s*$')
_LABEL_RE = re.compile(r'(\w+)="((?:[^"\\]|\\.)*)"')
_ISSUES_COUNT_RE = re.compile(r'onegy_issues\{severity="(critical|warning|info)"\}[ \t]+([0-9]+)[ \t]*')
MAX_METRICS_BYTES = 8 * 1024 * 1024


def _load_env():
    try:
        from dotenv import load_dotenv
        load_dotenv(os.path.join(APP_DIR, '.env'))
    except ImportError:
        pass


def _unescape(value):
    return re.sub(r'\\([n"\\])', lambda m: '\n' if m[1] == 'n' else m[1], value)


def parse_issues(text):
    """Map 'code:subject' -> issue dict for every critical/warning onegy_issue line."""
    issues, counters = {}, {}
    counts = {'critical': 0, 'warning': 0, 'info': 0}
    for line in text.split('\n'):
        if line.startswith('onegy_issues{'):
            counter = _ISSUES_COUNT_RE.fullmatch(line)
            if not counter or counter[1] in counters:
                raise ValueError('invalid issue counter')
            counters[counter[1]] = int(counter[2])
        if not line.startswith('onegy_issue{'):
            continue
        m = _ISSUE_RE.fullmatch(line)
        labels = {k: _unescape(v) for k, v in _LABEL_RE.findall(m[1])} if m else {}
        severity = labels.get('severity')
        if severity not in counts or not labels.get('code') or 'subject' not in labels or not labels.get('summary'):
            raise ValueError('invalid issue sample')
        counts[severity] += 1
        if severity == 'info':
            continue
        key = f"{labels['code']}:{labels['subject']}"
        if key in issues:
            raise ValueError('duplicate issue')
        issues[key] = {'severity': severity, 'summary': labels['summary']}
    if not {'critical', 'warning'} <= counters.keys() or any(counts[k] != v for k, v in counters.items()):
        raise ValueError('missing or inconsistent issue counters')
    return issues


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def fetch_issues(url, token):
    parts = urlsplit(url)
    local = parts.hostname in ('127.0.0.1', 'localhost', '::1')
    if (not parts.hostname or parts.username is not None or parts.port == 0 or
            not (parts.scheme == 'https' or (local and parts.scheme == 'http'))):
        raise ValueError('invalid metrics endpoint')
    req = urllib.request.Request(url, headers={'Authorization': f'Bearer {token}'})
    ctx = ssl.create_default_context()
    handlers = [_NoRedirect()]
    if local:
        # Only the exact local listener may use a self-signed certificate.
        handlers.append(urllib.request.ProxyHandler({}))
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    opener = urllib.request.build_opener(*handlers, urllib.request.HTTPSHandler(context=ctx))
    try:
        with opener.open(req, timeout=FETCH_TIMEOUT_SECONDS) as resp:
            body = resp.read(MAX_METRICS_BYTES + 1)
    except Exception as e:
        code, summary = fetch_failure(e)
    else:
        try:
            if len(body) > MAX_METRICS_BYTES:
                raise ValueError('metrics response too large')
            return parse_issues(body.decode('utf-8'))
        except ValueError:
            code, summary = 'metrics_malformed', 'App /metrics response is malformed, truncated or too large'
    return {f'{code}:': {'severity': 'critical', 'summary': summary, 'check_failed': True}}


def fetch_failure(e):
    """(issue code, summary) for a failed /metrics fetch, by cause."""
    if isinstance(e, urllib.error.HTTPError):
        if e.code in (401, 403):
            return 'metrics_auth_failed', f'App rejected METRICS_TOKEN (HTTP {e.code})'
        if e.code == 404:
            return 'metrics_disabled', 'App /metrics returned 404 (METRICS_TOKEN not set in the app?)'
        return 'metrics_http_error', f'App /metrics returned HTTP {e.code}'
    reason = getattr(e, 'reason', e)
    if isinstance(reason, ssl.SSLError):
        return 'metrics_tls_error', f'TLS error reaching app metrics: {reason}'
    if isinstance(reason, TimeoutError):
        return 'app_timeout', f'App metrics timed out after {FETCH_TIMEOUT_SECONDS}s'
    return 'app_unreachable', f'App metrics unreachable: {e}'


def build_message(current, previous, domain):
    new = [k for k in current if k not in previous or current[k]['severity'] != previous[k]['severity']]
    resolved = [k for k in previous if k not in current]
    lines = [f'ONE.GY monitoring ({domain})' if domain else 'ONE.GY monitoring']
    for k in new:
        lines.append(f'NEW {current[k]["severity"].upper()}: {current[k]["summary"]}')
    for k in resolved:
        lines.append(f'RESOLVED: {previous[k]["summary"]}')
    still = [k for k in current if k not in new]
    for k in still:
        lines.append(f'Still open ({current[k]["severity"]}): {current[k]["summary"]}')
    if not current:
        lines.append('All clear.')
    return '\n'.join(lines)


def post_webhook(url, message):
    # Keep each delivery below the chat limit. If any part fails the caller
    # retains the old issue set and retries the alert on the next tick.
    for start in range(0, len(message), 1900):
        part = message[start:start + 1900]
        body = json.dumps({'content': part, 'text': part}).encode()
        req = urllib.request.Request(url, data=body, headers={'Content-Type': 'application/json',
                                                              'User-Agent': 'onegy-monitor-check'})
        with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT_SECONDS):
            pass


def main():
    _load_env()
    token = (os.environ.get('METRICS_TOKEN') or '').strip()
    if not token:
        print('[MONITOR] ERROR: METRICS_TOKEN is not set')
        return 2
    url = (os.environ.get('MONITOR_METRICS_URL') or '').strip() or \
        f"https://127.0.0.1:{os.environ.get('WEB_PORT', '5000')}/metrics"
    webhook = (os.environ.get('MONITOR_WEBHOOK_URL') or '').strip()

    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    with open(STATE_PATH + '.lock', 'a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print('[MONITOR] Previous check still running')
            return 2
        return _check(url, token, webhook)


def _check(url, token, webhook):
    try:
        with open(STATE_PATH) as fh:
            state = json.load(fh)
    except (OSError, ValueError):
        state = {}
    previous = state.get('issues', {})
    try:
        current = fetch_issues(url, token)
    except ValueError:
        print('[MONITOR] ERROR: invalid MONITOR_METRICS_URL; use HTTPS or a loopback listener')
        return 2
    if any(issue.get('check_failed') for issue in current.values()):
        # An outage says nothing about recovery of the issues behind it.
        current.update({k: v for k, v in previous.items() if not v.get('check_failed')})
    now = time.time()

    changed = current.keys() != previous.keys() or any(current[k]['severity'] != previous[k]['severity'] for k in current)
    remind = bool(current) and now - state.get('notified_at', 0) >= REMIND_AFTER_SECONDS
    delivered = True
    if changed or remind:
        message = build_message(current, previous, os.environ.get('DOMAIN', ''))
        print('[MONITOR] ' + message.replace('\n', '\n[MONITOR] '))
        if webhook:
            try:
                post_webhook(webhook, message)
                state['notified_at'] = now
            except Exception as e:
                print(f'[MONITOR] ERROR: webhook post failed: {type(e).__name__}')
                delivered = False
        else:
            state['notified_at'] = now
    # Keep the old issue set after a failed post so the change is announced again next run.
    state['issues'] = current if delivered else previous
    state['checked_at'] = now
    tmp = STATE_PATH + '.tmp'
    with open(tmp, 'w') as fh:
        json.dump(state, fh)
    os.replace(tmp, STATE_PATH)
    if not delivered:
        return 3
    return 1 if any(i['severity'] == 'critical' for i in current.values()) else 0


if __name__ == '__main__':
    sys.exit(main())
