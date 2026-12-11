# Plan directory copies before stopping writers. Both backup formats emit a
# single top-level include_NAME boolean. Only Nyxmon media is unconditional.
# Sets planned_dirs (NAME:DEST to copy) and skipped_dirs (NAME:DEST to leave
# alone; ensure_missing_dirs only creates one that does not exist yet).
plan_dirs() {
    local root=$1 unconditional=${2:-} spec name decision dest
    local -a skipped=()
    planned_dirs=()
    skipped_dirs=()
    for spec in "${DIRS[@]}"; do
        name=${spec%%:*}
        if [ ! -d "$root/$name" ] || [ -L "$root/$name" ]; then
            decision="skipped (no archived directory)"
        elif [ "$name" = "$unconditional" ]; then
            decision=restore
        else
            # Any spelling of the key (quoted, or "include_NAME :") counts
            # towards a duplicate; only the exact plain form decides.
            decision=$(awk -v name="include_$name" -v quote="[\"']?" '
                $0 ~ ("^" quote name quote "[ \t]*:") {
                    count++; value = tolower($2); fields = ($1 == name ":" ? NF : 0)
                }
                END {
                    if (count == 1 && fields == 2 && value == "true") print "restore"
                    else if (count == 1 && fields == 2 && value == "false") print "skipped (excluded)"
                    else print "skipped (ambiguous metadata)"
                }
            ' "$root/metadata.yml")
        fi
        echo "$name: $decision"
        if [ "$decision" = restore ]; then
            planned_dirs+=("$spec")
        else
            dest=${spec#*:}
            # The unit needs the path (ReadWritePaths); a dangling link cannot be
            # created as a directory, so stop before any writer is stopped.
            # (test -L does not see the link through a trailing slash.)
            while [ "${dest%/}" != "$dest" ] && [ "$dest" != / ]; do dest=${dest%/}; done
            if [ -L "$dest" ] && [ ! -e "$dest" ]; then
                echo "Skipped directory $dest is a dangling symlink; repair it before restoring" >&2
                return 1
            fi
            skipped+=("$dest")
            skipped_dirs+=("$spec")
        fi
    done

    # A configured destination may be nested below (or alias) another, by its
    # configured path or through symlinks, including a skipped entry that is a
    # symlink itself. An rsync or recursive chown there could touch a tree we
    # promised to skip.
    if [ "${#skipped[@]}" -gt 0 ] && [ "${#planned_dirs[@]}" -gt 0 ]; then
        python3 - "${#skipped[@]}" "${skipped[@]}" "${planned_dirs[@]}" <<'PYTHON'
import os
import sys


def entry(path):
    """The directory entry itself, its parents resolved (a symlink stays a link)."""
    path = os.path.normpath(path)
    return os.path.join(os.path.realpath(os.path.dirname(path)), os.path.basename(path))


end = 2 + int(sys.argv[1])
for dest in (spec.split(":", 1)[1] for spec in sys.argv[end:]):
    for keep in sys.argv[2:end]:
        for one in (os.path.normpath(dest), os.path.realpath(dest)):
            for other in (os.path.normpath(keep), os.path.realpath(keep), entry(keep)):
                if os.path.commonpath((one, other)) in (one, other):
                    sys.exit(f"Restore destination {dest} overlaps skipped directory {keep}")
PYTHON
    fi
}

# A skipped directory keeps its contents, owner and mode. Only a missing one is
# created (the units name it in ReadWritePaths): ensure_missing_dirs OWNER GROUP
# MODE [NAME:MODE...] creates each missing skipped directory with its mode.
# Missing ones are collected first, so a skipped parent created on the way to
# a skipped child still gets its own mode afterwards.
ensure_missing_dirs() {
    local owner=$1 group=$2 default=$3 spec override mode
    local -a missing=()
    shift 3
    for spec in ${skipped_dirs[@]+"${skipped_dirs[@]}"}; do
        if [ ! -e "${spec#*:}" ] && [ ! -L "${spec#*:}" ]; then missing+=("$spec"); fi
    done
    for spec in ${missing[@]+"${missing[@]}"}; do
        mode=$default
        for override in "$@"; do
            if [ "${override%%:*}" = "${spec%%:*}" ]; then mode=${override#*:}; fi
        done
        ensure_dir "$owner" "$group" "$mode" "${spec#*:}"
    done
}
