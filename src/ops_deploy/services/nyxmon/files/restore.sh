# nyxmon_restore: validate, prepare, restore (rollback on failure), verify,
# and always clean up. The caller prepends the settings (see lifecycle.py).
# The mount check comes before the cleanup trap: a rejected path is never removed.
if [ -n "$REQUIRED_MOUNT" ]; then require_mount "$REQUIRED_MOUNT" "$STAGING_BASE"; fi
# Each invocation gets its own staging directory (created below), so a
# concurrent run never extracts into or removes this one's files.
staging=""
safety=""
unit_safety=""
restore_units=()
# Resolve "/", "." and links: an unresolved spelling could put the sibling
# snapshot inside the site it protects, and ownership repair needs the directory.
SITE=$(realpath "$SITE")
if [ "$SITE" = / ]; then
    echo "Refusing to restore Nyxmon into the filesystem root." >&2
    exit 1
fi

# Only a fully copied snapshot may ever be used as a rollback source.
phase=prepare
digest_timer=nyxmon-warning-digest.timer
digest_service=nyxmon-warning-digest.service
stop_units=()
resume_units=()

# Arrays expand as ${a[@]+"${a[@]}"}: empty arrays are unbound under set -u in bash < 4.4.
stop_writers() {
    # Try every unit, so one failed stop does not leave later writers running.
    local unit state failed=0
    for unit in ${stop_units[@]+"${stop_units[@]}"}; do
        if ! systemctl stop "$unit"; then
            # systemd refuses to stop a unit it cannot load: one the archive
            # introduces and did not install yet, or an invalid definition.
            case "$(systemctl show -p LoadState --value "$unit")" in
                not-found|bad-setting|error|masked)
                    state=$(systemctl show -p ActiveState --value "$unit") || true
                    case "$state" in inactive|failed) continue ;; esac ;;
            esac
            echo "Could not stop $unit" >&2
            failed=1
        fi
    done
    return "$failed"
}

start_services() {
    local unit failed=0
    systemctl daemon-reload || { echo "daemon-reload failed for ${UNITS[*]}; skipping starts." >&2; return 1; }
    for unit in "$@"; do systemctl start "$unit" || failed=1; done
    return "$failed"
}

