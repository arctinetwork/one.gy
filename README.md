<div align="center">

<img src="static/logos/icon-512.png" alt="ONE.GY" width="96">

# ONE.GY

### Your files, notes and music, encrypted before they leave your device.

A self-hosted, end-to-end encrypted cloud drive with share links, notes,<br>
a music player, desktop sync and a CLI. Your server only ever stores ciphertext.

[![Desktop release](https://img.shields.io/github/v/release/arctinetwork/one.gy?filter=desktop-v*&label=release&color=38BDF8)](https://github.com/arctinetwork/one.gy/releases/latest)
[![License: MIT](https://img.shields.io/badge/license-MIT-1E293B)](LICENSE)
![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![Flask](https://img.shields.io/badge/Flask-000000?logo=flask&logoColor=white)
![MariaDB](https://img.shields.io/badge/MariaDB-003545?logo=mariadb&logoColor=white)
![Go](https://img.shields.io/badge/CLI-Go-00ADD8?logo=go&logoColor=white)

[**Try it at one.gy**](https://one.gy) ·
[Features](#features) ·
[Desktop app](#desktop-app-and-cli) ·
[Self-host](#install) ·
[Configuration](#configuration)

<br>

<img src=".github/assets/files.png" alt="The ONE.GY Files page in dark mode: a folder tree on the left, folders and image thumbnails on the right" width="900">

</div>

<br>

**ONE.GY** is a private Google Drive you run yourself. Files, filenames and
notes are encrypted in your browser with AES-256-GCM before upload, and your
password never reaches the server. Share anything by link: the key travels
after the `#`, so the server can't read what it hosts, even when it's yours.

<table>
<tr>
<td width="33%" valign="top">

**🔐 End-to-end encrypted**<br>
Files, names and notes are sealed on your device. Each file and note has its
own key, wrapped by a master key only you can unlock.

</td>
<td width="33%" valign="top">

**🔗 Links that carry their key**<br>
Share files or whole folders. Add an expiry, a download limit or a password.
Quick share works without an account.

</td>
<td width="33%" valign="top">

**📝 Notes and canvases**<br>
Rich-text notes with checklists, tables and code, plus freeform canvas
boards. Pinned, colour-tagged and encrypted.

</td>
</tr>
<tr>
<td valign="top">

**🎵 Music**<br>
Stream your own library: albums, artists, playlists and liked songs, on
desktop and phone.

</td>
<td valign="top">

**💻 Desktop sync**<br>
Windows and Linux app with live folder sync: two-way, backup or mirror.
Encrypted on your machine.

</td>
<td valign="top">

**⌨️ CLI and API**<br>
`onegy` encrypts locally, uploads to your account or a public link, and
decrypts share links. A REST API with per-user keys covers the rest.

</td>
</tr>
<tr>
<td valign="top">

**🛟 Replication**<br>
Mirror account files up to 5 GiB to S3-compatible or SSH storage nodes,
checksum-verified and scrubbed for integrity.

</td>
<td valign="top">

**🕘 Versions and trash**<br>
Previous versions of a file are kept, and deletes go to a trash you can
restore from.

</td>
<td valign="top">

**🛡️ Locked-down sign-in**<br>
Split-key login, two-factor authentication, a recovery key you keep, and
sign-out of every session in one click.

</td>
</tr>
</table>

---

## Features

### A drive that can't read your files

<img src=".github/assets/preview.jpg" alt="Full-screen image preview with a filmstrip of the other photos in the folder" width="100%">

- Upload, drag and drop, move, rename and search across everything. Grid,
  list, gallery and column views.
- Previews for images, PDFs, text and code open full screen, decrypted in the
  browser.
- The server stores ciphertext, a wrapped master key and a SHA-256 hash of
  your sign-in token. That's it:

| Data | Stored as | Readable by the server |
|---|---|:-:|
| File contents, filenames, notes | Ciphertext | No |
| Master key | Wrapped, never raw | No |
| Link keys | Not stored | No |
| Password | Not stored | No |
| Sign-in token | SHA-256 hash | Hash only |

Your password is stretched with PBKDF2 (600,000 iterations) in the browser and
split in two: one half signs you in, the other unlocks your keys.

### Share in seconds

<img src=".github/assets/quickshare.png" alt="Quick share page: a drop zone with Short link and End-to-end toggles" width="100%">

- **Quick share**: drop a file, get an expiring link. No account needed.
  Guest files stay on your server and are never copied to a storage node.
- **Share links** for any file or folder in your drive, with optional expiry,
  download limit and password.
- The decryption key lives in the link fragment (`#…`), which browsers never
  send to a server.

### Notes and canvases

<p>
  <img src=".github/assets/notes.png" alt="A rich-text note with headings, lists, a checklist and a code block" width="49%">
  <img src=".github/assets/canvas.png" alt="A canvas board with a checklist, a table, a code block and an image" width="49%">
</p>

- A full editor: headings, lists, checklists, tables, quotes, code blocks,
  links, colours and highlights.
- **Canvas** boards for free-form layouts: text, checklists, tables, code,
  images, drawings and arrows.
- Pin, colour-tag and group notes into notebooks. Every note is encrypted with
  its own key.

### Your music, streamed

<img src=".github/assets/music.png" alt="Album page with cover art, a play button and the track list" width="100%">

Point ONE.GY at a music folder on the server and it builds a library with
albums, artists, cover art, playlists and liked songs.

### Fits in your pocket

<img src=".github/assets/mobile.png" alt="Files, Notes and Music on a phone" width="100%">

Every page is built for phones too, no app store needed.

### Desktop app and CLI

<img src=".github/assets/desktop-sync.png" alt="ONE.GY Desktop sync panel with three synced folders: two-way, mirror and backup" width="560" align="right">

**ONE.GY Desktop** puts your drive in its own window and keeps folders on your
computer in sync, encrypted with the same keys as the website.

- **Two-way**, **backup** or **mirror**, as many folder pairs as you like.
- Works with one.gy or any self-hosted server.
- Windows, `.deb`, `.rpm` and AppImage builds that update themselves.

[**Download the desktop app**](https://github.com/arctinetwork/one.gy/releases/latest)

The **`onegy` CLI** for Linux and macOS is served by your own instance. It
encrypts before it uploads, decrypts any share link it downloads, and installs
only updates signed with your instance's release key.

| Command | Result |
|---|---|
| `onegy upload <file>` | Signed in: a private file in `/CLI uploads`. Signed out: a public link that expires after 1 day. |
| `onegy upload --guest <file>` | Always a temporary public link. Use this in scripts that need a link. |
| `onegy upload --account <file>` | Your account, or an error when signed out. |
| `onegy upload --to /Folder <file>` | That folder in your account; missing folders are created. |

Account uploads and folder sync need the sync engine (`onegy daemon`), which
runs on Linux and Windows; the Windows binary comes with the desktop app. There
is no engine for macOS yet, so the macOS CLI makes public links and downloads
only. See `/docs` on your server.

<br clear="right">

### Built for self-hosters

<img src=".github/assets/admin.png" alt="Admin overview with user, file, folder and download counts, storage use and replication health" width="100%">

- An admin console for accounts, storage, notifications, feedback and
  statistics.
- Storage nodes on **S3-compatible** services (Backblaze B2, AWS, MinIO…) or
  over **SSH**, with background replication and integrity scrubs. Account files
  over 5 GiB, or over a lower limit you set (0 turns copies off), stay on the
  server's own disk only.
- Feature flags and limits change at runtime, no restart needed.
- Light and dark themes.

---

## Install

### Requirements

- Linux with flock (util-linux), systemd (optional), Python 3.12 with `venv`, OpenSSL
- MariaDB or MySQL
- Go 1.27+ (optional; builds the CLI that the site serves for download)

On Debian/Ubuntu: `sudo apt install python3 python3-venv mariadb-server openssl`, plus Go from https://go.dev/dl/.

### Setup

```bash
git clone https://github.com/arctinetwork/one.gy.git && cd one.gy
bash setup.sh
```

`setup.sh` requires a stopped service and is safe to re-run (it keeps an existing `venv/`, `.env` and certificate):

1. installs the Python dependencies into `venv/`
2. creates a new database and user, refusing existing names (or accepts your own `DATABASE_URL`)
3. writes `.env` with freshly generated `SECRET_KEY` and `FERNET_KEY`, your domain, port and bind address (behind a reverse proxy it binds to `127.0.0.1` by default and asks for `TRUSTED_PROXY_IPS`)
4. creates a self-signed certificate or links an existing one (gunicorn serves HTTPS from `cert.pem` / `key.pem`)
5. creates the database schema and builds the CLI
6. optionally installs and starts `onegy.service`

### First admin

New installations bind to `127.0.0.1` by default. Register locally at `https://127.0.0.1:<port>/register` before exposing the listener or enabling public proxy access. **The first account registered becomes the administrator.** For a private instance, turn registration off afterwards in the admin settings.

> [!CAUTION]
> Registration is open to anyone who can reach the server. Until you have registered, whoever gets there first claims admin, so register before you open the firewall or share the address.

> [!WARNING]
> Back up `.env`. Losing `FERNET_KEY` makes server-side encrypted data and storage-node credentials unrecoverable.
> Also back up the CLI release signing key (`CLI_SIGNING_KEY_FILE`, default `~/.config/onegy/cli-signing.key`, created by the first CLI build): CLIs built with a lost key never update themselves again.

### Running and updating

- Run `bash start.sh` or use the systemd service. Either one upgrades the schema, runs startup maintenance, then starts gunicorn on `BIND_HOST:WEB_PORT`.
- Before serving this update, back up the database and complete the normal schema upgrade. It creates `music_privacy_interval` for delayed listening reports and `zip_download_reservation` for one-use ZIP refunds, and widens `sync_upload_session.parts_received` to `LONGTEXT` on MariaDB/MySQL. Check the upgrade log for failed column changes before resuming large uploads.
- The upgrade adds nullable `removal_verified_at` columns to `file_replica`, `note_replica`, and `thumbnail_replica`. Do not backfill them from `verified_at`: size checks cannot prove a replica is safe to rely on during node removal. The first removal attempt after upgrade may need additional verification passes.
- Upgrade the server before the sync clients. New clients require server support for checked folder deletion. Reload older browser tabs before converting files: both conversion endpoints require the source preview's `X-File-Revision`.
- Startup refuses overlapping runs or a fresh scheduler lease. After an unclean stop, verify that the service is down and allow 60 seconds for the lease to expire. Restore both TLS files if either is missing; startup will not overwrite the other half.
- Logs: `journalctl -u onegy -f`.
- To update: `git pull`, `venv/bin/pip install -r requirements.txt`, rebuild the CLI with `(cd client && bash build.sh)`, then `sudo systemctl restart onegy`.

## Configuration

- `.env` holds secrets and per-deployment settings. Every variable is documented in `.env.example`.
- Feature flags and tunables can be changed at runtime in the admin UI. These DB settings override the `.env` defaults.
- Behind a reverse proxy, set `TRUSTED_PROXY_HOPS` to the number of proxies and `TRUSTED_PROXY_IPS` to their addresses or CIDRs (comma-separated). `X-Forwarded-*` headers are honoured only from those peers. Without valid trusted addresses, forwarded headers are ignored. Bind to `127.0.0.1` when the proxy runs on the same machine; otherwise firewall `WEB_PORT` so clients cannot bypass the proxy and forge `X-Forwarded-For`.
- External monitoring: `monitor_check.py` requires HTTPS for non-loopback metrics endpoints. Use the final URL, not a redirect. Failed collection keeps prior issues open. Per-node metrics now include `node_id`; alert subjects use stable node IDs instead of names.
- Upload limits: the admin settings cap one file for accounts and for guests separately, up to 100 GiB of original size each. Files that large are sent in parts. `MAX_SIZE_GB` (default 10) limits only a single request, such as a `curl` upload or the API; guests never get more than 10 GiB in one request. Storage allowances per account, a total for guest files and a free-disk reserve apply on top.
- Files kept on the server only (guest files, and account files over the remote copy limit) are not on any storage node. Plan disk space and your own backup for them.
- Music library: set `MUSIC_LIBRARY_PATH` (default `<home>/music`). Keep it outside the app folder.
- User data lives in `uploads/`, `thumbnails/` and `notes/` in the app folder. Storage nodes are added in the admin UI.
- Local purge is for relay/cache mode only. An enabled local replica must keep its files. Manual purge requires two distinct live-verified remote copies; verifying multipart S3 objects can incur a full-object read. Large node removals may require retries while verification progresses.

<details>
<summary><b>How it's built</b></summary>

- **Server**: Flask + MariaDB behind gunicorn, with a scheduler for replication, integrity scrubs and cleanup.
- **Web app**: plain JavaScript and Web Crypto, no framework or build step.
- **CLI and sync engine**: one Go binary, `onegy` (`client/`): the CLI, and the sync engine ONE.GY Desktop runs as `onegy daemon`. Its E2EE package (`client/e2ee`) is byte-compatible with the browser crypto.
- **Desktop app**: Electron shell around the site plus the Go sync engine (`desktop/`).

</details>

## License

MIT. See [LICENSE](LICENSE).
