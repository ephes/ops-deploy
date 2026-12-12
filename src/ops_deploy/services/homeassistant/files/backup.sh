# homeassistant_backup's snapshot: directories, SQLite copy, extra state and
# supporting files. The caller prepends the settings (see lifecycle.py) and
# runs this with bash. Home Assistant keeps running, as with the role.

lock_homeassistant
if [ -n "$REQUIRED_MOUNT" ]; then require_mount "$REQUIRED_MOUNT" "$ROOT"; fi
for src in "$CONFIG" "$DATA"; do
    if [ ! -d "$src" ]; then
        echo "homeassistant_backup: required source directory missing or not a directory: $src" >&2
        exit 1
    fi
done
if [ "$RECORD" = 1 ]; then require_new_snapshot "$ROOT" "${DIR##*/}"; fi
ensure_dir "$OWNER" "$GROUP" "$DIR_MODE" "$ROOT"
restrict_archives "$ROOT" 0600
# Claim the snapshot directory atomically: a second run with the same
# timestamp stops here instead of writing into this run's snapshot.
mkdir -m 0700 "$DIR"
ensure_dir "$OWNER" "$GROUP" "$DIR_MODE" "$DIR"
ensure_dir "$OWNER" "$GROUP" "$DIR_MODE" "$DIR/config"

# `.timeout` waits for a committing writer instead of failing with "database
# is locked"; like the role, three attempts five seconds apart.
sqlite_snapshot() {
    local src=$1 dest=$2 attempt
    for attempt in 1 2 3; do
        if sqlite3 "$src" ".timeout 30000" ".backup '$dest'"; then return 0; fi
        if [ "$attempt" = 3 ]; then
            echo "homeassistant_backup: SQLite backup of $src failed" >&2
            exit 1
        fi
        sleep 5
    done
}

delete=()
[ "$DELETE" = 1 ] && delete=(--delete)
exclude=()
# The live databases and their sidecars stay out: the .backup copies are the
# databases (rsync does not delete excluded files, so the copies stay).
if [ "$SQLITE_BACKUP" = 1 ]; then
    if [ -e "$DB" ]; then sqlite_snapshot "$DB" "$DIR/config/$(basename "$DB")"; fi
    for suffix in "" -wal -shm -journal; do exclude+=(--exclude "$(basename "$DB")$suffix"); done
    # Further databases below the config directory (GPS Timeline's history),
    # anchored to their path.
    for rel in "${CONFIG_DBS[@]}"; do
        if [ -f "$CONFIG/$rel" ]; then
            mkdir -p "$DIR/config/$(dirname "$rel")"
            sqlite_snapshot "$CONFIG/$rel" "$DIR/config/$rel"
        fi
        for suffix in "" -wal -shm -journal; do exclude+=(--exclude "/$rel$suffix"); done
    done
fi
# Directory entries identify copied trees. Record an empty result explicitly
# outside the payload, so restore never installs a marker into the live tree.
copy_tree() {
    local name=$1 src=$2 first
    shift 2
    ensure_dir "$OWNER" "$GROUP" "$DIR_MODE" "$DIR/$name"
    rsync -a "${delete[@]}" "$@" "$src/" "$DIR/$name/"
    first=$(find "$DIR/$name" -mindepth 1 -maxdepth 1 -print -quit)
    if [ -z "$first" ]; then printf '%s\n' "$name" >>"$DIR/empty-directories"; fi
}

copy_tree config "$CONFIG" "${exclude[@]}"
copy_tree data "$DATA"
if [ "$INCLUDE_LOGS" = 1 ]; then EXTRAS+=("logs:$LOGS"); fi
for spec in "${EXTRAS[@]}"; do
    src=${spec#*:}
    if [ -e "$src" ] || [ -L "$src" ]; then copy_tree "${spec%%:*}" "$src"; fi
done

for spec in "${COPIES[@]}"; do
    src=${spec%%:*}
    if [ -e "$src" ]; then copy_file "$OWNER" "$GROUP" "$FILE_MODE" "$src" "$DIR/${spec#*:}"; fi
done