restore_unit_files() {
    local unit name failed=0
    for unit in ${restore_units[@]+"${restore_units[@]}"}; do
        name=${unit##*/}
        if [ -f "$unit_safety/$name.absent" ]; then
            rm -f "$unit" && continue
        elif [ -f "$unit_safety/$name" ] || [ -L "$unit_safety/$name" ]; then
            rm -f "$unit" && cp -a "$unit_safety/$name" "$unit" && continue
        fi
        echo "Unit rollback failed: $unit" >&2
        failed=1
    done
    return "$failed"
}

recover() {
    echo "Nyxmon restore failed. External logs are outside the safety snapshot." >&2
    if [ "$phase" = restore ]; then
        if ! stop_writers; then
            echo "Could not stop writers for rollback." >&2
            return 1
        elif [ -z "$safety" ]; then
            echo "Safety snapshot disabled; leaving writers stopped." >&2
            return 1
        elif ! rsync -ac --delete "$safety/" "$SITE/"; then
            echo "Site rollback failed; leaving writers stopped." >&2
            return 1
        fi
        restore_unit_files || return 1
        echo "Previous site restored." >&2
    elif [ -n "$safety" ]; then
        echo "Snapshot incomplete; removing $safety before restarting writers." >&2
        if ! rm -rf "$safety" ${unit_safety:+"$unit_safety"}; then
            echo "Could not remove incomplete snapshot at $safety; leaving writers stopped." >&2
            return 1
        fi
    fi
    start_services ${resume_units[@]+"${resume_units[@]}"} || echo "Service restart failed." >&2
}

cleanup() {
    local status=$? unit state
    if [ "$status" != 0 ] && [[ "$phase" = snapshot || "$phase" = restore ]]; then
        recover || true
        if [ "$phase" = restore ] && [ -n "$safety" ]; then echo "Retained safety snapshot: $safety" >&2; fi
        if [ "$phase" = restore ] && [ -n "$unit_safety" ]; then echo "Retained unit files: $unit_safety" >&2; fi
        for unit in ${stop_units[@]+"${stop_units[@]}"}; do
            state=$(systemctl is-active "$unit") || true
            echo "$unit: ${state:-unknown}" >&2
        done
    fi
    if [ -n "$staging" ]; then rm -rf "$staging"; fi
}
trap cleanup EXIT

# -- validate ---------------------------------------------------------------
# Owner unchanged (the role gives none): the connecting user's, root.
ensure_dir root root "$STAGING_MODE" "$STAGING_BASE"
if [ "$ARCHIVE" = latest ]; then
    archive=$(ls -1t "$SEARCH_ROOT"/*.tar.gz | head -n 1)
else
    archive="$SEARCH_ROOT/$ARCHIVE"
fi
if [ ! -e "$archive" ]; then
    echo "Backup archive $archive not found on $HOST_NAME." >&2
    exit 1
fi
staging=$(mktemp -d "$STAGING_BASE/$STAMP.XXXXXX")
chmod "$STAGING_MODE" "$staging"
tar -xzf "$archive" -C "$staging"
content="$staging/$(basename "$archive" .tar.gz)"
metadata=$(cat "$content/metadata.yml")
for field in "${REQUIRED_FIELDS[@]}"; do
    if ! grep -q "^$field:" <<<"$metadata"; then
        echo "Metadata missing required field $field" >&2
        exit 1
    fi
done
if [ "$VALIDATE" = 1 ]; then (cd "$content" && sha256sum --quiet -c manifest.sha256); fi

database="$content/database/$(basename "$DB")"
# The database is required either way; verify_sqlite adds the integrity check.
if [ "$VERIFY_SQLITE" = 1 ]; then
    verify_sqlite_database "$database" "$staging"
else
    require_sqlite_file "$database" "$staging"
fi

# -- prepare ----------------------------------------------------------------
plan_dirs "$content" media
size=$(du -sb "$content" | awk '{print $1}')
if [ "$CHECK_DISK" = 1 ]; then
    free=$(df -B1 --output=avail "$SITE" | tail -1)
    if ! awk -v free="$free" -v size="$size" -v m="$MULTIPLIER" 'BEGIN { exit !(free + 0 > size * m) }'; then
        echo "Insufficient disk space for restore." >&2
        exit 1
    fi
fi
if [ "$DRY_RUN" = 1 ]; then
    echo "Dry run enabled, stopping before changes."
    exit 0
fi
# One mutating restore per host at a time, whatever staging directory each
# uses: a concurrent run's rollback would replay its snapshot over this one.
# The lock lives in root-owned /run (no planted links) and is held until this
# script, including its rollback, has exited. It is root-only: any user who can
# open it could hold the lock and block every restore.
lock=${NYXMON_RESTORE_LOCK:-/run/nyxmon-restore.lock}
(umask 077 && : >>"$lock")
chmod 0600 "$lock"
exec 9>>"$lock"
if ! flock -n 9; then
    echo "Could not acquire the Nyxmon backup/restore lock: $lock" >&2
    exit 1
fi
# An installed digest timer can launch a oneshot writer. Stop the timer
# before the oneshot, and resume the timer (never replay a delivery).
systemctl daemon-reload
was_enabled=$(systemctl is-enabled "$PRIMARY" 2>/dev/null) || true
timer_active=0
for unit in "$digest_timer" "$digest_service" "${STOP_ORDER[@]}"; do
    load=$(systemctl show -p LoadState --value "$unit") || [ "$load" = not-found ]
    if [ "$load" = not-found ] && [[ "$unit" == nyxmon-warning-digest.* ]]; then continue; fi
    stop_units+=("$unit")
    state=$(systemctl show -p ActiveState --value "$unit") || {
        [ "$load" = not-found ] && [ "$state" = inactive ] || exit 1
    }
    case "$state" in
        active|activating|reloading)
            if [ "$unit" != "$digest_service" ]; then resume_units=("$unit" ${resume_units[@]+"${resume_units[@]}"}); fi
            if [ "$unit" = "$digest_timer" ]; then timer_active=1; fi ;;
    esac
done
if [ "$SYSTEM_FILES" = 1 ]; then
    for unit in "${UNITS[@]}"; do
        if [ -e "$content/systemd/${unit##*/}" ]; then
            if [ -e "$unit" ] && [ ! -f "$unit" ] && [ ! -L "$unit" ]; then
                echo "Invalid unit file destination: $unit" >&2
                exit 1
            fi
            restore_units+=("$unit")
        fi
    done
fi
phase=snapshot
stop_writers
if [ "$SAFETY" = 1 ]; then
    # Reserve the name before copying; a retry must never reuse a retained copy.
    mkdir -m 0700 "$SITE.$SAFETY_PREFIX-$STAMP"
    safety="$SITE.$SAFETY_PREFIX-$STAMP"
    if [ "$SAFETY_DELETE" = 1 ]; then rsync -a --delete "$SITE/" "$safety/"; else rsync -a "$SITE/" "$safety/"; fi
    if [ "${restore_units[*]-}" ]; then
        mkdir -m 0700 "$safety.systemd"
        unit_safety="$safety.systemd"
        for unit in "${restore_units[@]}"; do
            if [ -e "$unit" ] || [ -L "$unit" ]; then
                cp -a "$unit" "$unit_safety/${unit##*/}"
            else
                touch "$unit_safety/${unit##*/}.absent"
            fi
        done
    fi
fi

# -- restore ----------------------------------------------------------------
phase=restore
restore() {
    install_sqlite_database "$OWNER" "$GROUP" 0600 "$database" "$DB"
    if [ "$VERIFY_SQLITE" = 1 ]; then verify_sqlite_database "$DB"; fi
    for spec in ${planned_dirs[@]+"${planned_dirs[@]}"}; do
        dest=${spec#*:}
        ensure_dir "$OWNER" "$GROUP" 0755 "$dest"
        rsync -a --checksum --delete "$content/${spec%%:*}/" "$dest/"
        ensure_dir "$OWNER" "$GROUP" 0755 "$dest"
        if [ "$FIX_OWNERSHIP" = 1 ]; then chown_tree "$OWNER" "$GROUP" "$dest"; fi
    done
    ensure_missing_dirs "$OWNER" "$GROUP" 0755
    for spec in "${CONFIGS[@]}"; do
        IFS=: read -r mode name dest <<<"$spec"
        if [ -e "$content/config/$name" ]; then
            copy_file "$OWNER" "$GROUP" "$mode" "$content/config/$name" "$dest"
        fi
    done
    for unit in ${restore_units[@]+"${restore_units[@]}"}; do
        # Replace a linked definition without modifying its external target.
        if [ -L "$unit" ]; then rm -f "$unit"; fi
        copy_file root root 0644 "$content/systemd/${unit##*/}" "$unit"
    done
    start_services "${START_ORDER[@]}"
}
restore

# -- verify -----------------------------------------------------------------
for attempt in 1 2 3 4 5 6; do
    if systemctl start "$PRIMARY"; then break; fi
    [ "$attempt" = 6 ] && exit 1
    sleep 3
done
if [ -e "$MANAGE" ]; then
    (cd "$SITE" && "$SITE/.venv/bin/python" "$MANAGE" check --deploy)
    (cd "$SITE" && "$SITE/.venv/bin/python" "$MANAGE" showmigrations >/dev/null)
fi
if [ "$VERIFY_HTTP" = 1 ]; then
    attempt=0
    while :; do
        code=$(curl -sL --max-time 30 -o /dev/null -w '%{http_code}' "${HEALTH_HEADERS[@]}" "$HEALTH_URL" || true)
        [ "$code" = "$HEALTH_STATUS" ] && break
        attempt=$((attempt + 1))
        if [ "$attempt" -gt "$HEALTH_RETRIES" ]; then
            echo "$HEALTH_URL answered $code, expected $HEALTH_STATUS" >&2
            exit 1
        fi
        sleep "$HEALTH_DELAY"
    done
fi
if [ "$timer_active" = 1 ]; then systemctl start "$digest_timer"; fi
# No implicit reload: systemd has read the definitions already. A failed enable
# can still have created a boot link.
if ! systemctl enable --no-reload "$PRIMARY"; then
    if [ "$was_enabled" != enabled ]; then systemctl disable --no-reload "$PRIMARY" || true; fi
    exit 1
fi
phase=verified
if [ -n "$safety" ] && [ "$CLEANUP_SAFETY" = 1 ]; then rm -rf "$safety" ${unit_safety:+"$unit_safety"}; fi
