# Plan directory copies before stopping writers. Both backup formats emit a
# single top-level include_NAME boolean. Only Nyxmon media is unconditional.
# Sets planned_dirs (NAME:DEST to copy) and skipped_dirs (NAME:DEST to leave
# alone; ensure_missing_dirs only creates one that does not exist yet).
plan_dirs() {
    local root=$1 unconditional=${2:-} spec name decision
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
            # Any spelling of the key (also "include_NAME :") counts towards a duplicate.
            decision=$(awk -v name="include_$name" '
                index($0, name) == 1 && substr($0, length(name) + 1) ~ /^[ \t]*:/ {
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
            skipped+=("${spec#*:}")
            skipped_dirs+=("$spec")
        fi
    done

    # A configured destination may be nested below (or alias) another, by its
    # configured path or through a symlink. An rsync or recursive chown there
    # could touch a tree we promised to skip.
    if [ "${#skipped[@]}" -gt 0 ] && [ "${#planned_dirs[@]}" -gt 0 ]; then
        python3 - "${#skipped[@]}" "${skipped[@]}" "${planned_dirs[@]}" <<'PYTHON'
import os
import sys

end = 2 + int(sys.argv[1])
for dest in (spec.split(":", 1)[1] for spec in sys.argv[end:]):
    for keep in sys.argv[2:end]:
        for resolve in (os.path.normpath, os.path.realpath):
            paths = (resolve(dest), resolve(keep))
            if os.path.commonpath(paths) in paths:
                sys.exit(f"Restore destination {dest} overlaps skipped directory {keep}")
PYTHON
    fi
}

# A skipped directory keeps its contents, owner and mode. Only a missing one is
# created (the units name it in ReadWritePaths): ensure_missing_dirs OWNER GROUP
# MODE [NAME:MODE...] creates each missing skipped directory with its mode.
ensure_missing_dirs() {
    local owner=$1 group=$2 default=$3 spec dest mode override
    shift 3
    for spec in ${skipped_dirs[@]+"${skipped_dirs[@]}"}; do
        dest=${spec#*:}
        mode=$default
        for override in "$@"; do
            if [ "${override%%:*}" = "${spec%%:*}" ]; then mode=${override#*:}; fi
        done
        if [ ! -e "$dest" ] && [ ! -L "$dest" ]; then ensure_dir "$owner" "$group" "$mode" "$dest"; fi
    done
}
