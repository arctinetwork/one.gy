"""Exercise service startup with fake commands and temporary state only."""
import fcntl
import ipaddress
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.test import EnvironBuilder

from src.service_tls import ensure_tls_pair
from test_migration_safety import isolated_app


class ServiceStartTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.cert, self.key = self.root / 'cert.pem', self.root / 'key.pem'

    def test_existing_or_dangling_pair_is_never_overwritten(self):
        with patch('src.service_tls.subprocess.run') as run:
            self.cert.write_text('operator')
            with self.assertRaises(RuntimeError):
                ensure_tls_pair(self.cert, self.key)
            self.key.symlink_to(self.root / 'missing')
            with self.assertRaises(RuntimeError):
                ensure_tls_pair(self.cert, self.key)
            self.assertEqual(self.cert.read_text(), 'operator')
            self.key.unlink()
            self.key.write_text('fixture')
            ensure_tls_pair(self.cert, self.key)
            run.assert_not_called()

    def test_no_partial_tls_on_failure_or_concurrent_install(self):
        def generate(args, **kwargs):
            Path(args[args.index('-keyout') + 1]).write_text('fixture')
            Path(args[args.index('-out') + 1]).write_text('generated')
        def fail(*args, **kwargs):
            generate(*args, **kwargs)
            raise subprocess.TimeoutExpired('fixture', 120)
        def race(*args, **kwargs):
            generate(*args, **kwargs)
            self.key.write_text('operator')
        with patch('src.service_tls.subprocess.run', fail), self.assertRaises(subprocess.TimeoutExpired):
            ensure_tls_pair(self.cert, self.key)
        self.assertFalse(self.key.exists() or self.cert.exists())
        with patch('src.service_tls.subprocess.run', race), self.assertRaises(FileExistsError):
            ensure_tls_pair(self.cert, self.key)
        self.assertFalse(self.cert.exists())
        self.assertEqual(self.key.read_text(), 'operator')
        self.key.unlink()
        with patch('src.service_tls.subprocess.run', generate):
            ensure_tls_pair(self.cert, self.key)
        self.assertEqual(self.key.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.cert.read_text(), 'generated')

    def test_second_start_stops_before_any_flask_call(self):
        script = self.root / 'start.sh'
        script.write_bytes(Path(__file__).with_name('start.sh').read_bytes())
        bin_dir = self.root / 'venv/bin'
        bin_dir.mkdir(parents=True)
        (bin_dir / 'activate').write_text('true\n')
        for name in ('flask', 'gunicorn'):
            exe = bin_dir / name
            exe.write_text('#!/bin/bash\necho "$*" >> calls\n')
            exe.chmod(0o755)
        def start():
            return subprocess.run(['bash', str(script)], cwd=self.root, capture_output=True, timeout=5)
        fd = os.open(self.root, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            self.assertNotEqual(start().returncode, 0)
            self.assertFalse((self.root / 'calls').exists())
        finally:
            os.close(fd)
        self.assertEqual(start().returncode, 0)
        self.assertEqual((self.root / 'calls').read_text().splitlines()[:2],
                         ['--app app db-upgrade', '--app app startup-maintenance'])

    def test_upgrade_refuses_live_lock_and_recent_lease(self):
        app, db, ns = isolated_app()
        upgrade = Mock(side_effect=db.create_all)
        lock = self.root / 'scheduler.lock'
        ns.update(fcntl=fcntl, time=time, _SCHEDULER_LOCK_PATH=lock, _SCHEDULER_LEASE_KEY='lease',
                  SCHEDULER_LEASE_TIMEOUT=60, _run_schema_upgrades=upgrade, _run_post_schema_data_migrations=Mock())
        runner = app.test_cli_runner()
        with lock.open('a') as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.assertNotEqual(runner.invoke(args=['db-upgrade']).exit_code, 0)
            upgrade.assert_not_called()
        result = runner.invoke(args=['db-upgrade'])
        self.assertEqual(result.exit_code, 0, result.exception)
        with app.app_context():
            db.session.add(ns['AppSetting'](key='lease', value=f'worker:{time.time()}'))
            db.session.commit()
        self.assertNotEqual(runner.invoke(args=['db-upgrade']).exit_code, 0)
        upgrade.assert_called_once()

    def test_forwarded_headers_require_a_configured_peer(self):
        path = Path(__file__).parent / 'src/app/010_imports_config.py'
        source = path.read_text().split('# Trust reverse proxy headers', 1)[1].split('\n', 1)[1].split('# Force HTTPS:', 1)[0]
        for networks, expected in [('', '192.0.2.1'), ('0.0.0.0/0', '192.0.2.1'), ('192.0.2.2', '192.0.2.1'),
                                   ('192.0.2.1', '198.51.100.1')]:
            app = SimpleNamespace(wsgi_app=lambda env, respond: env['REMOTE_ADDR'])
            settings = {'TRUSTED_PROXY_HOPS': '1', 'TRUSTED_PROXY_IPS': networks}
            with patch.dict(os.environ, settings, clear=True):
                exec(compile(source, str(path), 'exec'), dict(globals(), app=app))
            env = EnvironBuilder(headers={'X-Forwarded-For': '198.51.100.1'}).get_environ()
            env['REMOTE_ADDR'] = '192.0.2.1'
            self.assertEqual(app.wsgi_app(env, None), expected)
