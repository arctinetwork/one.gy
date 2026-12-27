#!/bin/bash
###############################################################################
#  setup.sh — interactive first-time install for ONE.GY.
#
#  Usage:  bash setup.sh
#
#  Creates the Python venv, a MariaDB database + user (optional), .env with
#  fresh keys, a TLS certificate, the E2EE CLI binaries and (optionally) a
#  systemd service. Safe to re-run: an existing venv, .env and certificate
#  are kept. The first account registered in the browser becomes the admin.
###############################################################################
set -euo pipefail

APP_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd "$APP_DIR"

# Keep this checkout locked through setup/startup. The Gunicorn master
# inherits the descriptor, so a second start cannot run live maintenance.
exec 9<.
flock -n 9 || { echo 'ONE.GY is already running or being configured; stop it first.' >&2; exit 1; }

step() { echo; echo "==> $*"; }
die()  { echo "ERROR: $*" >&2; exit 1; }
ask()  {  # ask <var> <prompt> [default]
    local reply
    read -rp "$2${3:+ [$3]}: " reply || die "Input ended during setup"
    printf -v "$1" '%s' "${reply:-${3:-}}"
}
yes_no() {  # yes_no <prompt> <Y|N>
    local reply
    read -rp "$1 [$2]: " reply || die "Input ended during setup"
    [[ "${reply:-$2}" =~ ^[Yy] ]]
}
as_root() { if [[ $EUID -eq 0 ]]; then "$@"; else sudo "$@"; fi; }

# ─── 1. Prerequisites ────────────────────────────────────────────────────────
step "Checking prerequisites"
# A dangling renewal link is still operator-owned. Never write through it or
# replace the surviving half of an existing certificate/key pair.
if [[ -e cert.pem || -L cert.pem || -e key.pem || -L key.pem ]]; then
    for path in cert.pem key.pem; do
        [[ -f $path && -r $path && -s $path ]] || die "Incomplete TLS pair: restore cert.pem and key.pem before rerunning setup"
    done
fi
if [[ -e .env || -L .env ]]; then
    [[ -f .env && -r .env && -s .env ]] || die "Restore the existing .env before rerunning setup"
fi
# Flask and python-dotenv prefer exported values over this deployment's file.
unset DB_PASS DATABASE_URL SECRET_KEY FERNET_KEY DOMAIN WEB_PORT BIND_HOST TRUSTED_PROXY_IPS TRUSTED_PROXY_HOPS
command -v python3 >/dev/null || die "python3 not found (Debian/Ubuntu: apt install python3 python3-venv)"
python3 -c 'import venv, ensurepip' 2>/dev/null || die "python3 venv support missing (Debian/Ubuntu: apt install python3-venv)"
command -v openssl >/dev/null || die "openssl not found (apt install openssl)"
GO_BIN="$(command -v go || true)"
[[ -z "$GO_BIN" && -x /usr/local/go/bin/go ]] && GO_BIN=/usr/local/go/bin/go
GO_REQUIRED="$(awk '$1 == "go" {print $2; exit}' client/go.mod)"
[[ -n $GO_REQUIRED ]] || die "Missing Go version in client/go.mod"
GO_VERSION=""
if [[ -n $GO_BIN ]]; then
    GO_VERSION="$(GOTOOLCHAIN=local "$GO_BIN" version | awk '{sub(/^go/, "", $3); print $3}' || true)"
fi
if [[ ! $GO_VERSION =~ ^[0-9]+\.[0-9]+(\.[0-9]+)?$ ]] || ! printf '%s\n' "$GO_REQUIRED" "$GO_VERSION" | sort -VC; then
    echo "    No suitable Go toolchain: skipping CLI (install Go $GO_REQUIRED+ from https://go.dev/dl/ and re-run)."
    GO_BIN=""
fi
echo "    python3 $(python3 -c 'import platform; print(platform.python_version())'), openssl OK${GO_BIN:+, go$GO_VERSION}"

# ─── 2. Python environment ──────────────────────────────────────────────────
step "Installing Python dependencies into venv/"
[[ -x venv/bin/python ]] || python3 -m venv venv
venv/bin/pip install --quiet --upgrade pip
venv/bin/pip install --quiet -r requirements.txt
echo "    done"

