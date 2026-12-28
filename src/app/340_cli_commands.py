@app.cli.command('db-upgrade')
@with_appcontext
def db_upgrade():
    """Create missing tables, add missing columns, and run one-time data migrations."""
    reason = _startup_maintenance_live_service_reason()
    if reason:
        raise click.ClickException(f'The service looks live ({reason}); stop it before upgrading')
    _run_schema_upgrades()
    _run_post_schema_data_migrations()

def _startup_maintenance_live_service_reason():
    """Why the service looks live (None if it does not). A running worker holds
    the scheduler flock until it exits; a fresh lease heartbeat covers a
    service run from another checkout of the same database."""
    try:
        with open(_SCHEDULER_LOCK_PATH, 'a') as lock_fd:
            fcntl.flock(lock_fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return 'a running worker holds the scheduler lock'
    except OSError as exc:
        return f'cannot verify the scheduler lock: {exc}'
    if not inspect(db.engine).has_table(AppSetting.__tablename__):
        return None  # fresh installation
    row = db.session.query(AppSetting.value).filter_by(key=_SCHEDULER_LEASE_KEY).first()
    db.session.rollback()  # do not hold a read transaction across schema changes
    try:
        heartbeat = float(row.value.rsplit(':', 1)[1]) if row and row.value else 0
    except (IndexError, ValueError):
        heartbeat = 0
    age = time.time() - heartbeat
    if age < SCHEDULER_LEASE_TIMEOUT:
        return f'the scheduler lease heartbeat is {int(age)}s old'
    return None


@app.cli.command('startup-maintenance')
@click.option('--force', is_flag=True, help='Override the live-service check only after verifying all workers have stopped.')
@with_appcontext
def startup_maintenance(force):
    """Run non-schema startup maintenance exactly once before the app starts serving."""
    if not _can_run_startup_maintenance():
        raise click.ClickException(
            f'Schema not initialized yet for {redact_database_uri()} -- run `flask --app app db-upgrade` first'
        )
    # AUDIT FIX E4: run live, this discards in-flight .new rewrites and
    # prepared-download states.
    reason = None if force else _startup_maintenance_live_service_reason()
    if reason:
        raise click.ClickException(f'The service looks live ({reason}); stop it first or pass --force')
    _run_startup_maintenance()

# BUG FIX M1: known FK relations to re-validate after a copy that ran with
# foreign key checks disabled. Includes logical relations that the models do
# not declare as DB-level FOREIGN KEYs (replica tables reference file/note ids
# as plain indexed columns, so MySQL could never enforce them anyway).
_COPY_LOGICAL_RELATIONS = (
    ('file_replica', 'file_id', 'file', 'id'),
    ('note_replica', 'note_id', 'note', 'id'),
    ('thumbnail_replica', 'file_id', 'file', 'id'),
    ('file', 'version_of_id', 'file', 'id'),
    ('note_version', 'note_id', 'note', 'id'),
    ('note_version', 'user_id', 'user', 'id'),
)


def _copy_fk_relations(table_names):
    present = set(table_names)
    relations = {(child, (column,), parent, (key,))
                 for child, column, parent, key in _COPY_LOGICAL_RELATIONS}
    for table in db.metadata.tables.values():
        for fk in table.foreign_key_constraints:
            relations.add((table.name, tuple(e.parent.name for e in fk.elements),
                           fk.referred_table.name, tuple(e.column.name for e in fk.elements)))
    return sorted(r for r in relations if r[0] in present and r[2] in present)


def _validate_copy_foreign_keys(conn, table_names):
    """Detect FK-orphaned rows after a copy ran with FK checks disabled.

    BUG FIX M1: `SET FOREIGN_KEY_CHECKS=0` imports FK-violating rows silently and
    MySQL never re-validates existing rows when checks are re-enabled. LEFT-JOINs
    each known relation and returns `[(relation_label, orphan_count, sample_ids), ...]`;
    an empty list means clean. Read-only -- violations are reported by the caller,
    never repaired here.
    """
    violations = []
    for child_table, columns, parent_table, keys in _copy_fk_relations(table_names):
        child = db.metadata.tables[child_table].alias('c')
        parent = db.metadata.tables[parent_table].alias('p')
        values = [child.c[name] for name in columns]
        match = db.and_(*(col == parent.c[key] for col, key in zip(values, keys)))
        # A partially NULL composite reference does not require a parent.
        missing = db.and_(parent.c[keys[0]].is_(None), *(col.isnot(None) for col in values))
        orphans = db.select(*values).select_from(child.outerjoin(parent, match)).where(missing)
        orphan_count = conn.execute(orphans.with_only_columns(db.func.count())).scalar_one()
        if not orphan_count:
            continue
        sample_ids = [str(row[0] if len(row) == 1 else tuple(row))
                      for row in conn.execute(orphans.distinct().limit(5))]
        violations.append((
            f'{child_table}.{",".join(columns)} -> {parent_table}.{",".join(keys)}',
            orphan_count,
            sample_ids,
        ))
    return violations


def _copy_value_matches(source, target, column, mysql_rounds_seconds):
    if source == target:
        return True
    if mysql_rounds_seconds is None or source is None or target is None:
        return False
    # SQLite stores microseconds and double precision; our MySQL models use
    # DATETIME(0) and single-precision FLOAT. Compare at target precision.
    if isinstance(column.type, db.DateTime) and isinstance(source, datetime):
        if mysql_rounds_seconds and source.microsecond >= 500000:
            source += timedelta(seconds=1)
        return source.replace(microsecond=0) == target
    if isinstance(column.type, db.Float):
        import struct
        return struct.pack('f', source) == struct.pack('f', target)
    return False


def _verify_copy_table(source_conn, target_conn, source, table, chunk_size, mysql_rounds_seconds):
    total = _database_row_count(source_conn, table.name) if source is not None else 0
    existing = _database_row_count(target_conn, table.name)
    if existing != total:
        raise click.ClickException(
            f'Cannot resume {table.name}: source has {total} row(s), target has {existing}.')
    if not total:
        return

    # Look up batches by key, not by row position: collations can differ.
    keys = list(table.primary_key.columns.keys())
    if not keys or set(keys) != set(source.primary_key.columns.keys()):
        raise click.ClickException(f'Cannot verify {table.name}: incompatible primary key')
    columns = [c for c in table.columns if c.name in source.c]
    lookup = table.c[keys[0]] if len(keys) == 1 else db.tuple_(*(table.c[k] for k in keys))
    query = db.select(*(source.c[c.name] for c in columns))
    verified = 0
    # The MySQL text protocol can display FLOAT with fewer digits than
    # stored. Promote to DOUBLE on the server before checking precision.
    projected = [(c + text('0e0')).label(c.name)
                 if mysql_rounds_seconds is not None and isinstance(c.type, db.Float) else c
                 for c in columns]
    for rows in source_conn.execute(query).mappings().partitions(chunk_size):
        expected = {tuple(row[k] for k in keys): row for row in rows}
        ids = [key[0] for key in expected] if len(keys) == 1 else list(expected)
        result = target_conn.execute(db.select(*projected).where(lookup.in_(ids)))
        for row in result.mappings():
            original = expected.pop(tuple(row[k] for k in keys), None)
            if original is None or any(not _copy_value_matches(
                    original[c.name], row[c.name], c, mysql_rounds_seconds) for c in columns):
                raise click.ClickException(f'Data verification FAILED for {table.name}: row mismatch')
            verified += 1
        if expected:
            raise click.ClickException(f'Data verification FAILED for {table.name}: missing rows')
    if verified != total:
        raise click.ClickException(f'Row count verification FAILED for {table.name}')


@app.cli.command('db-copy-from-sqlite')
@click.option('--source-path', default=DEFAULT_SQLITE_DB_PATH, show_default=True, help='Path to the source SQLite database file.')
@click.option('--allow-nonempty', is_flag=True, help='Allow copying into a target database that already has rows.')
@click.option('--chunk-size', default=500, show_default=True, type=int, help='Rows to insert per batch.')
@with_appcontext
def db_copy_from_sqlite(source_path, allow_nonempty, chunk_size):
    """Copy all app tables from a SQLite database into the configured target database.

    --allow-nonempty resumes only tables matching the source by primary key
    and copied column values. Validate every table and relation before commit.
    """
    if chunk_size < 1:
        raise click.ClickException('chunk-size must be at least 1')

    source_path = os.path.abspath(source_path)
    if not os.path.exists(source_path):
        raise click.ClickException(f'Source SQLite database not found: {source_path}')

    source_uri = f'sqlite:///{source_path}'
    target_uri = app.config['SQLALCHEMY_DATABASE_URI']
    if source_uri == target_uri:
        raise click.ClickException('Source SQLite database and target database are the same')

    print(f'[DB] Source SQLite database: {source_path}')
    print(f'[DB] Target database: {redact_database_uri(target_uri)}')

    _run_schema_upgrades()

    source_engine = create_engine(source_uri)
    try:
        with source_engine.connect() as source_conn, db.engine.connect() as target_conn:
            # Keep reflection, counts and data on one SQLite read snapshot.
            source_conn.exec_driver_sql('BEGIN')
            source_metadata = MetaData()
            source_metadata.reflect(bind=source_conn)
            tables = db.metadata.sorted_tables
            table_names = [t.name for t in tables]
            if not allow_nonempty:
                nonempty = [name for name in table_names if _database_row_count(target_conn, name)]
                if nonempty:
                    raise click.ClickException(
                        f'Target database is not empty: {", ".join(nonempty)}. '
                        'Re-run with --allow-nonempty if this is intentional.')

            backend = target_conn.dialect.name
            mysql_rounds_seconds = None
            if backend == 'mysql':
                modes = target_conn.execute(text('SELECT @@SESSION.sql_mode')).scalar_one().split(',')
                mysql_rounds_seconds = ('TIME_ROUND_FRACTIONAL' in modes if target_conn.dialect.is_mariadb
                                        else 'TIME_TRUNCATE_FRACTIONAL' not in modes)
            target_conn.rollback()
            try:
                # One transaction for the data. In particular, never commit a
                # failed batch while restoring session-level FK enforcement.
                with target_conn.begin():
                    if backend == 'mysql':
                        target_conn.execute(text('SET FOREIGN_KEY_CHECKS=0'))
                    elif backend == 'sqlite':
                        target_conn.execute(text('PRAGMA foreign_keys=OFF'))
                    copied_rows = 0
                    for table in tables:
                        source = source_metadata.tables.get(table.name)
                        if source is None:
                            continue
                        if _database_row_count(target_conn, table.name):
                            print(f'[DB] Checking {table.name} for resume')
                            continue
                        columns = [source.c[c.name] for c in table.columns if c.name in source.c]
                        if not columns:
                            raise click.ClickException(f'No matching columns in {table.name}')
                        rows = source_conn.execute(db.select(*columns)).mappings()
                        for batch in rows.partitions(chunk_size):
                            target_conn.execute(table.insert(), [dict(row) for row in batch])
                            copied_rows += len(batch)

                    # Check the final state, including empty tables, even if
                    # a later insert or trigger changed an earlier batch.
                    for table in tables:
                        source = source_metadata.tables.get(table.name)
                        _verify_copy_table(source_conn, target_conn, source, table, chunk_size, mysql_rounds_seconds)

                    violations = _validate_copy_foreign_keys(target_conn, table_names)
                    if violations:
                        details = '; '.join(
                            f'{relation}: {count} orphaned row(s), sample ids={sample}'
                            for relation, count, sample in violations)
                        raise click.ClickException(f'Foreign key orphan validation FAILED: {details}')
                print(f'[DB] Copied {copied_rows} row(s); data and foreign key verification passed')
            finally:
                # The data transaction has ended. Both settings are session
                # scoped; discard the connection if enforcement cannot be reset.
                try:
                    if backend == 'mysql':
                        target_conn.execute(text('SET FOREIGN_KEY_CHECKS=1'))
                    elif backend == 'sqlite':
                        target_conn.execute(text('PRAGMA foreign_keys=ON'))
                except Exception:
                    target_conn.invalidate()
                    raise
    finally:
        source_engine.dispose()
    _run_post_schema_data_migrations()


def _database_url_override_error():
    """Return why destructive CLI work must not run against the configured
    database, or None when it is the one this worktree's .env selects.

    load_dotenv() never overrides an already-exported variable, so a shell
    with another deployment's DATABASE_URL exported silently wins over this
    worktree's .env, pairing this folder's storage with the wrong database.
    Checking `'DATABASE_URL' in os.environ` is not enough: load_dotenv() has
    already copied the .env value into os.environ by now."""
    from dotenv import dotenv_values
    env_path = os.path.join(basedir, '.env')
    file_url = dotenv_values(env_path).get('DATABASE_URL') if os.path.isfile(env_path) else None
    if os.environ.get('DATABASE_URL') != file_url:
        return f'DATABASE_URL FROM THE ENVIRONMENT OVERRIDES {env_path}; UNSET IT'
    return None

@app.cli.command('cleanup')
@with_appcontext
def cleanup():
    override_error = _database_url_override_error()
    if override_error:
        raise click.ClickException(f'REFUSING TO RUN CLEANUP: {override_error}')
    run_lock = _acquire_cleanup_run_lock()
    if run_lock is None:
        raise click.ClickException('CLEANUP IS ALREADY RUNNING (SCHEDULER OR ADMIN); TRY AGAIN LATER')
    try:
        cleanup_expired_files()
        cleanup_orphaned_files()
        cleanup_orphaned_notes()
        cleanup_stale_preps()
        cleanup_stale_progress()
        cleanup_stale_security_state()
        cleanup_remote_staging_files()
        cleanup_temp_dirs()
        cleanup_stale_music_sync()
    finally:
        _release_cleanup_run_lock(run_lock)

@app.cli.command('storage-remote-cleanup')
@click.option('--node-id', 'node_ids', multiple=True, type=int, help='Limit cleanup to one or more remote storage node IDs.')
@click.option('--apply', is_flag=True, help='Actually delete remote temp objects and stale B2 object versions.')
@with_appcontext
def storage_remote_cleanup(node_ids, apply):
    """Dry-run or execute remote storage cleanup for stale temp keys and B2 history."""
    if apply:
        override_error = _database_url_override_error()
        if override_error:
            raise click.ClickException(f'REFUSING TO APPLY REMOTE CLEANUP: {override_error}')
    report = storage.cleanup_remote_storage(node_ids=node_ids, apply=apply)
    mode = 'APPLY' if apply else 'DRY RUN'
    print(f'[STORAGE] Remote cleanup mode: {mode}')
    if not report['nodes']:
        print('[STORAGE] No enabled remote nodes matched the requested scope')
        return

    for node in report['nodes']:
        print(f'[STORAGE] Node {node["node_id"]} ({node["node_name"]}, {node["node_type"]}) mode={node["mode"]} status={node["status"]}')
        for category, category_report in node['categories'].items():
            if node['mode'] == 'b2_versions':
                print(
                    f'[STORAGE]   {category}: keys={category_report["keys_seen"]}, '
                    f'purged={category_report["keys_purged"]}, pruned={category_report["keys_pruned"]}, '
                    f'skipped={category_report["keys_skipped"]}, versions={category_report["versions_deleted"]}'
                )
            else:
                print(
                    f'[STORAGE]   {category}: internal_keys={category_report["artifact_keys_seen"]}, '
                    f'deleted={category_report["artifact_keys_deleted"]}'
                )
            sample_actions = category_report.get('actions', [])[:10]
            for action in sample_actions:
                if node['mode'] == 'b2_versions':
                    print(
                        f'[STORAGE]     {action["action"]}: {category}/{action["file_id"]} '
                        f'({action["reason"]}, versions={len(action.get("delete_version_ids", []))})'
                    )
                else:
                    print(f'[STORAGE]     purge: {category}/{action["file_id"]} ({action["reason"]})')
            hidden_count = max(0, len(category_report.get('actions', [])) - len(sample_actions))
            if hidden_count:
                print(f'[STORAGE]     ... {hidden_count} more action(s) omitted')
        for error in node['errors']:
            print(f'[STORAGE]   ERROR: {error}')

    totals = report['totals']
    print(
        f'[STORAGE] Remote cleanup totals: nodes_seen={totals["nodes_seen"]}, '
        f'nodes_cleaned={totals["nodes_cleaned"]}, keys_with_actions={totals["keys_with_actions"]}, '
        f'versions_deleted={totals["versions_deleted"]}, current_artifacts_deleted={totals["current_artifacts_deleted"]}, '
        f'skipped={totals["skipped"]}, errors={totals["errors"]}'
    )
    if not apply:
        print('[STORAGE] DRY RUN ONLY — re-run with --apply to execute the cleanup')

@app.cli.command('purge')
@with_appcontext
def purge():
    import shutil
    import click

    if os.environ.get('ALLOW_DESTRUCTIVE_PURGE', '').lower() not in ('true', '1', 'yes'):
        raise click.ClickException('REFUSING TO PURGE: SET ALLOW_DESTRUCTIVE_PURGE=true TO CONFIRM THIS DESTRUCTIVE DEV-ONLY OPERATION')
    if not os.path.basename(os.path.abspath(basedir)).lower().endswith('_dev'):
        raise click.ClickException(f'REFUSING TO PURGE OUTSIDE DEV WORKTREE: {basedir}')
    override_error = _database_url_override_error()
    if override_error:
        raise click.ClickException(f'REFUSING TO PURGE: {override_error}')
    _db_url = get_database_url()
    if not ((_db_url.database if _db_url else None) or '').lower().endswith('_dev'):
        raise click.ClickException(f'REFUSING TO PURGE A DATABASE WHOSE NAME DOES NOT END IN _dev: {redact_database_uri()}')

    # AUDIT FIX D12: purge claimed to wipe "database, uploads and thumbnails" but
    # never touched notes/ -- every encrypted note payload survived on local disk
    # AND on every remote storage node after an operation the operator believes
    # erased everything. Remote copies must be removed BEFORE drop_all(), because
    # a PendingRemoteDelete tombstone queued now would itself be dropped with the
    # rest of the schema (and _remote_delete_target_node_ids() reads StorageNode,
    # which would be gone too). So the remote objects are deleted directly here.
    # File payloads and both thumbnail variants get the same treatment.
    _remote_keys = []
    try:
        for file_id, filename in db.session.query(File.id, File.filename).all():
            _remote_keys.append(('files', filename))
            _remote_keys.extend(('thumbnails', f'{file_id}{ext}') for ext in ('.jpg', '.e2e'))
    except Exception as e:
        print(f'[PURGE] Could not enumerate files for remote wipe: {e}')
    try:
        _remote_keys.extend(('notes', row[0]) for row in db.session.query(Note.id).all())
    except Exception as e:
        print(f'[PURGE] Could not enumerate notes for remote wipe: {e}')
    if _remote_keys:
        _remote_backends = [
            (nid, backend) for nid, backend in getattr(storage, '_backends', {}).items()
            if nid != getattr(storage, '_local_node_id', None)
        ]
        _remote_removed = 0
        for category, object_id in _remote_keys:
            for nid, backend in _remote_backends:
                try:
                    backend.delete(category, object_id)
                    _remote_removed += 1
                except Exception as e:
                    print(f'[PURGE] Failed to remove {category}/{object_id} from node {nid}: {e}')
        if _remote_backends:
            print(f'[PURGE] Removed {_remote_removed} remote object(s) (files, thumbnails, notes) across {len(_remote_backends)} node(s)')

    db.session.remove()
    db.engine.dispose()
    if get_database_backend_name() == 'sqlite':
        if os.path.exists(DEFAULT_SQLITE_DB_PATH):
            os.remove(DEFAULT_SQLITE_DB_PATH)
            print(f'[PURGE] Deleted database: {DEFAULT_SQLITE_DB_PATH}')
        else:
            print(f'[PURGE] No database file found at {DEFAULT_SQLITE_DB_PATH}')
        db.create_all()
        print(f'[PURGE] Recreated empty database at {DEFAULT_SQLITE_DB_PATH}')
    else:
        db.drop_all()
        db.create_all()
        print(f'[PURGE] Dropped and recreated all tables on {redact_database_uri()}')

    # --- Wipe uploads directory contents ---
    uploads_dir = app.config['UPLOAD_FOLDER']
    if os.path.exists(uploads_dir):
        removed = 0
        for entry in os.listdir(uploads_dir):
            entry_path = os.path.join(uploads_dir, entry)
            try:
                if os.path.isfile(entry_path) or os.path.islink(entry_path):
                    os.remove(entry_path)
                elif os.path.isdir(entry_path):
                    shutil.rmtree(entry_path)
                removed += 1
            except Exception as e:
                print(f'[PURGE] Error removing {entry_path}: {e}')
        print(f'[PURGE] Cleared {removed} entries from uploads directory')

    # --- Wipe thumbnails directory contents ---
    thumbnails_dir = os.path.join(basedir, 'thumbnails')
    if os.path.exists(thumbnails_dir):
        removed = 0
        for entry in os.listdir(thumbnails_dir):
            entry_path = os.path.join(thumbnails_dir, entry)
            try:
                if os.path.isfile(entry_path) or os.path.islink(entry_path):
                    os.remove(entry_path)
                elif os.path.isdir(entry_path):
                    shutil.rmtree(entry_path)
                removed += 1
            except Exception as e:
                print(f'[PURGE] Error removing {entry_path}: {e}')
        print(f'[PURGE] Cleared {removed} entries from thumbnails directory')

    # --- Wipe notes directory contents (AUDIT FIX D12) ---
    if os.path.exists(NOTES_DIR):
        removed = 0
        for entry in os.listdir(NOTES_DIR):
            entry_path = os.path.join(NOTES_DIR, entry)
            try:
                if os.path.isfile(entry_path) or os.path.islink(entry_path):
                    os.remove(entry_path)
                elif os.path.isdir(entry_path):
                    shutil.rmtree(entry_path)
                removed += 1
            except Exception as e:
                print(f'[PURGE] Error removing {entry_path}: {e}')
        print(f'[PURGE] Cleared {removed} entries from notes directory')

    print(f'[PURGE] Complete purge finished — database, uploads, thumbnails, and notes wiped')
    check_storage()

def cleanup_stale_preps():
    """Reap prepared downloads that can no longer make progress, plus their
    decrypted plaintext temp files.

    AUDIT FIX (upload/download integrity): this used to age states ONLY by
    'created_at' and `continue` past any state where that field was missing or
    unparseable -- exactly the states _update_prep_state() produced after a read
    failure -- so those held a concurrency slot forever and, after
    MAX_CONCURRENT_PREPS such events, every large browser download returned 503
    SERVER BUSY until an operator deleted files by hand. Staleness is now
    measured from the state file's mtime as well (which an active prep refreshes
    on every progress tick), an unclaimed 'ready' state is reaped after a much
    shorter TTL so decrypted plaintext does not sit in the clear for 30 minutes,
    and undatable/ownerless states fail CLOSED. See reap_stale_prep_states()."""
    import glob as _glob
    reaped = reap_stale_prep_states()
    if reaped:
        print(f'[CLEANUP] Cleaned up {reaped} stale download preparations')

    # Clean up orphaned temp files left by crashes during atomic writes.
    # Writes now use unique names ('<prep_id>.<rand>.tmp' plus the legacy
    # '<prep_id>.json.tmp'), so both patterns are swept.
    tmp_cutoff = time.time() - 1800  # 30 minutes
    tmp_count = 0
    _stale_tmp_files = list(_glob.glob(os.path.join(_PREP_STATE_DIR, '*.tmp')))
    for tmp_file in _stale_tmp_files:
        try:
            if os.path.getmtime(tmp_file) < tmp_cutoff:
                os.remove(tmp_file)
                tmp_count += 1
        except OSError:
            pass
    if tmp_count:
        print(f'[CLEANUP] Cleaned up {tmp_count} stale prep .tmp files')

def cleanup_stale_progress():
    """Remove upload progress JSON files older than 30 minutes from this instance's
    _PROGRESS_DIR (<tempdir>/fileshare_progress_<basedir tag>/)."""
    cutoff = time.time() - 1800  # 30 minutes
    count = 0
    try:
        if not os.path.isdir(_PROGRESS_DIR):
            return
        for filename in os.listdir(_PROGRESS_DIR):
            filepath = os.path.join(_PROGRESS_DIR, filename)
            try:
                if os.path.isfile(filepath) and os.path.getmtime(filepath) < cutoff:
                    os.remove(filepath)
                    count += 1
            except OSError:
                pass
    except Exception as e:
        print(f'[CLEANUP] Error cleaning stale progress files: {e}')
    if count:
        print(f'[CLEANUP] Cleaned up {count} stale upload progress files')

_STAGING_FILE_MIN_AGE_MINUTES = 30

def _cache_holds_local_only_file(directory, filename):
    """True for the .cache_ copy of a file the remote backup policy keeps local
    whose canonical payload is gone: it is then the only local copy."""
    if not filename.startswith('.cache_') or directory == NOTES_DIR:
        return False
    disk_id = filename[len('.cache_'):]
    if os.path.exists(os.path.join(directory, disk_id)):
        return False
    file_obj = db.session.get(File, disk_id.rsplit('.', 1)[0])
    return file_obj is not None and _remote_backup_exclusion(file_obj) is not None

def cleanup_remote_staging_files():
    """Remove stale temp cache/staging files from all storage directories.

    storage_cache_ttl_minutes can be set as low as 1 minute, but these files
    back in-flight replication uploads, remote reads and temp writes, so one
    younger than _STAGING_FILE_MIN_AGE_MINUTES or still held open by any
    process is never removed."""
    ttl_minutes = max(_STAGING_FILE_MIN_AGE_MINUTES, get_numeric_setting('storage_cache_ttl_minutes'))
    cutoff = time.time() - (ttl_minutes * 60)
    removed = 0
    for directory in [app.config['UPLOAD_FOLDER'], NOTES_DIR, THUMBNAILS_DIR]:
        try:
            for filename in os.listdir(directory):
                if filename.endswith(_PRESERVED_PAYLOAD_SUFFIX):
                    print(f'[CLEANUP] [WARNING] Preserved payload copy awaiting manual recovery: '
                          f'{os.path.join(directory, filename)}')
                    continue
                if not (
                    filename.startswith('.cache_') or
                    filename.startswith('.remote_') or
                    filename.startswith('.s3_verify_') or
                    filename.startswith('.scrub_dv_') or
                    filename.startswith('repl_') or
                    filename.endswith('.sftp_tmp') or
                    filename.endswith('.s3_tmp') or
                    filename.endswith('.tmp')
                ):
                    continue
                path = os.path.join(directory, filename)
                try:
                    if os.path.isfile(path) and os.path.getmtime(path) < cutoff:
                        if _path_held_open_by_any_process(path):
                            continue
                        if _cache_holds_local_only_file(directory, filename):
                            continue
                        os.remove(path)
                        removed += 1
                except Exception as e:
                    print(f'[CLEANUP] Error removing staging file {path}: {e}')
        except Exception:
            pass
    if removed:
        print(f'[CLEANUP] Cleaned up {removed} stale cache files (TTL={ttl_minutes}m)')

_cache_purge_single_copy_warned = False

def cleanup_local_staged_files():
    """Remove local canonical files that have been fully replicated to verified
    remote nodes and exceed the cache TTL. Only runs in cache mode (no local
    StorageNode configured). Files written to local disk as a staging area are
    cleaned up after they are confirmed synced to at least
    LOCAL_PURGE_MIN_VERIFIED_REMOTE_COPIES verified remote mirrors AND older
    than the TTL."""
    # Only relevant in cache mode (no local node tracked). An uninitialised
    # manager tracks no node either, which must not read as cache mode.
    storage._ensure_local_backend_ready()
    if storage._local_node_id is not None:
        return
    run_lock = storage._acquire_purge_run_lock()
    if run_lock is None:
        return
    try:
        _cleanup_local_staged_files_locked()
    finally:
        _release_scoped_lock(run_lock)


def _cleanup_local_staged_files_locked():
    # A stale backend snapshot is not proof that local placement is off.
    if storage._purge_placement_error():
        return
    local_node_id = storage._canonical_local_node_id()
    enabled_nodes = StorageNode.query.filter(
        StorageNode.is_enabled.is_(True), StorageNode.node_type != 'local').all()
    if not enabled_nodes:
        return
    remote_node_ids = [n.id for n in enabled_nodes]
    remote_node_count = len(remote_node_ids)
    if remote_node_count == 0:
        return
    ttl_minutes = get_numeric_setting('storage_cache_ttl_minutes')
    cutoff = time.time() - (ttl_minutes * 60)
    required_verified_copies = min(storage.LOCAL_PURGE_MIN_VERIFIED_REMOTE_COPIES, remote_node_count)
    # AUDIT FIX M10: REFUSE to purge the last LOCAL copy when there are fewer
    # remote nodes than the redundancy floor, unless an admin explicitly opts in
    # via the allow_single_copy_local_purge setting. Previously the floor was
    # silently capped at remote_node_count (min(...)), so a single-remote-node
    # deployment deleted the only local copy after just ONE remote verification —
    # one subsequent remote failure then meant permanent data loss. Retaining the
    # local staging copy keeps redundancy at the cost of disk until another remote
    # node is added.
    global _cache_purge_single_copy_warned
    if remote_node_count < storage.LOCAL_PURGE_MIN_VERIFIED_REMOTE_COPIES:
        if not get_setting('allow_single_copy_local_purge'):
            if not _cache_purge_single_copy_warned:
                _cache_purge_single_copy_warned = True
                print(f'[CLEANUP] [WARNING] Cache-mode local purge SKIPPED: only '
                      f'{remote_node_count} remote storage node(s) configured but the '
                      f'redundancy floor is {storage.LOCAL_PURGE_MIN_VERIFIED_REMOTE_COPIES} '
                      f'verified copies. Local staging copies are RETAINED to avoid a single '
                      f'point of failure. Add another remote node, or set '
                      f'allow_single_copy_local_purge=true to opt in to single-copy purging.')
            return
        if not _cache_purge_single_copy_warned:
            _cache_purge_single_copy_warned = True
            print(f'[CLEANUP] [WARNING] Cache-mode local purge running with only '
                  f'{remote_node_count} remote node(s) and allow_single_copy_local_purge=true — '
                  f'local copies will be reclaimed leaving {remote_node_count} remote copy(ies) '
                  f'(operator-acknowledged single point of failure).')
    removed_files = 0
    removed_notes = 0
    removed_thumbs = 0
    bytes_freed = 0
    # Clean up staged files
    # (files and thumbnails kept local by the remote backup policy never qualify;
    # the storage manager re-checks that under the rewrite lock)
    all_files = File.query.with_entities(File.id).filter(_remote_backup_clause() == 1).all()
    for (fid,) in all_files:
        filename = f'{fid}.enc'
        if not storage._local_backend.exists('files', filename):
            continue
        try:
            mtime = storage._local_backend.getmtime('files', filename)
            if mtime > cutoff:
                continue
        except Exception:
            continue
        # Require a minimum number of *verified* synced copies, not all nodes
        verified_remote = FileReplica.query.filter(
            FileReplica.file_id == fid,
            FileReplica.node_id.in_(remote_node_ids),
            FileReplica.status == 'synced',
            FileReplica.checksum.isnot(None),
            FileReplica.size_bytes.isnot(None),
        ).count()
        if verified_remote < required_verified_copies:
            continue
        file_obj = db.session.get(File, fid)
        if not file_obj:
            continue
        if not file_obj.payload_checksum:
            print(f'[CLEANUP] Skipping staged file purge for {fid}: no File.payload_checksum')
            continue
        # Recompute local checksum fresh from disk (no legacy DB blob fallback)
        local_path = storage._local_backend.get_path('files', filename)
        try:
            local_checksum = storage._sha256_file(local_path)
            local_size = os.path.getsize(local_path)
        except Exception:
            continue
        if local_checksum != file_obj.payload_checksum:
            print(f'[CLEANUP] Skipping staged file purge for {fid}: local checksum mismatch')
            continue
        # Verify enough remote copies match the local checksum
        matching_node_ids = [r.node_id for r in FileReplica.query.filter(
            FileReplica.file_id == fid,
            FileReplica.node_id.in_(remote_node_ids),
            FileReplica.status == 'synced',
            FileReplica.checksum == local_checksum,
        ).all()]
        if len(matching_node_ids) < required_verified_copies:
            continue
        # AUDIT FIX (live verification before destructive local purge): the DB
        # synced rows + recorded checksums can be stale — a remote object may
        # have silently vanished or been corrupted AFTER its row was marked
        # synced. This is the LAST canonical copy (cache mode has no local
        # StorageNode), so re-verify the matching remote replicas LIVE (re-stat
        # + re-hash) before deleting. If any can't be confirmed right now, keep
        # the local copy and retry next cycle — purge is opportunistic, so a
        # temporarily-unverifiable remote just defers reclaim, never risks the
        # only good copy.
        if not storage._all_remote_nodes_verified('files', fid, matching_node_ids):
            print(f'[CLEANUP] Skipping staged file purge for {fid}: live remote verification failed')
            continue
        size = local_size or 0
        # Same fence as the notes branch: a rewrite (save-content, E2E
        # conversion) may have published a new generation after the remote
        # verification above, and that generation has no remote copy yet.
        file_lock = _acquire_file_rewrite_lock(fid)
        try:
            db.session.rollback()
            fresh_file = db.session.get(File, fid)
            fresh_path = storage._local_backend.get_path('files', filename)
            generation_changed = (
                fresh_file is None
                or fresh_file.payload_checksum != local_checksum
                or not os.path.isfile(fresh_path)
                or os.path.getsize(fresh_path) != local_size
                or storage._sha256_file(fresh_path) != local_checksum
            )
            if generation_changed:
                print(f'[CLEANUP] Skipping staged file purge for {fid}: payload generation changed after remote verification')
                continue
            # AUDIT FIX (C5): re-check under the lock that the verified remotes
            # still exist on enabled, non-draining nodes (remove_node race).
            if not storage._purge_remotes_still_held(required_verified_copies, FileReplica.query.filter(
                    FileReplica.file_id == fid,
                    FileReplica.node_id.in_(matching_node_ids),
                    FileReplica.status == 'synced',
            ), local_checksum, matching_node_ids):
                print(f'[CLEANUP] Skipping staged file purge for {fid}: remote copies changed after verification')
                continue
            if local_node_id is not None:
                FileReplica.query.filter_by(file_id=fid, node_id=local_node_id).delete()
                db.session.commit()
            if not storage._local_backend.delete('files', filename):
                continue
            removed_files += 1
            bytes_freed += size
        except Exception as e:
            db.session.rollback()
            print(f'[CLEANUP] Error removing staged file {filename}: {e}')
        finally:
            _release_file_rewrite_lock(file_lock)
            db.session.rollback()
    # Clean up staged notes
    all_notes = Note.query.with_entities(Note.id).all()
    for (note_id,) in all_notes:
        if not storage._local_backend.exists('notes', note_id):
            continue
        try:
            mtime = storage._local_backend.getmtime('notes', note_id)
            if mtime > cutoff:
                continue
        except Exception:
            continue
        verified_remote = NoteReplica.query.filter(
            NoteReplica.note_id == note_id,
            NoteReplica.node_id.in_(remote_node_ids),
            NoteReplica.status == 'synced',
            NoteReplica.checksum.isnot(None),
        ).count()
        if verified_remote < required_verified_copies:
            continue
        note_obj = db.session.get(Note, note_id)
        if not note_obj:
            continue
        local_path = storage._local_backend.get_path('notes', note_id)
        try:
            local_checksum = storage._sha256_file(local_path)
            local_size = os.path.getsize(local_path)
        except Exception:
            continue
        expected_version = int(note_obj.content_version or 1)
        matching_node_ids = [r.node_id for r in NoteReplica.query.filter(
            NoteReplica.note_id == note_id,
            NoteReplica.node_id.in_(remote_node_ids),
            NoteReplica.status == 'synced',
            NoteReplica.checksum == local_checksum,
            NoteReplica.synced_version == expected_version,
        ).all()]
        if len(matching_node_ids) < required_verified_copies:
            continue
        # AUDIT FIX (live verification before destructive local purge): re-verify
        # the matching remote note replicas LIVE before deleting the last local
        # copy, in case a remote object vanished/corrupted after being marked
        # synced. Defer purge if any can't be confirmed right now.
        if not storage._all_remote_nodes_verified('notes', note_id, matching_node_ids):
            print(f'[CLEANUP] Skipping staged note purge for {note_id}: live remote verification failed')
            continue
        note_lock = _acquire_note_rewrite_lock(note_id)
        try:
            db.session.rollback()
            fresh_note = db.session.get(Note, note_id)
            fresh_path = storage._local_backend.get_path('notes', note_id)
            generation_changed = (
                fresh_note is None
                or int(fresh_note.content_version or 1) != expected_version
                or fresh_note.content_checksum != local_checksum
                or not os.path.isfile(fresh_path)
                or os.path.getsize(fresh_path) != local_size
                or storage._sha256_file(fresh_path) != local_checksum
            )
            if generation_changed:
                print(f'[CLEANUP] Skipping staged note purge for {note_id}: content generation changed after remote verification')
                continue
            if not storage._purge_remotes_still_held(required_verified_copies, NoteReplica.query.filter(
                    NoteReplica.note_id == note_id,
                    NoteReplica.node_id.in_(matching_node_ids),
                    NoteReplica.status == 'synced',
                    NoteReplica.synced_version == expected_version,
                    db.or_(NoteReplica.target_version.is_(None), NoteReplica.target_version.in_((0, expected_version))),
            ), local_checksum, matching_node_ids):
                print(f'[CLEANUP] Skipping staged note purge for {note_id}: remote copies changed after verification')
                continue
            if local_node_id is not None:
                NoteReplica.query.filter_by(note_id=note_id, node_id=local_node_id).delete()
                db.session.commit()
            if not storage._local_backend.delete('notes', note_id):
                continue
            removed_notes += 1
            bytes_freed += local_size
        except Exception as e:
            db.session.rollback()
            print(f'[CLEANUP] Error removing staged note {note_id}: {e}')
        finally:
            _release_note_rewrite_lock(note_lock)
            db.session.rollback()
    # Clean up staged thumbnails
    for (fid,) in all_files:
        for thumb_type, ext in [('jpg', '.jpg'), ('e2e', '.e2e')]:
            thumb_id = f'{fid}{ext}'
            if not storage._local_backend.exists('thumbnails', thumb_id):
                continue
            try:
                mtime = storage._local_backend.getmtime('thumbnails', thumb_id)
                if mtime > cutoff:
                    continue
            except Exception:
                continue
            verified_remote = ThumbnailReplica.query.filter(
                ThumbnailReplica.file_id == fid,
                ThumbnailReplica.thumb_type == thumb_type,
                ThumbnailReplica.node_id.in_(remote_node_ids),
                ThumbnailReplica.status == 'synced',
                ThumbnailReplica.checksum.isnot(None),
            ).count()
            if verified_remote < required_verified_copies:
                continue
            local_path = storage._local_backend.get_path('thumbnails', thumb_id)
            try:
                local_checksum = storage._sha256_file(local_path)
                local_size = os.path.getsize(local_path)
            except Exception:
                continue
            matching_node_ids = [r.node_id for r in ThumbnailReplica.query.filter(
                ThumbnailReplica.file_id == fid,
                ThumbnailReplica.thumb_type == thumb_type,
                ThumbnailReplica.node_id.in_(remote_node_ids),
                ThumbnailReplica.status == 'synced',
                ThumbnailReplica.checksum == local_checksum,
            ).all()]
            if len(matching_node_ids) < required_verified_copies:
                continue
            # AUDIT FIX (live verification before destructive local purge):
            # re-verify the matching remote thumbnail replicas LIVE before
            # deleting the last local copy; defer if any can't be confirmed now.
            if not storage._all_remote_nodes_verified('thumbnails', fid, matching_node_ids, thumb_type=thumb_type):
                print(f'[CLEANUP] Skipping staged thumbnail purge for {thumb_id}: live remote verification failed')
                continue
            size = local_size or 0
            # Same fence as the files branch: a thumbnail published after the
            # remote verification above has no remote copy yet.
            thumb_lock = _acquire_thumbnail_publication_lock(fid, thumb_type)
            try:
                db.session.rollback()
                fresh_path = storage._local_backend.get_path('thumbnails', thumb_id)
                generation_changed = (
                    db.session.get(File, fid) is None
                    or not os.path.isfile(fresh_path)
                    or os.path.getsize(fresh_path) != local_size
                    or storage._sha256_file(fresh_path) != local_checksum
                )
                if generation_changed:
                    print(f'[CLEANUP] Skipping staged thumbnail purge for {thumb_id}: thumbnail changed after remote verification')
                    continue
                if not storage._purge_remotes_still_held(required_verified_copies, ThumbnailReplica.query.filter(
                        ThumbnailReplica.file_id == fid,
                        ThumbnailReplica.thumb_type == thumb_type,
                        ThumbnailReplica.node_id.in_(matching_node_ids),
                        ThumbnailReplica.status == 'synced',
                ), local_checksum, matching_node_ids):
                    print(f'[CLEANUP] Skipping staged thumbnail purge for {thumb_id}: remote copies changed after verification')
                    continue
                if local_node_id is not None:
                    ThumbnailReplica.query.filter_by(file_id=fid, thumb_type=thumb_type, node_id=local_node_id).delete()
                    db.session.commit()
                if not storage._local_backend.delete('thumbnails', thumb_id):
                    continue
                removed_thumbs += 1
                bytes_freed += size
            except Exception as e:
                db.session.rollback()
                print(f'[CLEANUP] Error removing staged thumbnail {thumb_id}: {e}')
            finally:
                _release_thumbnail_publication_lock(thumb_lock)
                db.session.rollback()
    total = removed_files + removed_notes + removed_thumbs
    if total > 0:
        mb_freed = bytes_freed / (1024 * 1024)
        print(f'[CLEANUP] Cleaned up {removed_files} staged files, {removed_notes} notes, {removed_thumbs} thumbnails ({mb_freed:.1f} MB freed, TTL={ttl_minutes}m, required_verified={required_verified_copies})')

# AUDIT FIX D7: legacy (pre-namespacing) working directories still sitting in
# /tmp are matched by an EXACT name shape, not a bare prefix glob. 'upload_' and
# 'api_upload_' are deliberately absent: those directories are created inside
# UPLOAD_FOLDER, never in /tmp, so any /tmp/upload_* match could only ever have
# belonged to an unrelated process.
_LEGACY_WORK_DIR_PATTERNS = [
    re.compile(r'^(?:reencrypt|blank_e2e|edit_e2e|edit)_[0-9a-fA-F-]{36}_[A-Za-z0-9_]+$'),
    re.compile(r'^(?:browse_all_dl|browse_subfolder_dl|browse_zip|browse_dl|folder_download|audio_preview|vidthumb)_[A-Za-z0-9_]+$'),
]

def _is_legacy_work_dir_name(name):
    return any(pattern.match(name) for pattern in _LEGACY_WORK_DIR_PATTERNS)

# Upload staging dirs fall back to UPLOAD_FOLDER when the work-dir root is on
# another filesystem; those are reaped only after a much longer idle window and
# only when no file inside is still held open.
_UPLOAD_FOLDER_WORK_DIR_IDLE_SECONDS = 6 * 3600

def cleanup_temp_dirs():
    """Remove abandoned working directories left by interrupted operations.

    AUDIT FIX D7: a directory is only removed when NOTHING inside it (including
    its liveness marker) has been touched for the whole idle window. The old
    check looked at the directory's own mtime, which does not advance while a
    single large file inside it is being written -- so a long upload or a
    multi-GB ZIP build had its working directory deleted mid-write."""
    idle_seconds = 1800  # 30 minutes with no activity anywhere inside the dir
    cutoff = time.time() - idle_seconds
    removed = 0

    def _maybe_remove(path, cutoff=cutoff, check_open=False):
        nonlocal removed
        try:
            if not os.path.isdir(path):
                return
            last_activity = _work_dir_last_activity(path)
            if last_activity is None:
                # Unreadable => cannot prove it is abandoned => leave it alone.
                print(f'[CLEANUP] [WARNING] Could not determine activity for {path}; leaving it in place')
                return
            if last_activity >= cutoff:
                return
            if check_open and any(
                    _path_held_open_by_any_process(os.path.join(root, name))
                    for root, _dirs, names in os.walk(path) for name in names):
                return
            shutil.rmtree(path)
            removed += 1
            print(f'[CLEANUP] Removed abandoned work dir: {path} (idle {int(time.time() - last_activity)}s)')
        except Exception as e:
            print(f'[CLEANUP] Error removing temp dir {path}: {e}')

    # Namespaced working directories (the only place new ones are created).
    try:
        if os.path.isdir(ONEGY_TEMP_ROOT):
            for name in os.listdir(ONEGY_TEMP_ROOT):
                _maybe_remove(os.path.join(ONEGY_TEMP_ROOT, name))
    except Exception as e:
        print(f'[CLEANUP] Error listing work-dir root {ONEGY_TEMP_ROOT}: {e}')

    # Legacy directories created before the namespacing change.
    try:
        tmp_root = tempfile.gettempdir()
        for name in os.listdir(tmp_root):
            if not _is_legacy_work_dir_name(name):
                continue
            _maybe_remove(os.path.join(tmp_root, name))
    except Exception as e:
        print(f'[CLEANUP] Error listing {tempfile.gettempdir()} for legacy work dirs: {e}')

    upload_folder = app.config['UPLOAD_FOLDER']
    upload_cutoff = time.time() - _UPLOAD_FOLDER_WORK_DIR_IDLE_SECONDS
    try:
        for name in os.listdir(upload_folder):
            if name.startswith(('upload_', 'api_upload_')):
                _maybe_remove(os.path.join(upload_folder, name), cutoff=upload_cutoff, check_open=True)
    except Exception as e:
        print(f'[CLEANUP] Error listing {upload_folder} for upload work dirs: {e}')

    if removed:
        print(f'[CLEANUP] Cleaned up {removed} abandoned work directories')

