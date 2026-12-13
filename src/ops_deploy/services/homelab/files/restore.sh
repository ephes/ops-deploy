# homelab_restore on the host: locate, extract and validate the archive, then
# (unless a dry run) stop homelab, keep a pre-restore copy of the site, copy
# the payload back, verify and start homelab. The caller prepends the settings.
if [ -n "$REQUIRED_MOUNT" ]; then require_mount "$REQUIRED_MOUNT" "$STAGING"; fi
# The default base is under /tmp. Walk the base from / downward and create
# missing parts privately: no other user may be able to swap any of them.
# Each part is a real directory (a symlink is refused) owned by root or the
# restore user and writable by others only when sticky; a failed lookup
# counts as unsafe.
uid=$(id -u)
safe_dir() {
    local found
    found=$(find "$1" -prune -type d \( -user 0 -o -user "$uid" \) \
        \( \( ! -perm -0020 ! -perm -0002 \) -o -perm -1000 \) -print) || return 1
    [ -n "$found" ]
}
staging_part=""
if ! safe_dir /; then
    echo "Unsafe homelab restore staging base: $STAGING (at /)" >&2
    exit 1
fi
IFS=/ read -r -a staging_parts <<<"${STAGING#/}"
for part in "${staging_parts[@]}"; do
    staging_part="$staging_part/$part"
    if [ ! -e "$staging_part" ] && [ ! -L "$staging_part" ]; then
        # A concurrent restore may create it first; the check below judges it.
        (umask 077; mkdir -- "$staging_part" 2>/dev/null) || true
    fi
    if ! safe_dir "$staging_part"; then
        echo "Unsafe homelab restore staging base: $STAGING (at $staging_part)" >&2
        exit 1
    fi
done
# The base itself: a real directory of the restore user that no one else can write.
writable_base=$(find "$STAGING" -prune \( -perm -0020 -o -perm -0002 \) -print)
if [ -L "$STAGING" ] || [ ! -O "$STAGING" ] || [ -n "$writable_base" ]; then
    echo "Unsafe homelab restore staging base: $STAGING" >&2
    exit 1
fi
STAGING=$(mktemp -d "$STAGING/run.XXXXXXXX")
partial=""
safety=""
phase=preflight
was_running=0
success=0

cleanup() {
    trap '' HUP INT TERM
    if [ "$phase" = stopping_or_copying ] && [ "$was_running" = 1 ]; then
        if ! systemctl start "$SERVICE"; then
            echo "Failed to start $SERVICE on the unchanged site $SITE; start it manually." >&2
        fi
    fi
    if [ -n "$partial" ] && [ -d "$partial" ]; then
        if ! rmdir -- "$partial" 2>/dev/null; then
            echo "Incomplete pre-restore copy at $partial; do not use it for recovery." >&2
        fi
    fi
    if [ "$CLEANUP" = 1 ]; then rm -rf "$STAGING"; else echo "Restore staging kept at $STAGING" >&2; fi
    if [ "$SAFETY" = 1 ] && [ "$SAFETY_DELETE" = 1 ] && [ -n "$safety" ] && [ "$success" = 1 ]; then rm -rf "$safety"; fi
    if [ -n "$safety" ] && [ -e "$safety" ]; then
        echo "Pre-restore copy of $SITE (database and .env included) kept at $safety." \
            "The restore does not remove it; prune it by hand once the restored Homelab is confirmed." >&2
    fi
}
trap cleanup EXIT
# Without these, bash drops an INT that arrives while a child runs and succeeds.
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