# ─── 3. Configuration (.env) ────────────────────────────────────────────────
# Stage in a private directory on the target filesystem. Hard links publish
# complete files without replacing a concurrently created path.
stage="$(mktemp -d .setup.XXXXXXXX)"
trap 'rm -rf -- "$stage"' EXIT
CREATE_DB=0
CONFIG=.env
if [[ -f .env ]]; then
    step "Keeping existing .env"
else
    step "Configuring .env"
    ask WEB_PORT "Port for the app to listen on" 5000
    BEHIND_PROXY=0
    TRUSTED_PROXY_IPS=""
    if yes_no "Will a reverse proxy (nginx, Caddy, Cloudflare...) sit in front of it?" N; then
        BEHIND_PROXY=1
        echo "    Keep 127.0.0.1 if the proxy runs on this machine: anyone who can reach the app"
        echo "    port directly could otherwise forge X-Forwarded-For."
        ask BIND_HOST "Address to bind" 127.0.0.1
        ask TRUSTED_PROXY_IPS "Proxy IPs/CIDRs allowed to set X-Forwarded-* (comma-separated)" \
            "$([[ "$BIND_HOST" == 127.0.0.1 ]] && echo 127.0.0.1 || true)"
        [[ -n $TRUSTED_PROXY_IPS ]] || die "Set TRUSTED_PROXY_IPS to the proxy's IP or CIDR; blank trusts every peer"
        echo "    Configuring one proxy hop. Firewall port $WEB_PORT to allow only the proxy."
        DOMAIN_DEFAULT="$(hostname -f 2>/dev/null || hostname)"
    else
        echo "    Keep the listener private until you register the first administrator."
        ask BIND_HOST "Address to bind" 127.0.0.1
        DOMAIN_DEFAULT="$(hostname -f 2>/dev/null || hostname):$WEB_PORT"
    fi
    echo "    DOMAIN is the host users type in the browser, with :port unless served on 443."
    ask DOMAIN "Domain" "$DOMAIN_DEFAULT"

    if command -v mysql >/dev/null && yes_no "Create a local MariaDB/MySQL database and user now (needs root/sudo)?" Y; then
        ask DB_NAME "Database name" onegy
        ask DB_USER "Database user" onegy
        # _ and % in a database-level GRANT can match other databases.
        [[ $DB_NAME =~ ^[A-Za-z0-9]{1,64}$ ]] || die "Database name must use 1-64 letters or digits (no GRANT wildcards)"
        [[ $DB_USER =~ ^[A-Za-z0-9_]{1,32}$ ]] || die "Database user must use 1-32 letters, digits or _"
        CREATE_DB=1
        DB_PASS="$(python3 -c 'import secrets; print(secrets.token_hex(24))')"
        DATABASE_URL="mysql+pymysql://$DB_USER:$DB_PASS@localhost:3306/$DB_NAME?charset=utf8mb4"
    else
        echo "    Format: mysql+pymysql://USER:PASSWORD@HOST:3306/DBNAME?charset=utf8mb4"
        read -rsp "DATABASE_URL: " DATABASE_URL || die "Input ended during setup"
        echo
        [[ -n "$DATABASE_URL" ]] || die "DATABASE_URL is required"
    fi

    CONFIG="$stage/config"
    DATABASE_URL="$DATABASE_URL" DOMAIN="$DOMAIN" WEB_PORT="$WEB_PORT" BIND_HOST="$BIND_HOST" \
    TRUSTED_PROXY_HOPS="$BEHIND_PROXY" TRUSTED_PROXY_IPS="$TRUSTED_PROXY_IPS" \
    venv/bin/python - "$CONFIG" <<'PY'
import os, re, secrets, sys
from pathlib import Path
from cryptography.fernet import Fernet
from dotenv import dotenv_values

values = {key: os.environ[key] for key in ('DATABASE_URL', 'DOMAIN', 'WEB_PORT', 'BIND_HOST',
                                          'TRUSTED_PROXY_HOPS', 'TRUSTED_PROXY_IPS')}
values.update(SECRET_KEY=secrets.token_hex(32), FERNET_KEY=Fernet.generate_key().decode())
text = Path('.env.example').read_text(encoding='utf-8')
for key, value in values.items():
    line = f'{key}={value}'
    text, count = re.subn(rf'^#?{key}=.*$', lambda _: line, text, count=1, flags=re.M)
    if not count:
        text += f'\n{line}\n'
os.umask(0o077)
with open(sys.argv[1], 'x', encoding='utf-8') as out:
    out.write(text)
