"""Exercise a copied installer with fake provisioning commands, never the live app."""
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from dotenv import dotenv_values


class SetupSafety(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / 'One Storage 100%'
        self.bin = self.root / 'bin'
        self.unit = self.root / 'units/onegy.service'
        self.config = self.root / '.env'
        self.key = self.root / 'key.pem'
        self.cert = self.root / 'cert.pem'
        for folder in (self.bin, self.unit.parent, self.root / 'client', self.root / 'venv/bin'):
            folder.mkdir(parents=True)
        script = Path(__file__).with_name('setup.sh').read_text()
        script = script.replace('/etc/systemd/system/', 'units/').replace('/run/systemd/system', 'units')
        (self.root / 'setup.sh').write_text(script)
        (self.root / '.env.example').write_text('#WEB_PORT=1234\nDOMAIN=placeholder\nOTHER=keep\n')
        (self.root / 'client/go.mod').write_text('module test\n\ngo 1.29.2\n')
        (self.root / 'client/build.sh').write_text('echo built >> builds\n')
        # Deny fallback to any installed systemctl, mysql, pip, etc.
        for tool in 'bash dirname awk sort mktemp flock ln chmod rm stat cat'.split():
            (self.bin / tool).symlink_to(shutil.which(tool))
        self.command('python3', 'exec "$PYTHON" -B "$@"')
        (self.root / 'venv/bin/python').symlink_to(self.bin / 'python3')
        (self.bin / 'secrets.py').write_text('def token_hex(n): return "a" * (2*n)\n')
        (self.bin / 'cryptography').mkdir()
        (self.bin / 'cryptography/__init__.py').touch()
        (self.bin / 'cryptography/fernet.py').write_text(
            'class Fernet:\n    def generate_key(): return b"test-only"\n')
        self.command('../venv/bin/pip', ':')
        self.command('../venv/bin/flask', '[[ -z ${DATABASE_URL+x} ]] && echo "$*" >> flask.log')
        self.command('sudo', 'exec "$@"')
        self.command('hostname', 'echo example.test')
        self.command('go', 'echo "go version go${GO_TEST_VERSION:-1.29.2} linux/amd64"')
        self.command('systemctl', '[[ $1 != cat ]] || exit 1; echo "$*" >> systemctl.log')
        self.command('install', '[[ $4 == units/onegy.service ]]; cat "$3" > "$4"')
        self.command('mysql', '''
            echo "$*" >> mysql.args
            sql=$(cat)
            echo "$sql" >> mysql.sql
            if [[ $sql == SELECT* ]]; then echo "${TAKEN:-0}"; exit 0; fi
            if [[ -n ${FAIL_DB:-} ]]; then exit 1; fi
            if [[ -n ${RACE_ENV:-} ]]; then echo operator > .env; fi
        ''')
        self.command('openssl', '''
            while (($#)); do
                case $1 in
                    -keyout) echo key > "$2"; if [[ -n ${FAIL_TLS:-} ]]; then exit 1; fi ;;
                    -out) echo certificate > "$2" ;;
                esac
                shift
            done
        ''')

    def command(self, name, body):
        path = self.bin / name
        path.write_text('#!/bin/bash\nset -eu\n' + body + '\n')
        path.chmod(0o755)

    def invoke(self, answers=(), *, success=True, **overrides):
        env = dict(PATH=str(self.bin), PYTHON=sys.executable, PYTHONPATH=str(self.bin),
                   HOME=str(self.root), DATABASE_URL='unrelated', **overrides)
        result = subprocess.run(['/bin/bash', 'setup.sh'], cwd=self.root, env=env, timeout=15,
                                input=''.join(a + '\n' for a in answers), text=True, capture_output=True)
        self.assertEqual(result.returncode == 0, success, result.stdout + result.stderr)
        self.assertEqual(list(self.root.glob('.setup.*')), [])
        return result.stdout + result.stderr

    def test_fresh_database_and_service_with_spaces_then_non_destructive_rerun(self):
        output = self.invoke([''] * 9)
        config = dotenv_values(self.config)
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.key.stat().st_mode & 0o777, 0o600)
        self.assertEqual(config['OTHER'], 'keep')
        self.assertEqual(config['TRUSTED_PROXY_HOPS'], '0')
        self.assertEqual(config['BIND_HOST'], '127.0.0.1')
        self.assertEqual(config['FERNET_KEY'], 'test-only')
        self.assertIn('a' * 48, config['DATABASE_URL'])
        self.assertNotIn('a' * 48, output + (self.root / 'mysql.args').read_text())
        sql = (self.root / 'mysql.sql').read_text()
        self.assertNotIn('ALTER USER', sql)
        self.assertNotIn('IF NOT EXISTS', sql)
        self.assertLess(sql.index('CREATE USER'), sql.index('GRANT ALL PRIVILEGES ON `onegy`.*'))
        self.assertIn('--skip-force', (self.root / 'mysql.args').read_text())
        self.assertIn('WorkingDirectory=' + str(self.root).replace('%', '%%') + '\n', self.unit.read_text())
        self.assertIn('ExecStart=/bin/bash ./start.sh\n', self.unit.read_text())
        self.assertTrue((self.root / 'builds').exists())
        self.unit.write_text('operator unit')
        self.config.write_text('SECRET_KEY=custom\nFERNET_KEY=custom\nDATABASE_URL=test\nexport DOMAIN="test.local" # custom\n')
        watched = [self.config, self.cert, self.key, self.unit, self.root / 'mysql.sql', self.root / 'systemctl.log']
        before = [p.read_bytes() for p in watched]
        rerun = self.invoke()
        self.assertIn('https://test.local/register', rerun)
        self.assertNotIn('bash start.sh', rerun)
        self.assertEqual([p.read_bytes() for p in watched], before)

    def test_name_collision_precedes_any_ddl(self):
        self.invoke([''] * 7, TAKEN='1', success=False)
        sql = (self.root / 'mysql.sql').read_text()
        self.assertIn('mysql.user', sql)
        self.assertIn('information_schema.SCHEMATA', sql)
        self.assertNotIn('CREATE', sql)
        self.assertNotIn('GRANT', sql)
        self.assertFalse(self.config.exists())

    def test_reject_grant_patterns_and_invalid_users(self):
        for db, user in [('app_1', 'valid'), ('app%', 'valid'), ('app', 'bad-user')]:
            with self.subTest(db=db, user=user):
                self.invoke([''] * 5 + [db, user], success=False)
                self.assertFalse((self.root / 'mysql.sql').exists())
                self.assertFalse(self.config.exists())

    def test_failed_provisioning_and_concurrent_config_do_not_publish(self):
        self.invoke([''] * 7, FAIL_DB='1', success=False)
        self.assertFalse(self.config.exists())
        self.invoke([''] * 7, RACE_ENV='1', success=False)
        self.assertEqual(self.config.read_text(), 'operator\n')
        self.assertFalse((self.root / 'flask.log').exists())

    def test_existing_incomplete_files_or_dangling_links_are_never_replaced(self):
        for path in [self.cert, self.key, self.config]:
            with self.subTest(path=path):
                path.symlink_to('absent')
                self.invoke(success=False)
                self.assertTrue(path.is_symlink())
                path.unlink()
                path.write_text('operator')
                self.invoke(success=False)
                self.assertEqual(path.read_text(), 'operator')
                path.unlink()
        self.assertFalse((self.root / 'flask.log').exists())

    def test_interrupted_tls_leaves_no_pair_and_rerun_can_link_existing_files(self):
        self.invoke([''] * 8, FAIL_TLS='1', success=False)
        self.assertFalse(self.key.exists())
        self.assertFalse(self.cert.exists())
        before = self.config.read_bytes()
        (self.root / 'chain').write_text('chain')
        (self.root / 'private').write_text('private')
        self.invoke(['2', 'chain', 'private', 'n'])
        self.assertTrue(self.cert.is_symlink() and self.key.is_symlink())
        self.assertEqual(self.key.read_text(), 'private')
        self.assertEqual(self.config.read_bytes(), before)

    def test_no_blank_wildcard_or_malformed_trust_on_nonloopback(self):
        for ips in ['', ',', '0.0.0.0/0', '::/0', '10.0.0.4/8', '::ffff:10.2.3.4', '10.0.0.1, bad']:
            with self.subTest(ips=ips):
                output = self.invoke(['', 'y', '0.0.0.0', ips, '', '', '', ''], success=False)
                self.assertIn('TRUSTED_PROXY_IPS', output)
                self.assertFalse(self.config.exists())
                self.assertFalse((self.root / 'mysql.sql').exists())

    def test_local_proxy_default_manual_url_and_go_minimum(self):
        output = self.invoke(['', 'y', '', '', '', 'n', 'mysql+pymysql://example/test', '', 'n'],
                             GO_TEST_VERSION='1.29.1')
        self.assertIn('Go 1.29.2+', output)
        self.assertFalse((self.root / 'builds').exists())
        config = dotenv_values(self.config)
        self.assertEqual(config['TRUSTED_PROXY_HOPS'], '1')
        self.assertEqual(config['TRUSTED_PROXY_IPS'], '127.0.0.1')
        self.assertEqual(config['BIND_HOST'], '127.0.0.1')
        self.assertEqual(config['DATABASE_URL'], 'mysql+pymysql://example/test')
        self.assertFalse((self.root / 'mysql.sql').exists())

    def test_rerun_fails_closed_on_unrestricted_proxy_without_editing_existing_config(self):
        before = 'SECRET_KEY=custom\nFERNET_KEY=custom\nDATABASE_URL=test\nTRUSTED_PROXY_HOPS=1\n'
        self.config.write_text(before)
        self.assertIn('TRUSTED_PROXY_IPS', self.invoke(success=False))
        self.assertEqual(self.config.read_text(), before)
        self.assertFalse((self.root / 'flask.log').exists())

    def test_template_conflict_never_publishes_or_provisions(self):
        (self.root / '.env.example').write_text('DOMAIN=first\nDOMAIN=second\n')
        self.assertIn('round-trip', self.invoke([''] * 7, success=False))
        self.assertFalse(self.config.exists())
        self.assertFalse((self.root / 'mysql.sql').exists())


if __name__ == '__main__':
    unittest.main()
