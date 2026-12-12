# Keep the existing host-wide lock inode shared by backups and writing restores.
lock_homelab() {
    local umask_before
    umask_before=$(umask)
    umask 077
    exec 9>>"$RESTORE_LOCK"
    umask "$umask_before"
    chmod 0600 "$RESTORE_LOCK"
    if ! flock -n 9; then
        echo "Cannot lock $RESTORE_LOCK for the $SERVICE $1; check for a running backup or restore." >&2
        exit 1
    fi
}
