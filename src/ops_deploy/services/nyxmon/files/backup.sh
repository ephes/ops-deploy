# nyxmon_backup's stop/copy/start block. The caller prepends the settings
# (see lifecycle.py) and runs this with bash.
start_services() {
    [ "$STOP" = 1 ] || return 0
    # Like the role's loop: every unit is started, then a failure is reported.
    local unit failed=0
    for unit in "${START_ORDER[@]}"; do systemctl daemon-reload && systemctl start "$unit" || failed=1; done
    return "$failed"
}

# sqlite_backup DB COPY: ops-library's SQLite runner semantics (2.53.0).
# `.timeout` waits for a committing writer instead of failing with "database
# is locked"; a failed attempt is retried; the copy counts only when
# `PRAGMA integrity_check` prints exactly `ok`, and a failed copy is removed.
sqlite_backup() {
    local attempt
    for ((attempt = 1; attempt <= SQLITE_ATTEMPTS; attempt++)); do
        if verified_sqlite_backup "$1" "$2" "$SQLITE_TIMEOUT_MS"; then return 0; fi
        echo "nyxmon_backup: SQLite backup attempt $attempt/$SQLITE_ATTEMPTS failed" >&2
        [ "$attempt" -ge "$SQLITE_ATTEMPTS" ] || sleep "$SQLITE_RETRY_DELAY"
    done
    echo "nyxmon_backup: SQLite backup of $1 failed" >&2
    return 1
}

if [ -n "$REQUIRED_MOUNT" ]; then require_mount "$REQUIRED_MOUNT" "$ROOT"; fi
if [ "$RECORD" = 1 ]; then require_new_snapshot "$ROOT" "${DIR##*/}"; fi
ensure_dir root root 0700 "$ROOT"
restrict_archives "$ROOT" 0600
# Claim the snapshot directory atomically: a second run with the same
# timestamp stops here instead of writing into this run's snapshot.
mkdir -m 0700 "$DIR"
ensure_dir root root 0700 "$DIR"
for sub in database media static cache logs config systemd traefik; do ensure_dir root root 0700 "$DIR/$sub"; done

# The role's block/always: the services start again whatever failed.
trap start_services EXIT
if [ "$STOP" = 1 ]; then
    for unit in "${STOP_ORDER[@]}"; do systemctl daemon-reload && systemctl stop "$unit"; done
fi

db_copy="$DIR/database/$(basename "$DB")"
if [ "$SQLITE_BACKUP" != 1 ]; then SQLITE_ATTEMPTS=1; fi
sqlite_backup "$DB" "$db_copy"

delete=()
[ "$DELETE" = 1 ] && delete=(--delete)
for spec in "${DIRS[@]}"; do
    IFS=: read -r include src dest <<<"$spec"
    if [ "$include" = 1 ]; then
        if [ -e "$src" ]; then
            rsync -a ${delete[@]+"${delete[@]}"} "$src/" "$DIR/$dest/"
        else
            # A missing source was never captured as an intentionally empty tree.
            rmdir "$DIR/$dest"
        fi
    fi
done

for spec in "${COPIES[@]}"; do
    IFS=: read -r mode src dest <<<"$spec"
    if [ -e "$src" ]; then copy_file root root "$mode" "$src" "$DIR/$dest"; fi
done