# meta_value KEY: a scalar of the role's one-line `key: "value"` metadata.
meta_value() {
    local value
    value=$(sed -n "s/^$1:[[:space:]]*//p" "$payload/metadata.yml" | head -n 1)
    value=${value%\"}
    printf '%s' "${value#\"}"
}

# The subshell keeps the restore lock (descriptor 9) while it waits for
# Django; Django itself never receives the descriptor. `exit "$?"` after
# runuser keeps bash from replacing the subshell with it.
in_site() {
    (
        cd "$SITE" || exit 1
        runuser -u "$USER_NAME" -- env DJANGO_SETTINGS_MODULE="$SETTINGS" \
            bash -c 'set -a; . "$1"; set +a; shift; exec "$@"' homelab "$ENV_FILE" "$VENV_BIN/python" manage.py "$@" 9>&-
        exit "$?"
    )
}

# -- locate and validate --------------------------------------------------------
chmod "$STAGING_MODE" "$STAGING"
if [ "$ARCHIVE" = latest ]; then
    # The role's find: non-hidden regular *.tar.gz directly in the root, newest by mtime.
    if [ ! -d "$SEARCH_ROOT" ]; then
        echo "No homelab backup archives found under $SEARCH_ROOT" >&2
        exit 1
    fi
    archive=$(find "$SEARCH_ROOT" -mindepth 1 -maxdepth 1 -type f -name '*.tar.gz' ! -name '.*' -printf '%T@ %p\n' |
        sort -n | tail -n 1 | cut -d' ' -f2-)
    if [ -z "$archive" ]; then
        echo "No homelab backup archives found under $SEARCH_ROOT" >&2
        exit 1
    fi
else
    archive="$SEARCH_ROOT/$ARCHIVE"
fi
if [ ! -f "$archive" ] || [ -L "$archive" ]; then
    echo "Restore archive $archive does not exist" >&2
    exit 1
fi
base=$(basename "$archive")
tar -xzf "$archive" -C "$STAGING"
payload="$STAGING/${base%.tar.gz}"
if [ ! -d "$payload" ]; then
    payload=$(find "$STAGING" -mindepth 1 -maxdepth 1 -type d | LC_ALL=C sort | head -n 1)
fi
if [ -z "$payload" ] || [ ! -d "$payload" ] || [ -L "$payload" ]; then
    echo "Archive $base did not contain the expected payload directory" >&2
    exit 1
fi
has() { [ -e "$payload/$1" ]; }
if ! has metadata.yml; then
    echo "Archive $base has no metadata.yml" >&2
    exit 1
fi
slug=$(meta_value slug)
if [ "$slug" != "$SLUG" ]; then
    echo "Archive slug ($slug) does not match expected homelab slug ($SLUG)" >&2
    exit 1
fi
for field in "${REQUIRED_FIELDS[@]}"; do
    if ! grep -q "^$field:" "$payload/metadata.yml"; then
        echo "metadata.yml missing required field '$field'" >&2
        exit 1
    fi
done
archived=$(meta_value ops_library_version)
archived=${archived:-unknown}
if [ "$archived" != "$LIBRARY_VERSION" ]; then
    if [ "$ALLOW_MISMATCH" != 1 ]; then
        echo "Archive was produced with ops-library $archived, but current control host is running" \
            "$LIBRARY_VERSION. Override with homelab_restore_allow_version_mismatch=true to continue." >&2
        exit 1
    fi
    echo "Version mismatch detected (archive=$archived, current=$LIBRARY_VERSION) - continuing" \
        "due to homelab_restore_allow_version_mismatch=true." >&2
fi
if [ "$VALIDATE" = 1 ]; then verify_checksum_manifest "$payload"; fi

database="database/$(basename "$DB")"
if has "$database" || [ -L "$payload/$database" ]; then verify_sqlite_database "$payload/$database" "$STAGING"; fi
yes_no() { if has "$1"; then printf True; else printf False; fi; }
env_planned=False
if has env/.env && [ "$RESTORE_ENV" = 1 ]; then env_planned=True; fi
echo "Archive: $base"
echo "Components -> database=$(yes_no "$database"), env=$env_planned"
plan_dirs "$payload"
echo "Dry-run: $([ "$DRY_RUN" = 1 ] && printf True || printf False)"
if [ "$DRY_RUN" = 1 ]; then
    exit 0
fi

# -- restore --------------------------------------------------------------------
lock_homelab restore
# Reserve this run's pre-restore copy before any service call; never reuse an
# earlier copy with the same timestamp.
if [ "$SAFETY" = 1 ]; then
    snapshot="$SITE.$SAFETY_PREFIX-$STAMP"
    if [ -e "$snapshot" ] || [ -L "$snapshot" ] || ! mkdir -m 0700 -- "$snapshot.incomplete" 2>/dev/null; then
        echo "Cannot reserve $snapshot or $snapshot.incomplete; refusing to overwrite a pre-restore copy" >&2
        exit 1
    fi
    partial="$snapshot.incomplete"
fi
# A changed route is written only while no Traefik transaction holds its lock;
# check that before anything changes, so a held lock never stops homelab.
traefik_changed=0
if has configs/traefik.yml && ! cmp -s "$payload/configs/traefik.yml" "$TRAEFIK"; then
    traefik_changed=1
    if ! "${ROUTE_GUARD[@]}"; then
        echo "A Traefik transaction holds its lock; the restore changes nothing. Retry when it is done." >&2
        exit 1
    fi
fi
# Stop first (and fail if that fails): neither the safety snapshot nor the
# database replacement may run against a live SQLite database.
status=0
state=$(systemctl is-active "$SERVICE") || status=$?
case "$status:$state" in
    0:active|0:reloading|0:refreshing|3:activating) was_running=1 ;;
    3:inactive|3:deactivating|3:failed) ;;
    *) echo "Cannot determine activity of $SERVICE (status=$status, state=$state); restore stopped." >&2; exit 1 ;;