parsed = dotenv_values(sys.argv[1])
for key, value in values.items():
    if parsed.get(key) != value:
        raise SystemExit(f'ERROR: {key} did not round-trip through dotenv; check quoting or URL encoding')
PY
fi

# Use the same dotenv parser as the server, including on reruns. Never source
# shell commands from .env. Validate before provisioning or upgrading a database.
SETTINGS="$(venv/bin/python - "$CONFIG" <<'PY'
import ipaddress, re, sys
from dotenv import dotenv_values

config = dotenv_values(sys.argv[1])
for key in ('SECRET_KEY', 'FERNET_KEY', 'DATABASE_URL'):
    if not config.get(key):
        raise SystemExit(f'ERROR: Missing {key}; restore .env before continuing')
port = config.get('WEB_PORT', '5000')
if not re.fullmatch('[0-9]{1,5}', port or '') or not 1 <= int(port) <= 65535:
    raise SystemExit('ERROR: WEB_PORT must be 1-65535')
site = config.get('DOMAIN', f'localhost:{port}')
if not re.fullmatch(r'[a-zA-Z0-9.\-\[\]:]+', site or ''):
    raise SystemExit('ERROR: DOMAIN must be a host with optional port')
hops = config.get('TRUSTED_PROXY_HOPS') or '0'
if not hops.isdecimal():
    raise SystemExit('ERROR: TRUSTED_PROXY_HOPS must be a nonnegative integer')
if int(hops):
    for entry in (config.get('TRUSTED_PROXY_IPS') or '').split(','):
        try:
            network = ipaddress.ip_network(entry.strip())
        except ValueError:
            raise SystemExit('ERROR: TRUSTED_PROXY_IPS requires explicit IPs or network CIDRs')
        if network.prefixlen == 0:
            raise SystemExit('ERROR: TRUSTED_PROXY_IPS cannot trust all addresses')
        # The app normalizes IPv4-mapped peers to plain IPv4 before testing membership.
        if network.version == 6 and network.network_address.ipv4_mapped is not None:
            raise SystemExit('ERROR: Use plain IPv4 addresses for mapped peers in TRUSTED_PROXY_IPS')
print(site, port)
PY
)"
read -r SITE PORT <<< "$SETTINGS"

if [[ $CREATE_DB == 1 ]]; then
    # Check both names before any DDL. Plain CREATE plus abort-on-error batch
    # mode also stops before GRANT if a name is taken after this check.
    mysql_args=(--protocol=socket --batch --skip-column-names --skip-force)
    taken="$(as_root mysql "${mysql_args[@]}" <<SQL
SELECT EXISTS(SELECT 1 FROM information_schema.SCHEMATA WHERE SCHEMA_NAME = '$DB_NAME')
    OR EXISTS(SELECT 1 FROM mysql.user WHERE User = '$DB_USER');
SQL
)"
    [[ $taken == 0 ]] || die "Database or user already exists; choose new names or provide your own DATABASE_URL"
    # SQL goes in on stdin so the password never appears in ps or sudo logs.
    as_root mysql "${mysql_args[@]}" <<SQL || die "Provisioning failed; check for partially created database/user before retrying"
