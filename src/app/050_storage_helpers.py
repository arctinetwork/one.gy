# AUDIT FIX (upload/download integrity): errnos that mean "this object cannot be
# fsynced on this platform/filesystem", as opposed to "the write FAILED". Only
# these may be tolerated -- anything else (EIO, ENOSPC, EDQUOT, ENODEV, ...) is a
# real durability failure the caller must see. Directory fsync is additionally
# allowed to fail with EACCES/EPERM/EISDIR/EBADF because several filesystems and
# container runtimes reject O_RDONLY fsync on directories outright.
import errno as _errno_fsync
_FSYNC_BENIGN_FILE_ERRNOS = frozenset(
    e for e in (
        _errno_fsync.EINVAL,
        getattr(_errno_fsync, 'ENOTSUP', None),
        getattr(_errno_fsync, 'EOPNOTSUPP', None),
        getattr(_errno_fsync, 'ENOSYS', None),
    ) if e is not None
)
_FSYNC_BENIGN_DIR_ERRNOS = _FSYNC_BENIGN_FILE_ERRNOS | frozenset(
    e for e in (
        _errno_fsync.EACCES,
        _errno_fsync.EPERM,
        _errno_fsync.EISDIR,
        _errno_fsync.EBADF,
    ) if e is not None
)


