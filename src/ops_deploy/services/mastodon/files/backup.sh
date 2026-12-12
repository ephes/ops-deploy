# mastodon_backup on the host: version, directories, the payload (database
# dump, media, env file, units, Traefik and nginx config) with the services
# temporarily stopped when requested, manifest and archive. The caller prepends
# the settings (see backup_restore.py) and sends the database password on
# stdin (postgres.sh, sent in front of this script, reads it); it never
# reaches a command line.

active_services=()
resume_needed=0
work=
# A queued start keeps ActiveState at inactive, so a pending job is its own state.
active_state() {
    local props
    props=$(systemctl show --property=ActiveState,Job "$1") || return 1
    if grep -q '^Job=[1-9]' <<<"$props"; then echo "job pending"; return 0; fi
    sed -n 's/^ActiveState=//p' <<<"$props"
}
resume_services() {
    local service state rc=0
    systemctl daemon-reload || rc=1
    for service in "${active_services[@]}"; do
        if ! systemctl start "$service" || ! state=$(active_state "$service") || [ "$state" != active ]; then
            echo "Could not restart $service" >&2
            rc=1
        fi
    done
    resume_needed=0
    return "$rc"
}
on_exit() {
    local rc=$?
    set +e
    drop_pgpass
    if [ "$resume_needed" = 1 ]; then resume_services || rc=1; fi
    if [ -n "$work" ]; then rm -rf -- "$work"; fi
    exit "$rc"
}
trap on_exit EXIT

# copy_present SRC DEST: the role's stat + copy for a file that may be absent.
copy_present() {
    if [ -e "$1" ] || [ -L "$1" ]; then copy_file "$OWNER" "$GROUP" "$FILE_MODE" "$1" "$2"; fi
}

# The role's `cat VERSION` as the Mastodon user (failures ignored).
version=unknown
if [ -d "$SITE" ]; then
    version=$(cd "$SITE" && as_user "$USER_NAME" cat "$SITE/VERSION" 2>/dev/null) || true
    version=$(printf '%s' "$version" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')
fi

ensure_dir "$OWNER" "$GROUP" "$DIR_MODE" "$ROOT"
# A host crash bypasses the EXIT trap. Another capture can still be active,
# so report earlier reservations without touching them.
find -H "$ROOT" -mindepth 1 -maxdepth 1 -type d -name '.*-????????T??????.work' \
    -exec printf 'Mastodon backup work directory (active or interrupted): %s\n' {} \; >&2
name=${DIR##*/}
# mkdir claims this prefix and timestamp for both output modes. Only its
# creator arms cleanup. Hidden work is outside latest, fetch and retention.
mkdir -m 0700 -- "$ROOT/.$name.work"
work="$ROOT/.$name.work"
if [ -e "$DIR" ] || [ -L "$DIR" ] || [ -e "$DIR.tar.gz" ] || [ -L "$DIR.tar.gz" ]; then
    echo "Mastodon backup generation already exists: $DIR" >&2
    exit 1
fi
ensure_dir "$OWNER" "$GROUP" "$DIR_MODE" "$work"
payload="$work/$name"
for path in "$payload" "$payload/database" "$payload/media" "$payload/config" "$payload/systemd" "$payload/traefik" "$payload/nginx"; do
    ensure_dir "$OWNER" "$GROUP" "$DIR_MODE" "$path"
done
restrict_archives "$ROOT" 0600

# -- the payload (the role's block; on_exit is its always) ----------------------
if [ "$STOP" = 1 ]; then
    for service in "${SERVICES[@]}"; do
        state=$(active_state "$service") || state=unknown
        case $state in
            active) active_services+=("$service") ;;
            inactive|failed) ;;  # A missing optional unit is also inactive.
            *) echo "Cannot back up with $service in state '$state'" >&2; exit 1 ;;
        esac
    done
    if [ "${#active_services[@]}" -gt 0 ]; then
        resume_needed=1
        for service in "${active_services[@]}"; do
            systemctl stop "$service" || { echo "Could not stop $service" >&2; exit 1; }
        done
    fi
    for service in "${SERVICES[@]}"; do
        state=$(active_state "$service") || state=unknown
        case $state in
            inactive|failed) ;;
            *) echo "Cannot confirm $service is stopped (state '$state')" >&2; exit 1 ;;
        esac
    done
fi

dump_args=()
if [ -n "$PG_HOST" ]; then dump_args+=("--host=$PG_HOST"); fi
if [ -n "$PG_PORT" ]; then dump_args+=("--port=$PG_PORT"); fi
with_pgpass "$PG_BECOME" "$PG_DUMP" "${dump_args[@]}" "--username=$PG_USER" "--format=$PG_FORMAT" \
    "--compress=$PG_COMPRESS" --file "$payload/database/$PG_DATABASE.dump" "$PG_DATABASE"

if [ "$INCLUDE_MEDIA" = 1 ] && { [ -e "$MEDIA" ] || [ -L "$MEDIA" ]; } && [ "$STORAGE" = local ]; then
    rsync_args=(-a)
    if [ "$DELETE" = 1 ]; then rsync_args+=(--delete); fi
    for exclude in "${EXCLUDES[@]}"; do rsync_args+=("--exclude=$exclude"); done
    rsync "${rsync_args[@]}" "$MEDIA/" "$payload/media/"
fi
# An absent env file fails the backup, as the role's copy does.
if [ "$INCLUDE_ENV" = 1 ]; then copy_file "$OWNER" "$GROUP" "$FILE_MODE" "$ENV_FILE" "$payload/config/mastodon.env"; fi
if [ "$INCLUDE_SYSTEMD" = 1 ]; then
    for unit in "${UNITS[@]}"; do copy_present "$unit" "$payload/systemd/${unit##*/}"; done
fi
if [ "$INCLUDE_TRAEFIK" = 1 ]; then copy_present "$TRAEFIK" "$payload/traefik/${TRAEFIK##*/}"; fi
if [ "$INCLUDE_NGINX" = 1 ]; then copy_present "$NGINX" "$payload/nginx/${NGINX##*/}"; fi
if [ "$resume_needed" = 1 ]; then resume_services; fi

# -- manifest and archive --------------------------------------------------------
if [ "$MANIFEST" = 1 ]; then
    manifest="$payload/manifest.yml"
    # Quoted, so an "&" in the version stays literal (bash 5.2 patsub_replacement).
    printf '%s' "${MANIFEST_TEXT/@VERSION@/"$version"}" >"$manifest.new"
    copy_file "$OWNER" "$GROUP" "$FILE_MODE" "$manifest.new" "$manifest"
    rm -f "$manifest.new"
fi
if [ "$ARCHIVE" = 1 ]; then
    temp_archive=$(mktemp "$work/archive.XXXXXXXX")
    tar -C "$work" -czf "$temp_archive" -- "$name"
    chmod 0600 "$temp_archive"
fi
# The archive first: a kill between the two steps leaves a complete archive,
# never a payload directory that retention would count as a generation.
if [ "$ARCHIVE" = 1 ]; then ln -T -- "$temp_archive" "$DIR.tar.gz"; fi
# GNU mv -n reports a skipped, occupied destination as success before coreutils 9.2.
if ! mv -nT -- "$payload" "$DIR" || [ -d "$payload" ]; then
    echo "Backup directory already exists: $DIR" >&2
    if [ "$ARCHIVE" = 1 ]; then rm -f -- "$DIR.tar.gz"; fi
    exit 1
fi