CREATE DATABASE \`$DB_NAME\` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
CREATE USER '$DB_USER'@'localhost' IDENTIFIED BY '$DB_PASS';
GRANT ALL PRIVILEGES ON \`$DB_NAME\`.* TO '$DB_USER'@'localhost';
SQL
    echo "    created database '$DB_NAME' and user '$DB_USER'"
fi
if [[ $CONFIG != .env ]]; then
    ln -T -- "$CONFIG" .env || die "Cannot publish .env without overwriting an existing file"
    echo "    wrote .env (SECRET_KEY and FERNET_KEY generated)"
    echo "    BACK UP .env: losing FERNET_KEY makes server-side encrypted data unrecoverable."
fi

# ─── 4. TLS certificate (gunicorn serves HTTPS from cert.pem / key.pem) ─────
if [[ -e cert.pem && -e key.pem ]]; then
    step "Keeping existing cert.pem / key.pem"
else
    step "TLS certificate"
    echo "    1) self-signed (fine behind a proxy, or for testing)"
    echo "    2) link an existing certificate (e.g. Let's Encrypt fullchain.pem + privkey.pem)"
    ask TLS_CHOICE "Choose" 1
    if [[ "$TLS_CHOICE" == 2 ]]; then
        ask CERT_PATH "Certificate path" "/etc/letsencrypt/live/${SITE%%:*}/fullchain.pem"
        [[ $CERT_PATH == /* ]] || CERT_PATH="$APP_DIR/$CERT_PATH"
        ask KEY_PATH "Private key path" "${CERT_PATH%/*}/privkey.pem"
        [[ $KEY_PATH == /* ]] || KEY_PATH="$APP_DIR/$KEY_PATH"
        ln -s -- "$CERT_PATH" "$stage/cert.pem"
        ln -s -- "$KEY_PATH" "$stage/key.pem"
    elif [[ $TLS_CHOICE == 1 ]]; then
        openssl req -x509 -newkey rsa:4096 -nodes -days 825 -subj "/CN=$(hostname)" \
            -keyout "$stage/key.pem" -out "$stage/cert.pem" 2>/dev/null || die "TLS generation failed"
        chmod 600 "$stage/key.pem"
    else
        die "Choose 1 or 2 for TLS"
    fi
    for path in cert.pem key.pem; do
        [[ -f $stage/$path && -r $stage/$path && -s $stage/$path ]] || die "Missing or unreadable TLS file: $path"
    done
    ln -PT -- "$stage/cert.pem" cert.pem
    if ! ln -PT -- "$stage/key.pem" key.pem; then
        if [[ $(stat -c '%d:%i' cert.pem) == "$(stat -c '%d:%i' "$stage/cert.pem")" ]]; then
            rm -- cert.pem
        fi
        die "Failed publishing key.pem; check existing TLS files"
    fi
    if [[ $TLS_CHOICE == 2 ]]; then
        echo "    linked (renewals are picked up on restart)"
    else
        echo "    created a self-signed certificate (browsers will warn until you use a real one)"
    fi
fi

# ─── 5. Database schema ─────────────────────────────────────────────────────
step "Creating / upgrading the database schema"
venv/bin/flask --app app db-upgrade >/dev/null || die "db-upgrade failed — check DATABASE_URL in .env"
echo "    done"

# ─── 6. onegy CLI binaries (client/) ────────────────────────────────────────
if [[ -n "$GO_BIN" ]]; then
    step "Building the CLI binaries (served from /cli)"
    PATH="$(dirname "$GO_BIN"):$PATH" bash client/build.sh >/dev/null
    echo "    done; CLI updates are signed with CLI_SIGNING_KEY_FILE (default ~/.config/onegy/cli-signing.key): back it up"
fi

# ─── 7. Service ─────────────────────────────────────────────────────────────
exec 9<&-  # allow systemd to acquire the service lock
MANAGED=0
UNIT=/etc/systemd/system/onegy.service
if [[ -e $UNIT || -L $UNIT ]] || { command -v systemctl >/dev/null && systemctl cat onegy.service >/dev/null 2>&1; }; then
    MANAGED=1
    step "Keeping existing onegy.service (not restarted)"
elif command -v systemctl >/dev/null && [[ -d /run/systemd/system ]] \
        && yes_no "Install and start a systemd service (onegy.service)?" Y; then
    RUN_USER="$(stat -c %U "$APP_DIR")"
    [[ $APP_DIR != *[[:cntrl:]]* ]] || die "Unsupported control character in application path"
    cat > "$stage/onegy.service" <<EOF
[Unit]
Description=ONE.GY
After=network-online.target mariadb.service mysql.service

[Service]
User=$RUN_USER
WorkingDirectory=${APP_DIR//%/%%}
ExecStart=/bin/bash ./start.sh
Restart=always
RestartSec=20
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
EOF
    as_root install -m 0644 "$stage/onegy.service" "$UNIT"
    as_root systemctl daemon-reload
    as_root systemctl enable --now onegy.service
    MANAGED=1
    echo "    started; logs: journalctl -u onegy -f"
fi

# ─── 8. First admin ─────────────────────────────────────────────────────────
step "Next: create the admin account IMMEDIATELY"
[[ "$MANAGED" == 1 ]] || echo "    Start the server:  bash start.sh"
echo "    Open https://$SITE/register and register NOW."
echo "    WARNING: the FIRST account registered becomes the administrator, and"
echo "    registration is open to anyone who can reach the server. Until you have"
echo "    registered, whoever gets there first can claim admin, so do it before"
echo "    opening the firewall or sharing the address. To run a private instance,"
echo "    turn off registration afterwards in the Admin settings."
echo "    For local-only setup, register at https://127.0.0.1:$PORT/register before exposing the service."
