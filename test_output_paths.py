"""Output selection and publication using disposable local files."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parent / 'static' / 'crypt.sh'


class OutputPaths(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / 'a.txt'
        self.source.write_bytes(b'input')
        self.target = self.root / 'a.txt.enc'
        self.target.write_bytes(b'first')

    def invoke(self, choices):
        result = subprocess.run(['bash', str(SCRIPT)], cwd=self.root, input='\n\n' + choices,
                                capture_output=True, text=True, timeout=15,
                                env={'PATH': os.environ['PATH'], 'TERM': 'dumb'})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.source.read_bytes(), b'input')
        self.assertFalse(list(self.root.glob('.crypt-*')))
        return result.stdout

    def test_second_collision_requires_a_second_decision(self):
        other = self.root / 'b.txt'
        other.write_bytes(b'unrelated')
        output = self.invoke('j\nb.txt\nj\nnew name\n\nfixture\nfixture\n')
        self.assertEqual(output.count('File already exists:'), 2)
        self.assertEqual(other.read_bytes(), b'unrelated')
        self.assertEqual(self.target.read_bytes(), b'first')
        self.assertGreater((self.root / 'new name').stat().st_size, 0)

    def test_rejects_directory_link_and_input(self):
        (self.root / 'folder').mkdir()
        (self.root / 'link').symlink_to(self.target)
        self.invoke('j\nfolder\nlink\na.txt\nsafe\n\nfixture\nfixture\n')
        self.assertEqual(self.target.read_bytes(), b'first')
        self.assertTrue((self.root / 'link').is_symlink())
        self.assertFalse(list((self.root / 'folder').iterdir()))
        self.assertTrue((self.root / 'safe').is_file())

    def test_explicit_replace_still_works(self):
        self.invoke('\n\nfixture\nfixture\n')
        self.assertNotEqual(self.target.read_bytes(), b'first')

    def test_late_collision_does_not_overwrite(self):
        # Exercise the publication step after a different process won the name.
        source = SCRIPT.read_text()
        finalize = source[source.index('_finalize() {'):].split('\n}', 1)[0] + '\n}'
        tmp = self.root / 'new-temporary'
        tmp.write_bytes(b'new')
        script = 'set -eu\nREPLACE_OUTPUT=0\nMODE=1\nTMP_OUT=$1\nOUTPUT_FILE=$2\n' + finalize + '\n_finalize\n'
        result = subprocess.run(['bash', '-s', '--', str(tmp), str(self.target)], cwd=self.root,
                                input=script, text=True, capture_output=True, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Could not publish output', result.stderr)
        self.assertEqual(self.target.read_bytes(), b'first')
