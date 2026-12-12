# snappymail_backup on the host: optionally stop nginx and PHP-FPM.
# A state check or stop failure aborts before archiving. Once stopping
# begins, try to start every previously running unit even on failure.
# A start failure fails the job after publishing, before retention.
# The caller prepends the settings (see backup_restore.py).
if [ -n "$REQUIRED_MOUNT" ]; then require_mount "$REQUIRED_MOUNT" "$ROOT"; fi

# The role's PHP-FPM service: from the first <PHP_ETC>/<version>/fpm/.../snappymail.conf.
php_service() {
    local pool
    pool=$(find "$PHP_ETC" -type f -name snappymail.conf 2>/dev/null | LC_ALL=C sort | head -n 1 || true)
    if [[ $pool =~ ^$PHP_ETC/([^/]+)/fpm/ ]]; then
        printf 'php%s-fpm' "${BASH_REMATCH[1]}"
    else
        printf php-fpm
    fi
}

restart=()
restart_units() {
    local index unit status failed=0
    for ((index = ${#restart[@]} - 1; index >= 0; index--)); do
        unit=${restart[index]}
        systemctl start "$unit" || {
            status=$?
            echo "snappymail_backup: starting $unit failed" >&2
            # Report the first failure.
            if [ "$failed" -eq 0 ]; then failed=$status; fi
        }
    done
    return "$failed"
}

if [ ! -e "$DATA" ]; then
    echo "SnappyMail data directory not found at $DATA" >&2
    exit 1
fi
ensure_dir "$OWNER" "$GROUP" "$DIR_MODE" "$ROOT"
# Reserve the generation before stopping services. Serialize through pruning
# so another writer cannot rotate the pair while it is being published.
exec 9<"$ROOT"
if ! flock -n 9; then
    echo "SnappyMail backup already running or cannot lock $ROOT" >&2
    exit 1
fi
for leftover in "$ROOT"/.snappymail-backup-??????????; do
    if [ -d "$leftover" ]; then
        echo "Check possible interrupted SnappyMail backup staging directory: $leftover" >&2
    fi
done
for target in "$ARCHIVE" "$ARCHIVE.yml"; do
    if [ -e "$target" ] || [ -L "$target" ]; then
        echo "SnappyMail backup already exists: $target" >&2
        exit 1
    fi
done
restrict_archives "$ROOT" 0600
stage=$(mktemp -d "$ROOT/.snappymail-backup-XXXXXXXXXX")
cleanup() {
    # A second signal must not cut the recovery short.
    trap '' HUP INT TERM
    # Keep the original exit status even if recovery also fails.
    restart_units || true
    # Roll back only our own sidecar if the final link failed.
    if [[ "$stage/manifest" -ef "$ARCHIVE.yml" && ! "$stage/archive" -ef "$ARCHIVE" ]]; then
        rm -f -- "$ARCHIVE.yml"
    fi
    rm -rf -- "$stage"
}
trap cleanup EXIT
if [ "$STOP" = 1 ]; then
    # A stop can affect both services, even when systemctl reports failure.
    # Snapshot both before changing either. is-active also prints states on exit 3.
    active=()
    for unit in nginx "$(php_service)"; do
        status=0
        state=$(systemctl is-active "$unit") || status=$?
        case "$status:$state" in
            [03]:active | [03]:activating | [03]:reloading) active+=("$unit") ;;
            [03]:inactive | [03]:failed) ;;
            *) echo "snappymail_backup: cannot determine state of $unit ($state)" >&2; exit 1 ;;
        esac
    done
    # From here on every exit starts the previously running units again.
    restart=("${active[@]}")
    for unit in "${restart[@]}"; do
        systemctl stop "$unit" || {
            status=$?
            echo "snappymail_backup: stopping $unit failed" >&2
            exit "$status"
        }
    done
fi

if [ "$ZSTD" = 1 ]; then compress=--zstd; else compress=-z; fi
tar -C "$PARENT" "$compress" -cf "$stage/archive" "$BASENAME" || {
    status=$?
    echo "snappymail_backup: creating archive $ARCHIVE failed" >&2
    exit "$status"
}
# Keep recovery armed through an interrupted start, but do not retry an
# ordinary start failure. The archive is complete, so publish it regardless.
start_status=0
restart_units || start_status=$?
restart=()

# Hard links publish complete files without replacing any existing entry.
# Flush first, so a host crash cannot leave a truncated newest archive.
set_attrs "$OWNER" "$GROUP" "$MODE" "$stage/archive"
sync "$stage/archive"
if [ -n "$MANIFEST" ]; then
    printf '%s' "$MANIFEST" >"$stage/manifest"
    set_attrs "$OWNER" "$GROUP" "$MODE" "$stage/manifest"
    sync "$stage/manifest"
    ln -T -- "$stage/manifest" "$ARCHIVE.yml"
fi
ln -T -- "$stage/archive" "$ARCHIVE"
# The new names must be durable before pruning removes an older generation.
sync "$ROOT"
if [ "$start_status" -ne 0 ]; then
    echo "SnappyMail backup created: $ARCHIVE, but a service did not start" >&2
    exit "$start_status"
fi

if [ "$RETAIN" -gt 0 ]; then
    # Match the exact prefix and timestamp, including older manifestless backups.
    digit='[0-9]'
    day=$digit$digit$digit$digit$digit$digit$digit$digit
    time=$digit$digit$digit$digit$digit$digit
    pattern="$PREFIX-${day}T$time.tar"
    find -H "$ROOT" -mindepth 1 -maxdepth 1 -type f \
        \( -name "$pattern.gz" -o -name "$pattern.zst" \) -printf '%T@ %p\n' |
        LC_ALL=C sort -rn | cut -d' ' -f2- | tail -n +"$((RETAIN + 1))" | while read -r old; do
            rm -f -- "$old" "$old.yml"
        done
fi
echo "SnappyMail backup created: $ARCHIVE"
