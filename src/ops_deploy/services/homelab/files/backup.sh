# homelab_backup on the host: directories, SQLite copy (hot, or offline with
# the service stopped and always started again), files, metadata
# and checksum manifest. The caller supplies settings and packs the snapshot afterward.
if [ -n "$REQUIRED_MOUNT" ]; then require_mount "$REQUIRED_MOUNT" "$ROOT"; fi
if [ "$RECORD" = 1 ]; then require_new_snapshot "$ROOT" "${DIR##*/}"; fi
ensure_dir "$OWNER" "$GROUP" "$DIR_MODE" "$ROOT"
restrict_archives "$ROOT" 0600
# Claim the snapshot directory atomically: a second run with the same
# timestamp stops here instead of writing into this run's snapshot.
mkdir -m 0700 "$DIR"
ensure_dir "$OWNER" "$GROUP" "$DIR_MODE" "$DIR"
# The database directory stays root's own until the snapshot is written and verified.
mkdir -m 0700 "$DIR/database"
for sub in static media cache configs env; do ensure_dir "$OWNER" "$GROUP" "$DIR_MODE" "$DIR/$sub"; done

target="$DIR/database/$(basename "$DB")"
mode=missing
if [ -e "$DB" ]; then
    # Both snapshot modes need these; fail before homelab is stopped.
    for tool in sqlite3 runuser; do
        if ! command -v "$tool" >/dev/null; then
            echo "homelab_backup: $tool is required on the target for the SQLite snapshot" >&2
            exit 1
        fi
    done
    mode=hot
    if [ "$FORCE_STOP" = 1 ]; then
        mode=offline
    else
        # The role's retried `sqlite3 .backup`; when every attempt fails, the offline copy.
        hot=0
        for ((attempt = 1; attempt <= SQLITE_ATTEMPTS; attempt++)); do
            if verified_sqlite_backup "$DB" "$target" 30000; then
                hot=1
                break
            fi
            [ "$attempt" -ge "$SQLITE_ATTEMPTS" ] || sleep 2
        done
        if [ "$hot" = 0 ]; then
            echo "homelab_backup: SQLite hot backup failed; falling back to an offline copy" >&2
            mode=offline
        fi
    fi
    if [ "$mode" = offline ]; then
        # The role's block/always: homelab is started again whatever the copy did.
        restart_service() {
            systemctl start "$SERVICE" || { echo "homelab_backup: failed to restart $SERVICE" >&2; return 1; }
        }
        trap restart_service EXIT
        systemctl stop "$SERVICE"
        verified_sqlite_backup "$DB" "$target" 30000
        trap - EXIT
        restart_service
    fi
fi
ensure_dir "$OWNER" "$GROUP" "$DIR_MODE" "$DIR/database"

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
    IFS=: read -r include src dest <<<"$spec"
    if [ "$include" = 1 ] && [ -e "$src" ]; then copy_file "$OWNER" "$GROUP" "$FILE_MODE" "$src" "$DIR/$dest"; fi
done

metadata="$DIR/metadata.yml"
printf '%s' "${METADATA/@SQLITE_MODE@/$mode}" >"$metadata.new"
copy_file "$OWNER" "$GROUP" "$FILE_MODE" "$metadata.new" "$metadata"
rm -f "$metadata.new"

if [ "$MANIFEST" = 1 ]; then
    (cd "$DIR" && find . -type f ! -name manifest.sha256 -print0 | sort -z | xargs -0 sha256sum >manifest.sha256)
fi
