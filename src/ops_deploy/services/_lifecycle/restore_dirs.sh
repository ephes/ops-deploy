# Plan directory copies before stopping writers. Both backup formats emit a
# single top-level include_NAME boolean. Only Nyxmon media is unconditional.
# Sets planned_dirs (NAME:DEST to copy) and skipped_dirs (NAME:DEST to leave
# alone; ensure_missing_dirs only creates one that does not exist yet).
plan_dirs() {
    local root=$1 unconditional=${2:-} spec name decision dest
    planned_dirs=()
    skipped_dirs=()
    for spec in "${DIRS[@]}"; do
        name=${spec%%:*}
        if [ ! -d "$root/$name" ] || [ -L "$root/$name" ]; then
            decision="skipped (no archived directory)"
        elif [ "$name" = "$unconditional" ]; then
            decision=restore
        elif ! cmp -s "$root/metadata.yml" <(tr -d '\000' <"$root/metadata.yml"); then
            # Some awks end a record at a NUL byte, so they never see the rest.
            decision="skipped (ambiguous metadata)"
        else
            # metadata.yml is read only in the one-line form both backup writers
            # produce: printable ASCII without a backslash, every top-level
            # line a plain key whose value ends on that line (double-quoted
            # without escapes, single-quoted, or a plain scalar as PyYAML
            # writes one: no leading indicator, no ": " or " #", no ":" or
            # space at the end), "- " items in column 0 only below a key
            # without a value, blank lines and "#" comments. A line in any
            # other form (multi-line or escaped value, quoted, explicit,
            # aliased or tagged key, flow collection, document marker, tab,
            # CR or another line break, an indented item) could hide or repeat
            # a key or is no YAML the writers produce, so it makes every
            # optional directory ambiguous, as does a flag that is not one
            # plain include_NAME line valued true/True/TRUE or false/False/FALSE.
            # (No backslash pair below: a fish login shell would halve it.)
            decision=$(LC_ALL=C awk -v name="include_$name" '
                function scalar(v) {
                    if (v ~ /^"[^"]*"$/ || v ~ /^\047[^\047]*\047$/) return 1
                    if (v == "") return 0
                    # "-", "?" and ":" start a plain scalar unless a space or the end follows.
                    if (index("-?:", substr(v, 1, 1))) {
                        if (v !~ /^.[^ ]/) return 0
                        v = "x" substr(v, 2)
                    }
                    if (index(",[]{}#&*!|>\047\"%@` ", substr(v, 1, 1))) return 0
                    return !(index(v, ": ") || index(v, " #") || v ~ /[: ]$/)
                }
                BEGIN { backslash = sprintf("%c", 92) }
                /[^ -~]/ || index($0, backslash) { bad = 1; next }
                /^ *$/ || /^#/ { next }
                /^[A-Za-z_][A-Za-z0-9_]*:( |$)/ {
                    key = $0; sub(/:.*/, "", key)
                    value = substr($0, length(key) + 2); sub(/^ */, "", value)
                    items = (value == "")
                    if (!items && !scalar(value)) { bad = 1; next }
                    if (key == name) { count++; flag = value }
                    next
                }
                items && /^- / {
                    value = substr($0, 3); sub(/^ */, "", value)
                    if (!scalar(value)) bad = 1
                    next
                }
                { bad = 1 }
                END {
                    if (bad || count != 1) print "skipped (ambiguous metadata)"
                    else if (flag ~ /^(true|True|TRUE)$/) print "restore"
                    else if (flag ~ /^(false|False|FALSE)$/) print "skipped (excluded)"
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
            skipped_dirs+=("$spec")
        fi
    done

    # rsync --delete must not erase another copy or a directory we skip.
    if [ "${#planned_dirs[@]}" -gt 0 ]; then
        python3 - "${#planned_dirs[@]}" "${planned_dirs[@]}" ${skipped_dirs[@]+"${skipped_dirs[@]}"} <<'PYTHON'
import os
import sys
from itertools import combinations


def paths(dest):
    path = os.path.normpath(dest)
    # A copy can remove a symlink entry even if the link points outside it.
    entry = os.path.join(os.path.realpath(os.path.dirname(path)), os.path.basename(path))
    return (path, entry, os.path.realpath(dest))


def overlap(left, right):
    return any(os.path.commonpath((a, b)) in (a, b) for a in paths(left) for b in paths(right))


count = int(sys.argv[1])
dirs = [spec.split(":", 1) for spec in sys.argv[2:]]
planned = dirs[:count]
for (name, dest), (other, target) in combinations(planned, 2):
    if overlap(dest, target):
        sys.exit(f"Restore destination {name} ({dest}) overlaps restore destination {other} ({target})")
for name, dest in planned:
    for other, keep in dirs[count:]:
        if overlap(dest, keep):
            sys.exit(f"Restore destination {name} ({dest}) overlaps skipped directory {other} ({keep})")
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
