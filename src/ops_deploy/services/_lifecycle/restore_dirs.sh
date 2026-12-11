# Plan directory copies before stopping writers. Both backup formats emit a
# single top-level include_NAME boolean. Only Nyxmon media is unconditional.
plan_dirs() {
    local root=$1 unconditional=${2:-} spec name decision
    local -a skipped=()
    planned_dirs=()
    for spec in "${DIRS[@]}"; do
        name=${spec%%:*}
        if [ ! -d "$root/$name" ] || [ -L "$root/$name" ]; then
            decision="skipped (no archived directory)"
        elif [ "$name" = "$unconditional" ]; then
            decision=restore
        else
            decision=$(awk -v key="include_$name:" '
                index($0, key) == 1 { count++; value = tolower($2); fields = ($1 == key ? NF : 0) }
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
        fi
    done

    # A configured destination may be nested below (or alias) another.
    # An rsync or recursive chown there could touch a tree we promised to skip.
    if [ "${#skipped[@]}" -gt 0 ] && [ "${#planned_dirs[@]}" -gt 0 ]; then
        python3 - "${#skipped[@]}" "${skipped[@]}" "${planned_dirs[@]}" <<'PYTHON'
import os
import sys

end = 2 + int(sys.argv[1])
for dest in (spec.split(":", 1)[1] for spec in sys.argv[end:]):
    for keep in sys.argv[2:end]:
        paths = (os.path.realpath(dest), os.path.realpath(keep))
        if os.path.commonpath(paths) in paths:
            sys.exit(f"Restore destination {dest} overlaps skipped directory {keep}")
PYTHON
    fi
}
