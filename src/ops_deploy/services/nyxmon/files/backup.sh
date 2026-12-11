# nyxmon_backup's stop/copy/start block. The caller prepends the settings
# (see lifecycle.py) and runs this with bash.
start_services() {
    local unit failed=0
    for unit in ${resume_units[@]+"${resume_units[@]}"}; do
        systemctl start "$unit" || failed=1
    done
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
# Share the mutating restore's host-wide lock through the EXIT trap.
lock=${NYXMON_RESTORE_LOCK:-/run/nyxmon-restore.lock}
(umask 077 && : >>"$lock")
chmod 0600 "$lock"
exec 9>>"$lock"
if ! flock -n 9; then
    echo "Could not acquire the Nyxmon backup/restore lock: $lock" >&2
    exit 1
fi
if [ "$RECORD" = 1 ]; then require_new_snapshot "$ROOT" "${DIR##*/}"; fi
ensure_dir root root 0700 "$ROOT"
restrict_archives "$ROOT" 0600
# Claim the snapshot directory atomically: a second run with the same
# timestamp stops here instead of writing into this run's snapshot.
mkdir -m 0700 "$DIR"
ensure_dir root root 0700 "$DIR"
for sub in database media static cache logs config systemd traefik; do ensure_dir root root 0700 "$DIR/$sub"; done

if [ "$STOP" = 1 ]; then
    systemctl daemon-reload
    active_units=()
    for unit in "${STOP_ORDER[@]}"; do
        state=$(systemctl show -p ActiveState --value "$unit")
        case "$state" in
            active|activating|reloading) active_units+=("$unit") ;;
            inactive|failed) ;;
            *) echo "Cannot back up while $unit is in state '$state'." >&2; exit 1 ;;
        esac
    done
    resume_units=()
    trap start_services EXIT
    for unit in ${active_units[@]+"${active_units[@]}"}; do
        # A failed stop may still have taken effect. Restore that unit too.
        if ! systemctl stop "$unit"; then
            if [ "$(systemctl show -p ActiveState --value "$unit")" != active ]; then
                resume_units=("$unit" ${resume_units[@]+"${resume_units[@]}"})
            fi
            exit 1
        fi
        resume_units=("$unit" ${resume_units[@]+"${resume_units[@]}"})
    done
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
