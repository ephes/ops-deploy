# snappymail_backup on the host: optionally stop nginx and PHP-FPM, archive
# the data directory, start the units this run stopped (or failed to stop)
# again whatever the archive did, then manifest and retention. The caller
# prepends the settings (see backup_restore.py).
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

# Running: active, activating or reloading (Ansible's systemd module counts
# active and activating; a reloading unit is stopped here too).
running() {
    case $(systemctl is-active "$1" || true) in active | activating | reloading) return 0 ;; esac
    return 1
}

restart=()
restart_units() {
    # Reverse stop order (PHP-FPM, then nginx); failures are ignored, as in the role.
    local index
    for ((index = ${#restart[@]} - 1; index >= 0; index--)); do systemctl start "${restart[index]}" || true; done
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
    restart_units
    # Roll back only our own sidecar if the final link failed.
    if [[ "$stage/manifest" -ef "$ARCHIVE.yml" && ! "$stage/archive" -ef "$ARCHIVE" ]]; then
        rm -f -- "$ARCHIVE.yml"
    fi
    rm -rf -- "$stage"
}
trap cleanup EXIT
if [ "$STOP" = 1 ]; then
    for unit in nginx "$(php_service)"; do
        # Restart what this run stopped or failed to stop; units already stopped stay stopped.
        if running "$unit"; then
            restart+=("$unit")
            systemctl stop "$unit" || echo "snappymail_backup: stopping $unit failed (ignored)" >&2
        fi
    done
fi

if [ "$ZSTD" = 1 ]; then compress=--zstd; else compress=-z; fi
tar -C "$PARENT" "$compress" -cf "$stage/archive" "$BASENAME"
restart_units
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
