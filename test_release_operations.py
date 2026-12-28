"""Run package hook fragments with synthetic files and a private command path."""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).parent
HOOKS = ROOT / 'desktop/app/build/linux'


class ReleaseOperations(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.bin = self.dir / 'bin'
        self.bin.mkdir()

    def run_fragment(self, text, *args, tools=()):
        for tool in tools:
            if not (self.bin / tool).exists():
                (self.bin / tool).symlink_to(shutil.which(tool))
        script = self.dir / 'fixture.sh'
        script.write_text(text)
        return subprocess.run(['/bin/bash', str(script), *args], cwd=self.dir,
                              env={'PATH': str(self.bin)}, capture_output=True, text=True, timeout=5)

    def test_upgrade_does_not_uninstall_the_new_package(self):
        hook = (HOOKS / 'after-remove.sh').read_text()
        for folder in ('/usr', '/opt', '/etc', '/run'):
            hook = hook.replace(folder + '/', str(self.dir) + folder + '/')
        stub = self.bin / 'update-alternatives'
        stub.write_text('#!/bin/bash\necho called > removed\n')
        stub.chmod(0o755)
        for arg in ('upgrade', '1', 'abort-upgrade', '2'):
            result = self.run_fragment(hook, arg)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse((self.dir / 'removed').exists())
        result = self.run_fragment(hook, 'remove')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.dir / 'removed').exists())

    def test_existing_dangling_cli_link_is_preserved(self):
        hook = (HOOKS / 'after-install.sh').read_text().split('# ONE.GY: the bundled onegy binary', 1)[1]
        hook = hook.split('\n', 1)[1].split('# ONE.GY: install updates', 1)[0]
        hook = hook.replace('/usr/bin/onegy', str(self.dir / 'onegy'))
        target = self.dir / 'onegy'
        target.symlink_to('operator')
        result = self.run_fragment(hook, tools=('readlink', 'ln'))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(os.readlink(target), 'operator')
        target.unlink()
        result = self.run_fragment(hook, tools=('readlink', 'ln'))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(os.readlink(target).endswith('/resources/engine/onegy'))

    def test_published_cli_and_manifest_readable_by_web_service(self):
        # Only the publish loop; no Go, production config or signing key.
        build = (ROOT / 'client/build.sh').read_text()
        publish = build[build.index('mkdir -p "$OUTDIR"\nfor target'):]
        stage = self.dir / 'stage'
        (stage / 'linux-amd64').mkdir(parents=True)
        (stage / 'linux-amd64/onegy').write_text('binary')
        (stage / 'manifest.json').write_text('{}')
        result = self.run_fragment('set -eu\nSTAGING=stage\nOUTDIR=out\nTARGETS=(linux/amd64)\n' + publish,
                                   tools=('mkdir', 'mktemp', 'cp', 'chmod', 'mv'))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.dir / 'out/manifest.json').stat().st_mode & 0o777, 0o644)
        self.assertEqual((self.dir / 'out/linux-amd64/onegy').stat().st_mode & 0o777, 0o755)
