if [[ $force_stop == 0 ]]; then
    bad=0
    for ((i=1; i<=attempts; i++)); do
        rm -f -- "$tgt"
        if sqlite3 "$db" ".timeout $busy_ms" ".backup '$tgt'"; then
            out=""
            if [[ -f $tgt ]] && out=$(sqlite3 "$tgt" 'PRAGMA integrity_check;') && [[ $out == ok ]]; then
                echo hot > "$mode"
                exit 0
            fi
            echo "work_app_backup: integrity check of $tgt failed${out:+: ${out:0:200}}" >&2
            bad=1
        fi
        echo "work_app_backup: SQLite backup attempt $i/$attempts failed" >&2
        if ((i < attempts)); then sleep 2; fi
    done
    if ((bad)); then
        rm -f -- "$tgt"
        echo "work_app_backup: no offline copy of a database that fails its integrity check" >&2
        exit 1
    fi
fi

for tool in sqlite3 runuser; do
    command -v "$tool" >/dev/null || { echo "work_app_backup: offline snapshot requires $tool" >&2; exit 1; }
done

# Register before stop so even a failed stop gets a recovery attempt.
finish_offline() {
    local rc=$?
    systemctl start "$unit" || rc=1
    if ((rc)); then
        rm -f -- "$tgt"
        exit "$rc"
    fi
    echo offline > "$mode"
}
trap finish_offline EXIT
systemctl stop "$unit"
verified_sqlite_backup "$db" "$tgt" "$busy_ms" pinned
