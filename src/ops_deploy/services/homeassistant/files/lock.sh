# Keep the descriptor in the calling shell through source copy or restore cleanup.
lock_homeassistant() {
    local lock=/run/ops-deploy-homeassistant.lock previous_umask
    previous_umask=$(umask)
    umask 077
    exec 9>>"$lock"
    umask "$previous_umask"
    if ! flock -n 9; then
        echo "Cannot lock $lock for Home Assistant backup or restore; retry after the active run finishes." >&2
        exit 1
    fi
}
