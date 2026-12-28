"""Offline checks for the external monitor. Never read deployment settings."""
import io
import json
import os
import ssl
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import monitor_check as check


CLEAR = ('onegy_issues{severity="critical"} 0\n'
         'onegy_issues{severity="warning"} 0\n'
         'onegy_issues{severity="info"} 0\n')
WARNING = ('onegy_issue{code="missing_replicas",severity="warning",subject="a",summary="Missing"} 1\n'
           + CLEAR.replace('warning"} 0', 'warning"} 1'))


class WebhookTest(unittest.TestCase):
    def test_long_alerts_are_not_silently_truncated(self):
        message = 'multiple alerts\n' * 300 + 'last critical issue'
        with patch('urllib.request.urlopen', side_effect=lambda *a, **kw: io.BytesIO()) as send:
            check.post_webhook('https://example.invalid/alerts', message)
        payloads = [json.loads(call.args[0].data) for call in send.call_args_list]
        self.assertEqual(''.join(p['content'] for p in payloads), message)
        self.assertTrue(all(p['text'] == p['content'] and len(p['content']) <= 1900 for p in payloads))


class ExternalMonitorTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'state.json'
        self.notify = Mock()
        self.open = Mock()
        self.open.side_effect = lambda *a, **kw: io.BytesIO(self.body.encode())
        self.body = WARNING
        self.enterContext(patch.dict(os.environ, {'METRICS_TOKEN': 'fixture', 'MONITOR_WEBHOOK_URL': 'https://example.invalid'}, clear=True))
        self.enterContext(patch.multiple(check, _load_env=Mock(), STATE_PATH=str(self.path), post_webhook=self.notify))
        self.enterContext(patch('urllib.request.urlopen', self.open))
        self.enterContext(patch('urllib.request.build_opener', return_value=Mock(open=self.open)))
        self.enterContext(redirect_stdout(io.StringIO()))

    def test_bad_counters_never_pass_as_healthy(self):
        for body in (CLEAR.replace('critical"} 0', 'critical"} 1'), CLEAR.replace('warning"} 0', 'warning"} ?'),
                     WARNING + WARNING, WARNING.replace('} 1\n', '} 0\n', 1), 'proxy response'):
            self.body = body
            self.assertEqual(check.main(), 1, body)
        self.body = CLEAR
        self.assertEqual(check.main(), 0)

    def test_outage_does_not_resolve_known_issues(self):
        self.assertEqual(check.main(), 0)
        self.open.side_effect = TimeoutError()
        self.assertEqual(check.main(), 1)
        self.assertNotIn('RESOLVED: Missing', self.notify.call_args.args[1])
        self.assertIn('missing_replicas:a', json.loads(self.path.read_text())['issues'])
        self.open.side_effect = lambda *a, **kw: io.BytesIO(CLEAR.encode())
        self.assertEqual(check.main(), 0)
        self.assertIn('RESOLVED: Missing', self.notify.call_args.args[1])

    def test_severity_escalation_retries_failed_delivery(self):
        self.assertEqual(check.main(), 0)
        self.body = WARNING.replace('severity="warning",', 'severity="critical",').replace('warning"} 1', 'warning"} 0').replace('critical"} 0', 'critical"} 1')
        self.notify.side_effect = OSError('unavailable')
        self.assertEqual(check.main(), 3)
        self.notify.side_effect = None
        self.assertEqual(check.main(), 1)
        self.assertIn('CRITICAL: Missing', self.notify.call_args.args[1])
        self.assertEqual(check.main(), 1)
        self.assertEqual(self.notify.call_count, 3)

    def test_follows_no_redirects_and_skips_overlapping_checks(self):
        with open(str(self.path) + '.lock', 'a') as held:
            check.fcntl.flock(held, check.fcntl.LOCK_EX)
            self.assertEqual(check.main(), 2)
        self.open.assert_not_called()
        self.assertEqual(check.main(), 0)
        self.assertTrue(any(isinstance(handler, check._NoRedirect)
                            for handler in check.urllib.request.build_opener.call_args.args))

    def test_invalid_endpoint_is_not_contacted(self):
        for url in ('http://example.invalid/metrics', 'https://user@localhost/metrics', 'file:///invalid'):
            os.environ['MONITOR_METRICS_URL'] = url
            self.assertEqual(check.main(), 2)
        self.open.assert_not_called()

    def test_remote_names_always_verify_tls(self):
        real = ssl.create_default_context
        contexts = []
        def record():
            contexts.append(real())
            return contexts[-1]
        with patch.object(check.ssl, 'create_default_context', record):
            for host in ('localhost.example.invalid', '127.0.0.10.example.invalid', '127.0.0.1'):
                check.fetch_issues('https://' + host + '/metrics', 'fixture')
                self.assertEqual(contexts[-1].verify_mode, ssl.CERT_NONE if host == '127.0.0.1' else ssl.CERT_REQUIRED)

    def test_label_escape_round_trip(self):
        self.assertEqual(check._unescape(r'one\\new\nline\"'), 'one\\new\nline"')
