# Helpers shared by the backup and restore scripts. Like Ansible's file and
# copy modules they change owner and mode only where they differ: chown and
# chmod update a file's ctime even when nothing changes, and uv treats a
# project whose pyproject.toml or src/ ctime moved as changed (it rebuilds it).

# set_attrs OWNER GROUP MODE PATH
set_attrs() {
    local want
    want="$1:$2 $(printf '%o' "$((8#$3))")"
    if [ "$(stat -c '%U:%G %a' "$4")" != "$want" ]; then
        chown "$1:$2" "$4" && chmod "$3" "$4"
    fi
}

# chown_tree OWNER GROUP PATH...: Ansible's file recurse with owner and group.
chown_tree() {
    local owner=$1 group=$2
    shift 2
    find "$@" \( ! -user "$owner" -o ! -group "$group" \) -exec chown -h "$owner:$group" {} +
}

# Ansible's file state=directory: missing parents get the same owner and mode.
ensure_dir() {
    local owner=$1 group=$2 mode=$3 path=$4 current="" part parts
    IFS=/ read -ra parts <<<"${path#/}"
    for part in "${parts[@]}"; do
        current="$current/$part"
        if [ ! -d "$current" ]; then mkdir "$current" && chown "$owner:$group" "$current" && chmod "$mode" "$current"; fi
    done
    set_attrs "$owner" "$group" "$mode" "$path"
}

# Ansible's copy with remote_src: the file is rewritten only when its content
# differs (an unchanged file keeps its times).
copy_file() {
    local owner=$1 group=$2 mode=$3 src=$4 dest=$5
    if [ -d "$dest" ]; then dest="$dest/$(basename "$src")"; fi
    if cmp -s "$src" "$dest"; then
        set_attrs "$owner" "$group" "$mode" "$dest"
    else
        install -o "$owner" -g "$group" -m "$mode" "$src" "$dest"
    fi
}

# require_sqlite_file DB [INSIDE]: DB is a nonempty regular file (not a
# symlink). With INSIDE (a staged archive) it has no -wal/-shm/-journal
# companion and its resolved path lies below INSIDE, so an archive can neither
# change the staged copy through SQLite recovery nor point the check elsewhere.
require_sqlite_file() {
    local db=$1 inside=${2:-} real root
    if [ ! -f "$db" ] || [ -L "$db" ] || [ ! -s "$db" ]; then
        echo "Expected a nonempty SQLite database file at $db" >&2
        return 1
    fi
    if [ -n "$inside" ]; then
        # SQLite would replay an archived journal or WAL into the staged copy.
        local suffix
        for suffix in -wal -shm -journal; do
            if [ -e "$db$suffix" ] || [ -L "$db$suffix" ]; then
                echo "Refusing staged SQLite companion file $db$suffix" >&2
                return 1
            fi
        done
        real=$(realpath -- "$db") && root=$(realpath -- "$inside") || return 1
        case $real in
            "$root"/*) ;;
            *)
                echo "SQLite database $db resolves outside $inside" >&2
                return 1
                ;;
        esac
    fi
}

# verify_sqlite_database DB [INSIDE]: require_sqlite_file, the SQLite file
# header, then `PRAGMA integrity_check` printing exactly `ok`.
verify_sqlite_database() {
    local db=$1 result
    require_sqlite_file "$@" || return 1
    # integrity_check accepts some files that are not databases at all.
    if ! printf 'SQLite format 3\0' | cmp -s -n 16 - "$db"; then
        echo "$db is not a SQLite database" >&2
        return 1
    fi
    if ! command -v sqlite3 >/dev/null; then
        echo "sqlite3 is required to verify $db" >&2
        return 1
    fi
    # No ~/.sqliterc and a fixed output format, so `ok` is exactly the output.
    if ! result=$(sqlite3 -init /dev/null -batch -noheader -list "$db" 'PRAGMA integrity_check') ||
        [ "$result" != ok ]; then
        echo "SQLite integrity check of $db failed" >&2
        return 1
    fi
}

# install_sqlite_database OWNER GROUP MODE SRC DB: put SRC in place of DB.
# The copy lands beside DB first. Only then go the replaced database's
# -wal/-shm/-journal (SQLite would replay them into the new file), and the
# copy is renamed over DB, so a failed copy leaves the live database and its
# companion files as they were.
install_sqlite_database() {
    local owner=$1 group=$2 mode=$3 src=$4 db=$5 next path
    # Only plain files (or nothing) may sit at these names; anything else
    # stops before the live database or its WAL is touched.
    for path in "$db" "$db-wal" "$db-shm" "$db-journal"; do
        if [ -L "$path" ] || { [ -e "$path" ] && [ ! -f "$path" ]; }; then
            echo "$path is not a regular file; not replacing $db" >&2
            return 1
        fi
    done
    next=$(mktemp "$db.restore.XXXXXX") || return 1
    if ! copy_file "$owner" "$group" "$mode" "$src" "$next"; then
        rm -f -- "$next"
        return 1
    fi
    rm -f -- "$db-wal" "$db-shm" "$db-journal" && mv -f -- "$next" "$db"
}

# require_mount MOUNT PATH...: stop the script unless MOUNT is mounted and
# every PATH resolves below it, so a backup or a restore's work directory never
# lands on the root filesystem when the external disk is missing. Listing the
# mount point first triggers an automount; an automount without the real
# filesystem behind it does not count.
require_mount() {
    local mount path resolved
    mount=$(realpath -e -- "$1" 2>/dev/null) || {
        echo "Required mount $1 does not exist; refusing to write below it" >&2
        exit 1
    }
    shift
    ls -d -- "$mount/." >/dev/null 2>&1 || true
    if ! findmnt --mountpoint "$mount" --types noautofs >/dev/null 2>&1; then
        echo "Required mount $mount is not mounted; refusing to write below it" >&2
        exit 1
    fi
    for path in "$@"; do
        resolved=$(realpath -m -- "$path")
        case $resolved in
            "$mount"/?*) ;;
            *)
                echo "$path resolves to $resolved, outside the required mount $mount" >&2
                exit 1
                ;;
        esac
    done
}

# Snapshots written under a retention policy are recorded here, one empty file
# per snapshot name; retention never touches anything without a record.
SNAPSHOT_RECORDS=.ops-deploy-snapshots

# require_new_snapshot ROOT NAME: stop when ROOT/NAME, one of its archives or
# its record already exists, so retention never enrolls what another run (or
# another tool) wrote under the same name.
require_new_snapshot() {
    local path
    for path in "$1/$2" "$1/$2.tar.gz" "$1/$2.tar.zst" "$1/$SNAPSHOT_RECORDS/$2"; do
        if [ -e "$path" ] || [ -L "$path" ]; then
            echo "$path already exists; refusing to write a snapshot under retention with the same name" >&2
            exit 1
        fi
    done
}

# record_snapshot ROOT NAME: NAME (ROOT/NAME and its archive) falls under retention.
record_snapshot() {
    ensure_dir root root 0700 "$1/$SNAPSHOT_RECORDS"
    : >"$1/$SNAPSHOT_RECORDS/$2"
}

# prune_snapshots ROOT KEEP CUTOFF CURRENT: remove recorded snapshots (the
# directory, its .tar.gz/.tar.zst archive, then the record) beyond the newest
# KEEP of their prefix (0: no count limit) or with a timestamp before CUTOFF
# (YYYYmmddTHHMMSS; empty: no age limit). CURRENT, the snapshot just written,
# always stays.
prune_snapshots() {
    local root=$1 keep=$2 cutoff=$3 current=$4 records="$1/$SNAPSHOT_RECORDS" name prefix stamp path
    local -A seen=()
    [ -d "$records" ] || return 0
    local sorted
    # Buffer only validated names. A failed producer can emit usable-looking
    # rows before it exits; none may reach the deletion loop on failure.
    sorted=$(
        set -o pipefail
        find "$records" -mindepth 1 -maxdepth 1 -type f -print0 |
            while IFS= read -r -d '' path; do
                name=${path##*/}
                if [[ $name =~ ^[A-Za-z0-9._-]+-[0-9]{8}T[0-9]{6}$ ]]; then
                    # pipefail sees only the loop's last status: stop at
                    # the first row that cannot be written.
                    printf '%s %s\n' "${name##*-}" "$name" || exit 1
                fi
            done | LC_ALL=C sort -r
    ) || { echo "Failed to list or sort snapshot records in $records; skipping pruning" >&2; return 1; }
    [ -n "$sorted" ] || return 0
    # A pipe, not a here-string: Bash may back a large here-string with a
    # temporary file, which a full disk would refuse before anything is pruned.
    while IFS=' ' read -r stamp name; do
        prefix=${name%-*}
        seen[$prefix]=$((${seen[$prefix]:-0} + 1))
        [ "$name" != "$current" ] || continue
        if { [ "$keep" -gt 0 ] && [ "${seen[$prefix]}" -gt "$keep" ]; } ||
            { [ -n "$cutoff" ] && ((10#${stamp/T/} < 10#${cutoff/T/})); }; then
            echo "Pruning local snapshot $root/$name"
            rm -rf -- "${root:?}/$name" "$root/$name.tar.gz" "$root/$name.tar.zst"
            rm -f -- "$records/$name"
        fi
    done < <(printf '%s\n' "$sorted")
}

# The pgpass(5) line for password $1, "\" and ":" escaped. The backslash comes
# from printf, not from this source: the script reaches the host inline, and a
# fish login shell halves backslash pairs inside single quotes.
pgpass_line() {
    local bs escaped
    bs=$(printf '\134')
    escaped=${1//"$bs"/"$bs$bs"}
    escaped=${escaped//:/"$bs":}
    printf '*:*:*:*:%s\n' "$escaped"
}

# One attempt in a database directory reserved by this snapshot. Discard all
# SQLite output from a failed attempt before retrying or going offline.
# A fourth argument copies inside one read transaction, for a stopped service:
# a commit by another connection then cannot restart .backup from page one,
# without limit. A rollback-journal database takes no commits meanwhile.
verified_sqlite_backup() {
    local source=$1 target=$2 timeout=$3 check=""
    # The reader can create WAL sidecars. Keep it under the database owner's
    # identity and stream the completed copy into the protected backup tree.
    local owner
    owner=$(stat -Lc %U -- "$source") || return 1
    if (umask 077; TMPDIR=/var/tmp runuser -u "$owner" -- bash -c '
            set -eu
            work=$(mktemp -d "${TMPDIR:-/var/tmp}/sqlite-backup.XXXXXXXX")
            cleanup() { rm -rf -- "$work"; }
            trap cleanup EXIT
            # mode=rw never creates a missing source. Keep the path byte for byte,
            # with one leading slash (two would start a URI authority), and
            # escape the URI delimiters.
            src=$1
            while [[ $src == //* ]]; do src=${src#/}; done
            src=${src//%/%25}
            src=${src//\?/%3f}
            src=${src//#/%23}
            cd "$work"
            sqlite3 -init /dev/null "file:$src?mode=rw" ".timeout $2" ".dbconfig no_ckpt_on_close on" \
                "PRAGMA query_only=ON;" ${3:+"BEGIN;" "SELECT 1 FROM sqlite_master WHERE 0;"} ".backup snapshot" >&2
            cat snapshot
        ' bash "$source" "$timeout" "${4:-}" >"$target") &&
        [ -s "$target" ] && check=$(sqlite3 "$target" 'PRAGMA integrity_check;') && [ "$check" = ok ]; then
        return 0
    fi
    echo "SQLite snapshot of $source failed${check:+ (integrity check: ${check:0:200})}" >&2
    rm -f -- "$target" "$target-wal" "$target-shm" "$target-journal" || exit 1
    return 1
}
