# One Storage for iPhone 2.0.0 (build 2)

`OneStorage-v2.ipa` is an arm64 iOS 16+ development build. `OneStorage.ipa` is the earlier version. Both use `gy.one.storage`, so installing v2 with the same signing identity upgrades v1 rather than installing alongside it. Keep the original app data; deleting the app can lose the v1 backup history.

## Before using it

1. Release the matching server changes in `src/app/110_auth_decorators.py` and `src/app/375_apiv1_sync.py` through the normal deployment process. Device sync (`allow_desktop_sync`) must be enabled. Run the normal `db-upgrade` step before serving uploads to widen `sync_upload_session.parts_received` to LONGTEXT on MariaDB/MySQL. The previous server rejects the `ios` platform. The server checks the full encrypted size against `MAX_SIZE_GB` and available quota, not just each 4 MiB part.
2. Sign the app with an Apple signing identity and provisioning profile appropriate to the phone. The build script uses a local ad-hoc signature, not a device provisioning profile or App Store signing. Verify Keychain access and Background App Refresh on the phone.
3. Open Files, sign in, unlock encryption, then select **Backup → Enable Background Photos**. Grant full Photos access and confirm the account password and a fresh two-factor code if enabled. The native client derives the login proof locally. The device token can only create encrypted uploads under the selected top-level `iPhone Backup` folder, manage its upload sessions, and revoke itself. Keep this folder private and unshared.
4. Choose **New captures only** after verifying your existing archive. This uses the photo's creation date from setup onward, not the date of import. Older imports and undated items are excluded. **Full visible library** includes older visible items. Receipts are scoped to the account and destination folder. Unscoped v1 and older v2 receipts remain on the device but cannot prove a file exists in this folder. **After upgrading, Full visible library can upload older originals again.** Check capacity first; select New captures only if the old archive is already verified. A local receipt does not prove remote availability today.
5. Tap the bottom Photos status for options, queue counts, **Back Up Now** or **Disconnect**. Cellular uploads default off. Photos and Live Photo motion are stored as separate original resources, not rendered edits or reconstructed albums. Deletion is not mirrored. The legacy Files-folder uploader still requires the foreground and retains its 100 MiB limit. Native enrollment disables legacy album uploads for that account.

## Background behavior and security

The native queue uses PhotoKit, BGProcessingTask and file-backed background URLSession uploads. iOS chooses processing times. Transfers can continue while locked; the app cannot guarantee an immediate scan. Open the app after force-quitting. Unlock once after reboot. Keep enough free space for one encrypted original plus temporary working space. An interrupted preparation may restart; published uploads resume using server part receipts. PhotoKit may need iCloud access to retrieve optimized originals. Locally available originals do not use iCloud as a relay.

The account master key and revocable device token are stored in this phone's Keychain with `AfterFirstUnlockThisDeviceOnly` protection. This allows unattended encryption after locking and is a deliberate tradeoff versus requiring a password on every run. Web logout does not disconnect native backup. Disconnect in Photos settings, then verify revocation in Account → Devices, especially if offline. Disconnecting during a transfer can leave a server staging session until it expires.

## Build and test

From the repository root on a Mac with Swift, the iPhoneOS SDK and Node 20+:

```sh
node ios/backup.test.cjs
node ios/seal.test.cjs
node ios/native.test.cjs
(cd ios && bash build.sh)
```

Set `IOS_SDK` to an installed iPhoneOS SDK directory when it is not selected through Xcode. On the server, `venv/bin/python -B ios/test_backup_scope.py -v` exercises the API using in-memory SQLite, temporary storage and stubbed external services. It does not test live replication.

## Physical-device acceptance check

Before relying on background backup, test with disposable originals. Take a photo, a Live Photo, and a video larger than 100 MiB. Use Back Up Now, interrupt Wi-Fi and restore it, then lock the phone. Verify each resource appears exactly once, download and decrypt the originals and compare their bytes with the unmodified exports. Check replica health separately on the storage nodes. Take another photo without reopening One Storage, leave the phone locked on power and Wi-Fi, and confirm a later system-scheduled upload. Test cellular only if enabled. Confirm that disconnect prevents future uploads. Do not delete originals on the strength of queue counts alone.