def _fsync_path(path, kind='file'):
    """fsync a file or directory, propagating REAL I/O failures.

    Raises OSError when the flush genuinely failed, so the caller can fail the
    write instead of acknowledging bytes that never reached stable storage."""
    benign = _FSYNC_BENIGN_DIR_ERRNOS if kind == 'dir' else _FSYNC_BENIGN_FILE_ERRNOS
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError as e:
        if e.errno in benign:
            print(f'[WARNING] Could not open {kind} {path} for fsync (errno {e.errno}); treating as unsupported')
            return
        print(f'[ERROR] Cannot open {kind} {path} to flush it to stable storage: {e}')
        raise
    try:
        os.fsync(fd)
    except OSError as e:
        if e.errno in benign:
            print(f'[WARNING] fsync unsupported for {kind} {path} (errno {e.errno}); continuing')
            return
        print(f'[ERROR] fsync FAILED for {kind} {path}: {e} -- the write is NOT durable')
        raise
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _sha256_file(path):
    """Compute SHA-256 hex digest of a file in 64MB chunks (memory-safe).
    Module-level helper used by storage backends and the replication manager."""
    import hashlib as _hashlib
    h = _hashlib.sha256()
    with open(path, 'rb') as f:
        while True:
            chunk = f.read(64 * 1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _unique_download_tmp_path(final_path):
    """AUDIT FIX (finding 12): unique staging sibling for downloads.

    The old deterministic names (`<path>.sftp_tmp` / `<path>.s3_tmp`) let two
    concurrent downloads of the SAME final path interleave on one shared temp
    file: whichever os.replace() ran first published a mixture of both
    streams, and the second writer's rename then failed or published garbage.
    A pid+random middle keeps every writer's staging file private while the
    '.tmp' suffix preserves internal-artifact recognition (never replicated)
    and the temp-sweep reaping."""
    return f'{final_path}.{os.getpid()}.{uuid.uuid4().hex}.tmp'


# AUDIT FIX (health-probe artifact): '.health_probe' is the object
# _S3Backend.health_check() writes and then deletes as its tier-3 reachability
# probe. If that delete throws (throttle, transient 5xx) the key persists.
# Because it was not recognised as an internal artifact, NO cleanup path removed
# it on a non-versioned node, while a B2 node classified the very same key as an
# `orphan_key` and purged it -- inconsistent handling of an object we ourselves
# created. Recognising it here makes every backend treat it as an internal
# artifact: refuse to replicate it, and purge it during remote cleanup.
# AUDIT FIX (S7): '.preserved' marks the last copy kept after a failed put_move;
# being an artifact keeps it out of replication and orphan cleanup, and the temp
# sweeps never delete it.
_INTERNAL_STORAGE_ARTIFACT_PREFIXES = ('.cache_', '.remote_', 'repl_', '.health_probe', '.s3_verify_', '.scrub_dv_')
_INTERNAL_STORAGE_ARTIFACT_SUFFIXES = ('.sftp_tmp', '.s3_tmp', '.tmp', '.new', '.committed', '.meta',
                                       '.health_probe', '.preserved')
_PRESERVED_PAYLOAD_SUFFIX = '.preserved'

# AUDIT FIX C2/M1/L3: Strict object-id and category validators used throughout
# the storage layer to defend against path traversal in remote keys, SSH shell
# argument injection, and arbitrary local file overwrites via _LocalBackend.
_VALID_STORAGE_CATEGORIES = frozenset(('files', 'notes', 'thumbnails'))
import re as _re_storage_validate
# Allowed file_id chars: hex/uuid + dot/dash/underscore + colon (used as
# `<file_id>:<thumb_type>` for pending replicas). No slashes, no `..`, no
# whitespace, no shell metacharacters.
_VALID_STORAGE_FILE_ID = _re_storage_validate.compile(r'^[A-Za-z0-9._\-:]{1,128}$')


def _validate_storage_category(category):
    if category not in _VALID_STORAGE_CATEGORIES:
        raise ValueError(f'INVALID STORAGE CATEGORY: {category!r}')


def _validate_storage_file_id(file_id):
    """Strict whitelist validation for any object identifier passed to a
    storage backend. Rejects path traversal, slashes, and shell metacharacters.
    Empty/None is rejected. Length is bounded.
    """
    if file_id is None:
        raise ValueError('STORAGE FILE_ID IS REQUIRED')
    sval = str(file_id)
    if '..' in sval or '\x00' in sval:
        raise ValueError(f'UNSAFE STORAGE FILE_ID: {sval!r}')
    if not _VALID_STORAGE_FILE_ID.match(sval):
        raise ValueError(f'INVALID STORAGE FILE_ID: {sval!r}')


def _validate_storage_args(category, file_id):
    _validate_storage_category(category)
    _validate_storage_file_id(file_id)


def _storage_cleanup_id_valid(file_id):
    try:
        _validate_storage_file_id(file_id)
    except ValueError:
        return False
    return True


# AUDIT FIX H1: SSRF defense. Admin-configured storage node hostnames and S3
# endpoint_urls would otherwise allow the server to issue arbitrary outbound
# connections to internal/metadata services. Cloud-metadata endpoints are always
# rejected. Loopback/link-local/private-range targets are ALLOWED by default
# (STORAGE_NODE_ALLOW_PRIVATE_HOSTS defaults to true for LAN nodes); set it to
# false to reject them.
STORAGE_NODE_ALLOW_PRIVATE_HOSTS = os.environ.get(
    'STORAGE_NODE_ALLOW_PRIVATE_HOSTS', 'true'
).strip().lower() in ('1', 'true', 'yes')

# AUDIT FIX F-5 (5th audit): optional strict SSH host-key checking. By default
# (false) an SSH node with no pinned host key is trusted on first connection
# (trust-on-first-use) and the discovered key is pinned afterwards — preserving
# existing behaviour. When STORAGE_SSH_STRICT_HOST_KEY=true, a connection to an
# SSH node that has NO pinned host_key / host_key_sha256 is refused, closing the
# first-connect MITM window for high-security deployments. Operators must pin the
# key at add time (test_connection discovers + pins it) before strict applies.
STORAGE_SSH_STRICT_HOST_KEY = os.environ.get(
    'STORAGE_SSH_STRICT_HOST_KEY', 'false'
).strip().lower() in ('1', 'true', 'yes')

# AUDIT FIX (finding 15): plaintext HTTP S3 endpoints used to be accepted by
# DEFAULT whenever STORAGE_NODE_ALLOW_PRIVATE_HOSTS was true (its default) —
# credentials and payloads then crossed the network unencrypted. Transport
# security is now gated by its OWN explicit opt-in, independent of the private
# host allowlist: set STORAGE_S3_ALLOW_HTTP=true to intentionally allow an
# unencrypted endpoint (the typical local MinIO deployment). https:// remains
# allowed regardless, and STORAGE_NODE_ALLOW_PRIVATE_HOSTS continues to
# control only WHO the node may connect to, not WHETHER it is encrypted.
STORAGE_S3_ALLOW_HTTP = os.environ.get(
    'STORAGE_S3_ALLOW_HTTP', 'false'
).strip().lower() in ('1', 'true', 'yes')


def _s3_endpoint_scheme_error(endpoint_url):
    """Return an error string when the S3 endpoint URL must be rejected,
    else None. Enforced at node create/update AND in _S3Backend.__init__ so a
    pre-existing http:// config row cannot silently keep running unencrypted."""
    value = str(endpoint_url or '').strip()
    if not value:
        return None
    if not (value.startswith('https://') or value.startswith('http://')):
        return 'S3 ENDPOINT_URL MUST INCLUDE A SCHEME'
    if value.startswith('http://') and not STORAGE_S3_ALLOW_HTTP:
        return ('PLAINTEXT HTTP S3 ENDPOINT REJECTED: set STORAGE_S3_ALLOW_HTTP=true '
                'to explicitly allow unencrypted S3 endpoints (e.g. a local MinIO instance)')
    return None


def _validate_local_node_addition(existing_local_count, config):
    """AUDIT FIX (finding 1): fail-safe validation for adding a 'local' node.

    _create_backend() binds every 'local' row to the SAME canonical local
    backend, so an additional local node would claim replicas that share one
    disk (false replica verification, unsafe node-removal decisions). Reject
    the addition outright; also reject a config 'path' that differs from the
    real upload folder, because such a path is silently IGNORED and would
    mislead the operator into believing writes land elsewhere."""
    if existing_local_count > 0:
        return ('ADDITIONAL LOCAL STORAGE NODE REJECTED: a second local node would alias the '
                'same primary disk and report false replicas. Add an SSH or S3 node instead')
    path = str((config or {}).get('path') or '').strip()
    if path:
        return ('LOCAL NODE CONFIG PATH IS NOT SUPPORTED: the local node always stores in the '
                'server upload directory; remove the "path" setting or add an SSH/S3 node for '
                'a separate storage location')
    return None


import ipaddress as _ipaddress_ssrf
# Cloud-metadata endpoints route to the hypervisor, not the network, so even
# the opt-in private allowlist never unlocks them (100.100.100.200 is
# Alibaba Cloud's, inside the CGNAT range).
_STORAGE_METADATA_IPS = frozenset(('169.254.169.254', 'fd00:ec2::254', '100.100.100.200'))
# Shared address space (RFC 6598): ipaddress classifies it as neither private
# nor global, so it needs its own check.
_STORAGE_CGNAT_NETWORK = _ipaddress_ssrf.ip_network('100.64.0.0/10')


def _storage_node_ip_rejection(ip):
    """Return why `ip` may not be a storage-node connect target, else None."""
    if getattr(ip, 'ipv4_mapped', None):
        ip = ip.ipv4_mapped  # ::ffff:127.0.0.1 is 127.0.0.1
    if str(ip) in _STORAGE_METADATA_IPS:
        return f'CLOUD METADATA ENDPOINT ({ip})'
    if ip.is_loopback or ip.is_multicast or ip.is_unspecified or ip.is_link_local:
        return f'LOOPBACK/MULTICAST/LINK-LOCAL ADDRESS ({ip})'
    if ((ip.is_private or ip.is_reserved or (ip.version == 4 and ip in _STORAGE_CGNAT_NETWORK))
            and not STORAGE_NODE_ALLOW_PRIVATE_HOSTS):
        return (f'PRIVATE/RESERVED ADDRESS ({ip}): set '
                'STORAGE_NODE_ALLOW_PRIVATE_HOSTS=true to opt in for LAN deployments')
    return None


def _resolve_storage_node_host(host_or_url):
    """Resolve a storage node hostname or URL. Returns (ip_strings, reason):
    reason is non-empty when the target is rejected; otherwise every returned
    address passed _storage_node_ip_rejection()."""
    from urllib.parse import urlparse as _urlparse_ssrf
    if not host_or_url:
        return [], 'EMPTY HOSTNAME'
    value = str(host_or_url).strip()
    if not value:
        return [], 'EMPTY HOSTNAME'
    # If a full URL was supplied (S3 endpoint_url), parse host out of it.
    if '://' in value:
        try:
            parsed = _urlparse_ssrf(value)
        except Exception:
            return [], 'MALFORMED URL'
        host = parsed.hostname
    else:
        host = value
    if not host:
        return [], 'EMPTY HOSTNAME'
    host = host.strip().lower()
    if host in ('localhost', 'localhost.localdomain'):
        return [], 'LOOPBACK HOSTNAME NOT ALLOWED'
    # If it's an IP literal, run it through ipaddress to classify.
    try:
        ip = _ipaddress_ssrf.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        reason = _storage_node_ip_rejection(ip)
        if reason:
            return [], f'NOT ALLOWED: {reason}'
        return [str(ip)], None
    # Hostname: resolve to detect metadata/loopback targets that are merely
    # disguised by a DNS name. Use getaddrinfo to also catch IPv6.
    try:
        import socket as _socket_ssrf
        infos = _socket_ssrf.getaddrinfo(host, None, type=_socket_ssrf.SOCK_STREAM)
    except Exception:
        return [], 'HOSTNAME COULD NOT BE RESOLVED'
    addresses = []
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        ip_str = sockaddr[0]
        if ip_str in addresses:
            continue
        try:
            ip = _ipaddress_ssrf.ip_address(ip_str.split('%', 1)[0])
        except ValueError:
            return [], f'HOSTNAME RESOLVES TO AN UNPARSEABLE ADDRESS ({ip_str})'
        reason = _storage_node_ip_rejection(ip)
        if reason:
            return [], f'HOSTNAME RESOLVES TO {reason}'
        addresses.append(ip_str)
    if not addresses:
        return [], 'HOSTNAME COULD NOT BE RESOLVED'
    return addresses, None


def _validate_storage_node_host(host_or_url):
    """Validate that the given hostname or URL does not target a
    metadata/internal endpoint. Returns (ok, reason). If reason is non-empty,
    the host was rejected; ok is False in that case.

    By default we ALLOW RFC1918 private targets because the typical ONE.GY
    deployment replicates between hosts on the same LAN; this behaviour is
    controlled by STORAGE_NODE_ALLOW_PRIVATE_HOSTS. Cloud-metadata endpoints
    (169.254.169.254 in particular) and obviously-unsafe targets (loopback,
    multicast, link-local) are always rejected unless the operator has flipped
    the explicit env override.
    """
    _addresses, reason = _resolve_storage_node_host(host_or_url)
    if reason:
        return False, reason
    return True, None


def _connect_storage_node_socket(hostname, port, timeout):
    """Open a TCP connection to a storage node, re-validating the target at
    connect time: the name is resolved here and only a validated address is
    dialled, so a DNS answer that changed since the node was saved
    (rebinding) cannot redirect the connection to an internal service."""
    import socket as _socket_ssrf
    addresses, reason = _resolve_storage_node_host(hostname)
    if reason:
        raise ValueError(f'STORAGE NODE HOST {hostname} REJECTED: {reason}')
    last_error = None
    for address in addresses:
        try:
            return _socket_ssrf.create_connection((address, port), timeout=timeout)
        except OSError as e:
            last_error = e
    raise last_error


# ── Remote backup policy ─────────────────────────────────────────────────────
# Files uploaded without an account and files whose original size is above the
# limit are kept on local disk only: neither the payload nor its thumbnails are
# written to a remote node. The one rule lives here, as a row check
# (_remote_backup_exclusion) and as the equivalent SQL (_remote_backup_clause);
# every replication, requeue, purge and status path asks one of the two.
# Remote copies made before a file became local-only are never deleted by it and
# stay usable for recovery until the file itself is deleted or rewritten.
_REMOTE_BACKUP_SETTING = 'remote_backup_max_gb'
_REMOTE_BACKUP_MAX_GB = 5.0  # hard ceiling: the setting can only lower it


class _RemoteBackupIneligible(Exception):
    """A remote write was refused by the remote backup policy."""


def _remote_backup_max_bytes(fresh=False):
    """Largest original file size that gets remote copies; 0 = none do.

    An unreadable or invalid setting yields 0 (fail safe). fresh=True bypasses
    the settings cache and lets a DB error propagate, for the replication cycle."""
    if fresh:
        raw = db.session.query(AppSetting.value).filter(AppSetting.key == _REMOTE_BACKUP_SETTING).scalar()
    else:
        raw = _get_raw_setting(_REMOTE_BACKUP_SETTING)
        if raw is _DB_ERROR_SENTINEL:
            return 0
    if raw is None:
        raw = _SETTING_DEFAULTS.get(_REMOTE_BACKUP_SETTING, _REMOTE_BACKUP_MAX_GB)
    try:
        limit_gb = float(raw)
    except (TypeError, ValueError):
        return 0
    if not 0 < limit_gb < float('inf'):  # also NaN
        return 0
    return int(min(limit_gb, _REMOTE_BACKUP_MAX_GB) * 1024 ** 3)


def _e2ee_container_size(plain_size):
    """Stored bytes of the E2EE container the clients build for plain_size bytes.
    No valid container this large holds more: chunks are capped at 64 MiB."""
    chunks = max(1, -(-plain_size // _E2EE_MAX_PLAINTEXT_CHUNK))
    return _E2EE_HEADER_SIZE + chunks * (4 + _E2EE_GCM_TAG_SIZE) + plain_size


def _remote_backup_exclusion(file, max_bytes=None, live_owners=None):
    """Why file gets no remote copies ('guest', 'size', 'unavailable'), or None
    when it does. 'unavailable' covers an unknown row or size, and backups being
    switched off. A previous version (no owner of its own) follows its live
    file's owner; live_owners is a preloaded {live id: owner id} for batches."""
    if file is None:
        return 'unavailable'
    owner_id = file.registered_user_id
    if file.version_of_id:
        if live_owners is None:
            live_owners = dict(db.session.query(File.id, File.registered_user_id).filter(
                File.id == file.version_of_id).all())
        if file.version_of_id not in live_owners:
            return 'unavailable'
        owner_id = live_owners[file.version_of_id]
    if owner_id is None:
        return 'guest'
    if max_bytes is None:
        max_bytes = _remote_backup_max_bytes()
    if max_bytes <= 0 or file.size is None or file.size < 0:
        return 'unavailable'
    if file.is_e2e_encrypted:
        # File.size is the stored container here, as is disk_size.
        too_large = max(file.size, file.disk_size or 0) > _e2ee_container_size(max_bytes)
    else:
        too_large = file.size > max_bytes
    return 'size' if too_large else None


def _remote_backup_clause(max_bytes=None):
    """SQL twin of "_remote_backup_exclusion(file) is None" over File rows.
    Never NULL, so it can be negated with == 0."""
    if max_bytes is None:
        max_bytes = _remote_backup_max_bytes()
    if max_bytes <= 0:
        return db.literal(0)
    container_max = _e2ee_container_size(max_bytes)
    live = db.aliased(File)
    owned = db.or_(
        db.and_(db.func.coalesce(File.version_of_id, '') == '', File.registered_user_id.isnot(None)),
        db.session.query(live.id).filter(
            live.id == File.version_of_id, live.registered_user_id.isnot(None),
        ).correlate(File).exists(),
    )
    fits = db.or_(
        db.and_(File.is_e2e_encrypted == True, File.size <= container_max,
                db.func.coalesce(File.disk_size, 0) <= container_max),
        db.and_(db.func.coalesce(File.is_e2e_encrypted, False) == False, File.size <= max_bytes),
    )
    return db.case((db.and_(File.size >= 0, owned, fits), 1), else_=0)


def _file_backup_statuses(files):
    """{file.id: status} for File rows, in a fixed number of queries per 500.

    guest        uploaded without an account, local only by policy
    size         above the remote backup size limit, local only by policy
    pending      waiting for (the verification of) its first remote copy
    backed_up    a remote node holds the current content, confirmed by hash
    failed       every remote node failed to take it (retried automatically)
    unavailable  backups are off, no remote node is enabled, or state unknown

    guest/size win over a copy left on a remote node from before the policy
    applied, because that copy is no longer maintained."""
    files = [f for f in files if f is not None]
    statuses = {}
    try:
        max_bytes = _remote_backup_max_bytes()
        eligible = []
        for chunk in _in_chunks(files):
            live_ids = {f.version_of_id for f in chunk if f.version_of_id}
            live_owners = dict(db.session.query(File.id, File.registered_user_id).filter(
                File.id.in_(live_ids)).all()) if live_ids else {}
            for f in chunk:
                reason = _remote_backup_exclusion(f, max_bytes, live_owners)
                if reason:
                    statuses[f.id] = reason
                else:
                    eligible.append(f)
        if not eligible:
            return statuses
        node_ids = [nid for (nid,) in db.session.query(StorageNode.id).filter(
            StorageNode.node_type != 'local', StorageNode.is_enabled == True,
            db.or_(StorageNode.status.is_(None), StorageNode.status != 'draining'),
        ).all()]
        if not node_ids:
            statuses.update((f.id, 'unavailable') for f in eligible)
            return statuses
        for chunk in _in_chunks(eligible):
            replicas = {}
            for row in db.session.query(
                FileReplica.file_id, FileReplica.status, FileReplica.checksum,
                FileReplica.checksum_verified, FileReplica.size_bytes,
            ).filter(FileReplica.file_id.in_([f.id for f in chunk]), FileReplica.node_id.in_(node_ids)).all():
                replicas.setdefault(row.file_id, []).append(row)
            for f in chunk:
                rows = replicas.get(f.id, [])
                if any(r.status == 'synced' and r.checksum_verified is True
                       and r.checksum and r.checksum == f.payload_checksum
                       and (r.size_bytes is None or f.disk_size is None or r.size_bytes == f.disk_size)
                       for r in rows):
                    statuses[f.id] = 'backed_up'
                elif len(rows) >= len(node_ids) and all(r.status in ('error', 'missing') for r in rows):
                    statuses[f.id] = 'failed'
                else:
                    statuses[f.id] = 'pending'
    except Exception as e:
        print(f'[STORAGE] Failed to read file backup status: {e}')
        for f in files:
            statuses.setdefault(f.id, 'unavailable')
    return statuses


def _file_backup_status(file):
    """Backup status of one File row; see _file_backup_statuses()."""
    return _file_backup_statuses([file]).get(file.id, 'unavailable') if file is not None else 'unavailable'


# Non-E2EE thumbnails are stored as Fernet tokens so no storage node holds a
# readable preview. Every token of the current format starts with this prefix
# (version byte 0x80 + a 64-bit timestamp below 2**32); anything else is a
# thumbnail written as plain JPEG before encryption was introduced.
_THUMBNAIL_FERNET_PREFIX = b'gAAAAA'


def _decode_stored_thumbnail(stored):
    """Plain JPEG bytes from a stored non-E2EE thumbnail (token or legacy plaintext)."""
    if not stored.startswith(_THUMBNAIL_FERNET_PREFIX):
        return stored
    return fernet.decrypt(stored)


def _is_internal_storage_artifact(file_id):
    """Return True for internal cache/temp/staging object names.
    These names must never be uploaded to remote storage nodes."""
    name = os.path.basename(str(file_id or ''))
    if not name:
        return False
    if any(name.startswith(prefix) for prefix in _INTERNAL_STORAGE_ARTIFACT_PREFIXES):
        return True
    if any(name.endswith(suffix) for suffix in _INTERNAL_STORAGE_ARTIFACT_SUFFIXES):
        return True
    if '.tmp.' in name:
        return True
    return False


def _plan_s3_version_cleanup(entries, expected_file_ids):
    """Plan version-history cleanup for a category on a versioned S3 backend.
    Keeps only the latest live version for expected current objects, purges all
    history for orphan/internal keys, and skips expected keys whose latest entry
    is a delete marker so a later replication cycle can repair them safely."""
    grouped = {}
    for entry in entries:
        file_id = entry.get('file_id')
        if not file_id:
            continue
        grouped.setdefault(file_id, []).append(entry)

    plans = []
    for file_id in sorted(grouped.keys()):
        versions = grouped[file_id]
        flagged_latest = next((item for item in versions if item.get('is_latest')), None)
        latest_entry = flagged_latest or versions[0]
        delete_version_ids = [item.get('version_id') for item in versions if item.get('version_id')]
        plan = {
            'file_id': file_id,
            'key': latest_entry.get('key') or versions[0].get('key'),
            'versions_total': len(versions),
            'latest_is_delete_marker': bool(latest_entry.get('is_delete_marker')),
            'delete_version_ids': [],
            'action': 'noop',
            'reason': 'current_single_version',
        }

        if _is_internal_storage_artifact(file_id):
            plan['action'] = 'purge'
            plan['reason'] = 'internal_artifact'
            plan['delete_version_ids'] = delete_version_ids
        elif file_id not in expected_file_ids:
            plan['action'] = 'purge'
            plan['reason'] = 'orphan_key'
            plan['delete_version_ids'] = delete_version_ids
        elif flagged_latest is None:
            # Without IsLatest the current version is unknown, and pruning every
            # non-latest version would delete it too.
            print(f'[STORAGE] Skipping version cleanup for {file_id}: no version is flagged IsLatest')
            plan['action'] = 'skip'
            plan['reason'] = 'no_latest_version'
        elif latest_entry.get('is_delete_marker'):
            plan['action'] = 'skip'
            plan['reason'] = 'expected_live_delete_marker'
        else:
            stale_version_ids = [
                item.get('version_id')
                for item in versions
                if item.get('version_id') and not item.get('is_latest')
            ]
            if stale_version_ids:
                plan['action'] = 'prune'
                plan['reason'] = 'stale_versions'
                plan['delete_version_ids'] = stale_version_ids

        plans.append(plan)

    return plans