esac
# A stop can take effect even if systemctl fails or is interrupted.
phase=stopping_or_copying
systemctl stop "$SERVICE"
if [ "$SAFETY" = 1 ]; then
    ensure_dir "$USER_NAME" "$GROUP_NAME" "$MEDIA_MODE" "$partial"
    rsync -a "$SITE/" "$partial/"
    # mv would move the copy into a directory that appeared under the final name.
    if [ -e "$snapshot" ] || [ -L "$snapshot" ]; then
        echo "$snapshot appeared during the copy; refusing to use it as the pre-restore copy" >&2
        exit 1
    fi
    mv -- "$partial" "$snapshot"
    safety="$snapshot"
    partial=""
fi

delete=()
[ "$RSYNC_DELETE" = 1 ] && delete=(--delete)
rebuild_static=0
# Directory creation and permission changes are live writes too.
phase=restoring
for spec in ${planned_dirs[@]+"${planned_dirs[@]}"}; do
    name=${spec%%:*}
    dest=${spec#*:}
    mode=0755
    if [ "$name" = media ]; then mode=$MEDIA_MODE; fi
    ensure_dir "$USER_NAME" "$GROUP_NAME" "$mode" "$dest"
    if [ "$name" = static ] && [ "$REBUILD_STATIC" = 1 ]; then
        rebuild_static=1
    else
        rsync -a --checksum ${delete[@]+"${delete[@]}"} "$payload/$name/" "$dest/"
        ensure_dir "$USER_NAME" "$GROUP_NAME" "$mode" "$dest"
    fi
done
ensure_missing_dirs "$USER_NAME" "$GROUP_NAME" 0755 "media:$MEDIA_MODE"

if has "$database"; then
    install_sqlite_database "$USER_NAME" "$GROUP_NAME" 0644 "$payload/$database" "$DB"
fi
if [ "$RESTORE_ENV" = 1 ] && has env/.env; then
    copy_file "$USER_NAME" "$GROUP_NAME" "$ENV_MODE" "$payload/env/.env" "$ENV_FILE"
fi
env_present=0
if [ -e "$ENV_FILE" ]; then
    env_present=1
else
    echo "homelab restore: $ENV_FILE not found, skipping Django management commands." \
        "Set homelab_restore_restore_env=true or ensure the file exists before running verification." >&2
fi
unit_changed=0
if has configs/homelab.service; then
    cmp -s "$payload/configs/homelab.service" "$UNIT" || unit_changed=1
    copy_file root root 0644 "$payload/configs/homelab.service" "$UNIT"
fi
route_skipped=0
if has configs/traefik.yml; then
    if [ "$traefik_changed" = 1 ] && ! "${ROUTE_GUARD[@]}"; then
        # A transaction took the lock after the first check: leave the route
        # alone, finish the restore (homelab starts again) and fail at the end.
        echo "A Traefik transaction took its lock during the restore; the route $TRAEFIK was not restored." >&2
        route_skipped=1
        traefik_changed=0
    else
        copy_file root root 0644 "$payload/configs/traefik.yml" "$TRAEFIK"
    fi
fi
if [ "$rebuild_static" = 1 ] && [ "$env_present" = 1 ]; then in_site collectstatic --noinput; fi
if [ "$FIX_PERMISSIONS" = 1 ]; then
    for spec in ${planned_dirs[@]+"${planned_dirs[@]}"}; do chown_tree "$USER_NAME" "$GROUP_NAME" "${spec#*:}"; done
fi
if [ "$RELOAD_SYSTEMD" = 1 ] && [ "$unit_changed" = 1 ]; then systemctl daemon-reload; fi
if [ "$RELOAD_TRAEFIK" = 1 ] && [ "$traefik_changed" = 1 ]; then systemctl reload "$TRAEFIK_SERVICE" || true; fi
if [ "$env_present" = 1 ]; then
    in_site check --deploy
    in_site showmigrations
fi
if has "$database"; then verify_sqlite_database "$DB"; fi
systemctl restart "$SERVICE"

if [ "$VERIFY_HTTP" = 1 ]; then
    body="$STAGING/health-body"
    attempt=0
    while :; do
        code=$(curl -skL --max-time 30 -o "$body" -w '%{http_code}' "$HEALTH_URL" || true)
        if [ "$code" = 200 ] && { [ -z "$EXPECTED" ] || grep -qF -- "$EXPECTED" "$body"; }; then break; fi
        attempt=$((attempt + 1))
        if [ "$attempt" -gt "$HEALTH_RETRIES" ]; then
            echo "$HEALTH_URL answered $code (expected 200${EXPECTED:+ containing the expected content})" >&2
            exit 1
        fi
        sleep "$HEALTH_DELAY"
    done
fi
if [ "$route_skipped" = 1 ]; then
    echo "homelab restored without its Traefik route; restore $TRAEFIK from $base when the transaction is done." >&2
    exit 1
fi
success=1
