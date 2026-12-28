"""Certificate bootstrap shared by the Gunicorn and development entrypoints."""
import os
import subprocess
import tempfile
from pathlib import Path


def ensure_tls_pair(certfile, keyfile):
    cert, key = Path(certfile), Path(keyfile)
    if os.path.lexists(cert) or os.path.lexists(key):
        if not all(p.is_file() and p.stat().st_size and os.access(p, os.R_OK) for p in (cert, key)):
            raise RuntimeError('Incomplete TLS pair: restore cert.pem and key.pem before starting')
        return

    # A failed command must never leave a partial pair in the live paths.
    with tempfile.TemporaryDirectory(dir=cert.parent) as stage:
        new_cert, new_key = Path(stage) / 'cert.pem', Path(stage) / 'key.pem'
        subprocess.run([
            'openssl', 'req', '-x509', '-newkey', 'rsa:4096',
            '-keyout', str(new_key), '-out', str(new_cert),
            '-days', '365', '-nodes', '-subj', '/CN=localhost',
        ], check=True, timeout=120)
        if not new_key.stat().st_size or not new_cert.stat().st_size:
            raise RuntimeError('Empty TLS certificate or key')
        new_key.chmod(0o600)
        # Exclusive publication also protects an operator installing a pair
        # during generation. Never overwrite a file or follow a dangling link.
        os.link(new_cert, cert)
        try:
            os.link(new_key, key)
        except OSError:
            if cert.exists() and not cert.is_symlink() and cert.samefile(new_cert):
                cert.unlink()
            raise
