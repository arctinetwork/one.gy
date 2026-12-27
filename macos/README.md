# One Storage Photos — Grey

The `photo.stack` menu-bar item controls a one-way archive from the signed-in Mac user's **System Photo Library** to the encrypted `iPhone Backup` folder. It does not control Apple’s iCloud Photos setting, remove originals, free iCloud storage or verify an existing iPhone archive. It requires the Mac to be awake and logged in. The initial switch is off. After authorization the switch persists across logins. Turning it off invalidates the timer, cancels the current Photos request and private URL session, and preserves prepared encrypted parts for resumption. A request already committed on the server may still finish.

## Activation

1. Release the matching `src/app/110_auth_decorators.py` and `src/app/375_apiv1_sync.py` changes with device sync enabled. The running server must accept `platform: macos` before enrollment. Run the standard `db-upgrade` step before serving large backups; the multipart receipt manifest now uses LONGTEXT on MariaDB/MySQL. Check unrelated working-tree changes before restarting a service.
2. On Grey, run `~/Applications/Install Tailscale.pkg`, approve the network extension and VPN configuration, and sign in. In the container's interactive console, use `tailscale up --accept-dns=false` and authorize the same tailnet. Do not share login URLs or credentials in chat.
3. Restrict tailnet access to Grey on the server's TCP port 5000. Check `tailscale serve status` for existing routes first. For a new route, run `tailscale serve --bg --tcp=5000 tcp://127.0.0.1:5000`, then `tailscale ip -4`. This forwards raw TLS inside the tailnet, not via Funnel. Disable **only this forward** with `tailscale serve --tcp=5000 off`. The container uses userspace networking and does not need `/dev/net/tun`.
4. Verify the existing phone originals against the independent archive and test restoring unmodified originals before deleting **anything**. Items not yet uploaded to iCloud cannot appear on Grey. If iCloud is full, sync may stop. Deletion in Photos syncs to iPhone, iCloud and other connected libraries; when over quota there may be no recovery period. This relay never deletes from Photos. Monitor actual storage in Apple settings, not relay counts.
5. Ensure Grey and the phone use the intended Apple Account and System Photo Library before turning on iCloud Photos. Enabling it can merge existing libraries. On Grey, use Optimize Mac Storage if appropriate. The relay requests original bytes through PhotoKit when needed; available local space still matters for large videos and the Photos cache.
6. Open the menu-bar item, enter the container's Tailscale IPv4, and choose **Connect One Storage**. The nonpersistent sign-in window is restricted to `https://one.gy`; unlock Files and choose **Use iPhone Backup**. Confirm the displayed user and password in the native panel, with a fresh 2FA code if enabled. The Mac stores the master key and scoped device token in the user's login Keychain. **New captures only** starts at enrollment by capture date, not import date. Earlier/undated imports and older originals are excluded. **Full visible library** can include other devices on this Apple Account. It deduplicates local version receipts, not other backups or a new Mac library. Original Live Photo images and motion are separate resources. Album organization and non-destructive edits are not mirrored.
7. Turn on **Sync photos and videos** and grant Photos access. Check a new, disposable photo, Live Photo and video before relying on this. Test pause/resume, confirm remote download and decryption, and compare bytes against the exported unmodified originals. Keep the archive independent. Pause before disconnecting or changing the System Photo Library or Apple Account.

## Verification and limits

On enable and every five minutes, the relay scans eligible resources. It processes one at a time and streams encrypted 4 MiB parts to private staging. Upload retries reuse the same ID. `saved` counts server-confirmed ciphertext receipts, not replica copies. The replication count records matching checksum and size on all enabled targets, with at least two explicitly hash-verified copies. This is a historical database snapshot, not a live restore check. Session expiry, a missing receipt or a single target can leave replication unconfirmed. No cleanup is authorized based on these counters. The private transport accepts only the configured Tailscale IPv4 on TCP 5000 and the pinned One Storage leaf certificate. It does not silently fall back to the public server for uploads. Certificate rotation requires a new trusted build.

## Build and checks

On the storage server obtain the private listener's public fingerprint locally:

```sh
openssl s_client -connect 127.0.0.1:5000 -servername one.gy </dev/null 2>/dev/null | openssl x509 -noout -fingerprint -sha256
```

On Apple Silicon macOS 13+ with Swift and the macOS SDK, build from an empty output directory with `ORIGIN_PIN` set to the verified fingerprint (64 hex characters, no colons). Run `bash /path/to/project/macos/build.sh`, then `bash /path/to/project/macos/install.sh` as the signed-in user. The installer is for fresh installations and won't overwrite the app or login item.

Run these offline tests from the source root on macOS, with `$TMPDIR` pointing to the test workspace:

```sh
swiftc -swift-version 5 ios/{Enrollment,Seal,Transfer,BackupQueue,PhotoWork}.swift macos/{RelayRun,RelayRunTests}.swift -o "$TMPDIR/relay-run" && "$TMPDIR/relay-run"
swiftc -swift-version 5 -D RELAY_TESTS ios/{Enrollment,Seal,Transfer,BackupQueue,PhotoWork}.swift macos/{RelayAPI,RelayAPITests}.swift -o "$TMPDIR/relay-api" && "$TMPDIR/relay-api"
```

Server tests: `venv/bin/python -B ios/test_backup_scope.py -v` uses isolated SQLite and simulated storage. `node ios/backup.test.cjs` checks the shared web enrollment bridge.
