# homeassistant_restore: validate, prepare, restore, verify (rollback on
# failure) and always clean up. The caller prepends the settings (see
# lifecycle.py) and runs this with bash.
if [ "$DRY_RUN" != 1 ]; then lock_homeassistant; fi
# The mount check comes before the cleanup trap: a rejected path is never removed.
if [ -n "$REQUIRED_MOUNT" ]; then require_mount "$REQUIRED_MOUNT" "$STAGING_BASE"; fi
staging=""
safety=""
# The state outside the site a restore overwrites: included Thread/Matter
# directories and, with SYSTEM_FILES, the unit and the route.
safety_extra=""
snapshot_ready=0
preparing=0
resume_units=()
idle_units=()
successful=0
rollback_status="not attempted"

cleanup() {
    local rc=$?
    if [ "$preparing" = 1 ]; then
        local unit
        for unit in "${resume_units[@]}"; do
            systemctl start "$unit" && wait_active "$unit" || echo "Failed to resume $unit" >&2
        done
        for unit in "${idle_units[@]}"; do
            systemctl stop "$unit" || echo "Failed to keep $unit stopped" >&2
        done
    fi
    if [ -n "$staging" ]; then rm -rf -- "$staging"; fi
    if [ -n "$safety" ]; then
        if { [ "$successful" = 1 ] && [ "$CLEANUP_SAFETY" = 1 ]; } ||
            { [ "$rollback_status" = complete ] && [ "$CLEANUP_AFTER_ROLLBACK" = 1 ]; }; then
            rm -rf -- "$safety" "$safety_extra"
        elif [ "$snapshot_ready" = 0 ]; then
            echo "Safety snapshot incomplete ($safety and $safety_extra); unusable for rollback." >&2
        else
            echo "Safety snapshot kept at $safety (and $safety_extra)"
        fi
    fi
    if [ "$DRY_RUN" = 1 ]; then
        echo "Home Assistant restore validation (dry-run only) of ${archive:-unknown} finished (exit $rc)."
    else
        echo "Home Assistant restore of ${archive:-unknown}: $([ "$successful" = 1 ] && echo completed || echo failed);" \
            "rollback: $rollback_status."
    fi
}
trap cleanup EXIT

# unit_available UNIT: 1 when systemd can start it, 0 when there is no such unit.
# Any other state (masked, a broken file, a failed query) is an error.
unit_available() {
    local load
    load=$(systemctl show -p LoadState --value "$1.service") || true
    case "$load" in
        loaded) echo 1 ;;
        not-found) echo 0 ;;
        *) echo "systemd cannot start $1 (LoadState ${load:-unknown})" >&2; return 1 ;;
    esac
}

# wait_active UNIT: poll `systemctl is-active` like the role's until loop.
wait_active() {
    local attempt
    for ((attempt = 0; attempt <= START_RETRIES; attempt++)); do
        [ "$(systemctl is-active "$1" 2>/dev/null || true)" = active ] && return 0
        [ "$attempt" -lt "$START_RETRIES" ] && sleep "$START_POLL"
    done
    echo "$1 did not become active" >&2
    return 1
}

# -- validate ---------------------------------------------------------------
if [ "$ARCHIVE" = latest ]; then
    archive=$(find "$SEARCH_ROOT" -mindepth 1 -maxdepth 1 -type f -name '*.tar.gz' -printf '%T@ %p\n' 2>/dev/null |
        sort -rn | head -n 1 | cut -d' ' -f2-)
    if [ -z "$archive" ]; then
        echo "No backup archives were found under $SEARCH_ROOT. Provide an archive explicitly or copy one to the host." >&2
        exit 1
    fi
else
    archive="$SEARCH_ROOT/$ARCHIVE"
fi
if [ ! -f "$archive" ]; then
    echo "Backup archive $archive does not exist on the target host (an archive from $LOCAL_CACHE is not uploaded by this run)." >&2
    exit 1
fi
# Never follow a planted link: the base must be a real directory (or absent),
# and the extraction directory is new.
case $STAGING_BASE/ in
    *//* | */./* | */../*)
        echo "Staging directory $STAGING_BASE is not a canonical path; refusing to use it" >&2
        exit 1
        ;;
esac
if [ -L "$STAGING_BASE" ] || { [ -e "$STAGING_BASE" ] && [ ! -d "$STAGING_BASE" ]; }; then
    echo "Staging directory $STAGING_BASE is not a plain directory; refusing to use it" >&2
    exit 1
fi
ensure_dir root root "$STAGING_MODE" "$STAGING_BASE"
staging=$(mktemp -d -- "$STAGING_BASE/$(basename "$archive")-$STAMP.XXXXXX")
# Probe the site again after extraction, when staging on a shared filesystem
# has already reduced the space available for the restore.
check_space() {
    python3 - "$1" "$2" "$3" <<'PY'
import os
import sys

target, size, multiplier = sys.argv[1:]
candidate = target
while not os.path.exists(candidate):
    candidate = os.path.dirname(candidate)
stat = os.statvfs(candidate)
free, required = stat.f_bavail * stat.f_frsize, int(int(size) * float(multiplier))
if free < required:
    raise SystemExit(f"INSUFFICIENT_DISK:{required}:{free} at {target}")
print(f"OK:{required}:{free} at {target}")
PY
}

if [ "$CHECK_DISK" = 1 ]; then
    archive_bytes=$(python3 - "$archive" <<'PY'
import sys
import tarfile

# Random access, not "r|gz": the stream reader stops after the first gzip member.
with tarfile.open(sys.argv[1], "r:*") as archive:
    print(sum(member.size for member in archive))
PY
)
    check_space "$staging" "$archive_bytes" 1
fi
tar -xzf "$archive" -C "$staging"
mapfile -t candidates < <(find "$staging" -mindepth 1 -maxdepth 1 -type d)
if [ "${#candidates[@]}" != 1 ]; then
    echo "Unable to determine snapshot directory inside $staging. Expected exactly one directory from the archive contents." >&2
    exit 1
fi
snapshot=${candidates[0]}
if [ ! -f "$snapshot/metadata.yml" ]; then
    echo "metadata.yml is missing from snapshot $snapshot" >&2
    exit 1
fi
# Line-based, so archives whose metadata.yml the role wrote unparsable
# (its extra_paths list) restore as well.
for field in "${REQUIRED_FIELDS[@]}"; do
    if ! grep -q "^$field:" "$snapshot/metadata.yml"; then
        echo "Metadata field '$field' is missing from metadata.yml" >&2
        exit 1
    fi
done
if [ "$ENFORCE_HOST" = 1 ]; then
    backup_host=$(sed -n 's/^host:[[:space:]]*//p' "$snapshot/metadata.yml" | head -n 1)
    backup_host=${backup_host%\"}
    backup_host=${backup_host#\"}
    if [ "$backup_host" != "$HOST_NAME" ]; then
        echo "Backup archive $(basename "$archive") was taken from host ${backup_host:-unknown}, which does not match current inventory host $HOST_NAME." >&2
        exit 1
    fi
fi
if [ "$VALIDATE" = 1 ]; then
    if [ ! -f "$snapshot/manifest.sha256" ]; then
        echo "manifest.sha256 is missing from $snapshot" >&2
        exit 1
    fi
    (
        cd "$snapshot"
        # sha256sum cuts a file name at a NUL byte, so such a record could check another file.
        if ! tr -d '\000' <manifest.sha256 | cmp -s - manifest.sha256; then
            echo "manifest.sha256 in $snapshot contains a NUL byte" >&2
            exit 1
        fi
        grep -avE '^[0-9a-f]{64}  \./manifest\.sha256$' manifest.sha256 | sha256sum --quiet --strict -c -
    )
fi

# A present entry must be a real directory: rsync would follow a symlink out
# of the snapshot. Only optional entries and the Thread/Matter extras may be
# missing.
check_snapshot_dir() {
    local path="$snapshot/$1" required=$2
    if [ -L "$path" ] || { [ -e "$path" ] && [ ! -d "$path" ]; }; then
        echo "Directory '$1' in the backup snapshot is a symlink or not a directory" >&2
        exit 1
    fi
    if [ "$required" = 1 ] && [ ! -d "$path" ]; then
        echo "Required directory '$1' is missing from the backup snapshot" >&2
        exit 1
    fi
}
empty_dirs="$snapshot/empty-directories"
if [ -L "$empty_dirs" ] || { [ -e "$empty_dirs" ] && [ ! -f "$empty_dirs" ]; }; then
    echo "Expected a regular empty-directories file in $snapshot" >&2
    exit 1
fi
copies=()
declare -A copied
skipped=()
site_excludes=()
plan_tree() {
    local name=$1 dest=$2 required=$3 first
    check_snapshot_dir "$name" "$required"
    if [ -d "$snapshot/$name" ]; then
        first=$(find "$snapshot/$name" -mindepth 1 -maxdepth 1 -print -quit)
        if [ -n "$first" ] || { [ -f "$empty_dirs" ] && grep -Fxq -- "$name" "$empty_dirs"; }; then
            copied[$name]=1
            copies+=("$name:$dest:$4:$5:$6")
            return
        fi
    fi
    echo "Skipping sync to $dest: no confirmed backup contents for $name."
    skipped+=("$dest")
}
for spec in "${DIRS[@]}"; do
    IFS=: read -r name dest optional <<<"$spec"
    plan_tree "$name" "$dest" "$((1 - optional))" "$OWNER" "$GROUP" 0750
done
for spec in "${EXTRAS[@]}"; do
    IFS=: read -r name dest owner group mode <<<"$spec"
    plan_tree "$name" "$dest" 0 "$owner" "$group" "$mode"
done
# A parent sync with --delete could erase a skipped nested tree, so that is refused.
# A rollback leaves a skipped tree below the site alone, also one the services
# created meanwhile; only one a parent copy can install is removed with the parent.
for path in "${skipped[@]}"; do
    nested=0
    for spec in "${copies[@]}"; do
        IFS=: read -r _ dest _ <<<"$spec"
        if [[ "$path/" != "$dest/"* && "$dest/" != "$path/"* ]]; then continue; fi
        nested=1
        if [ -e "$path" ] || [ -L "$path" ]; then
            echo "Cannot preserve $path while restoring overlapping directory $dest" >&2
            exit 1
        fi
    done
    if [ "$nested" = 1 ] || [[ "$path" != "$SITE/"* ]]; then continue; fi
    rel=${path#"$SITE/"}
    # Quote rsync wildcards in the literal path (chip factory is configurable).
    if [[ "$rel" == *['*?[']* ]]; then
        esc=$'\x5c'
        rel=${rel//"$esc"/"$esc$esc"}
        rel=${rel//\*/"$esc*"}
        rel=${rel//\?/"$esc?"}
        rel=${rel//\[/"$esc["}
    fi
    site_excludes+=(--exclude "/$rel")
done

# -- prepare ----------------------------------------------------------------
if [ "$CHECK_DISK" = 1 ]; then
    check_space "$SITE" "$archive_bytes" "$MULTIPLIER"
fi
if [ "$DRY_RUN" = 1 ]; then
    echo "Dry run enabled - skipping account, safety snapshot, service stop and file sync."
    exit 0
fi
# Only units systemd can start again are stopped. Every state is recorded before
# the first stop, which can change another unit. The reload drops definitions
# whose file is gone.
systemctl daemon-reload
managed_units=()
units=("$SERVICE")
if [ "$MANAGE_MATTER" = 1 ]; then units+=("$MATTER_SERVICE"); fi
if [ "$MANAGE_OTBR" = 1 ]; then units+=("$OTBR_SERVICE"); fi
for unit in "${units[@]}"; do
    available=$(unit_available "$unit")
    state=$(systemctl is-active "$unit") || true
    case "$available:$state" in
        0:inactive|0:failed|0:unknown) continue ;;
        1:active|1:activating|1:reloading|1:refreshing) resume_units=("$unit" "${resume_units[@]}") ;;
        # Starting Home Assistant pulls in Matter (Wants=), so these are stopped again.
        1:inactive|1:failed) idle_units+=("$unit") ;;
        0:*) echo "$unit is ${state:-in an unknown state} without a unit file and could not be started again. Stop it or reinstall its unit first." >&2; exit 1 ;;
        *) echo "Cannot determine activity for $unit ($state)" >&2; exit 1 ;;
    esac
    managed_units+=("$unit")
done
is_managed() { case " ${managed_units[*]} " in *" $1 "*) return 0 ;; *) return 1 ;; esac; }
# The role's account step, for a host without the account. An existing account
# keeps the shell and home the deploy gave it.
if ! getent group "$GROUP" >/dev/null; then groupadd --system "$GROUP"; fi
if ! getent passwd "$OWNER" >/dev/null; then
    useradd --system --gid "$GROUP" --home-dir "$(dirname "$SITE")" --create-home --shell /usr/sbin/nologin "$OWNER"
fi
if [ "$SAFETY" = 1 ]; then
    safety="$SITE.$SAFETY_PREFIX-$STAMP"
    safety_extra="$safety.extra"
    for path in "$safety" "$safety_extra"; do
        if [ -e "$path" ] || [ -L "$path" ]; then
            echo "$path already exists; refusing to overwrite a safety snapshot" >&2
            safety=""
            safety_extra=""
            exit 1
        fi
    done
    # The site's parent (the account's home) keeps the account's ownership.
    if [ ! -d "$(dirname "$SITE")" ]; then ensure_dir "$OWNER" "$GROUP" 0750 "$(dirname "$SITE")"; fi
    mkdir -m 0700 -- "$safety_extra"
    mkdir -p "$safety_extra/dirs" "$safety_extra/absent" "$safety_extra/system"
fi

preparing=1
for unit in "${managed_units[@]}"; do
    systemctl stop "$unit"
done
if [ "$SAFETY" = 1 ]; then
    for spec in "${EXTRAS[@]}"; do
        IFS=: read -r name dest _ <<<"$spec"
        if [ -z "${copied[$name]:-}" ]; then continue; fi
        if [ -e "$dest" ]; then rsync -a "$dest/" "$safety_extra/dirs/$name/"; else : >"$safety_extra/absent/$name"; fi
    done
    if [ "$SYSTEM_FILES" = 1 ]; then
        for path in "$UNIT_PATH" "$TRAEFIK_PATH"; do
            if [ -e "$path" ]; then cp -p -- "$path" "$safety_extra/system/$(basename "$path")"; fi
        done
    fi
    if [ -e "$SITE" ]; then
        ensure_dir "$OWNER" "$GROUP" 0750 "$safety"
        delete=()
        [ "$SAFETY_DELETE" = 1 ] && delete=(--delete)
        rsync -a "${delete[@]}" "$SITE/" "$safety/"
        echo "Created safety snapshot at $safety"
    else
        echo "Skipping the site's safety snapshot; $SITE does not exist."
    fi
    snapshot_ready=1
fi
preparing=0

# -- restore ----------------------------------------------------------------

rollback_failed() {
    failures=1
    echo "Rollback incomplete: $1" >&2
}

rollback() {
    if [ "$ROLLBACK" != 1 ]; then return 0; fi
    if [ "$snapshot_ready" != 1 ]; then
        echo "Rollback requested but no safety snapshot is available; skipping automatic rollback." >&2
        return 0
    fi
    rollback_status=incomplete
    local failures=0
    local spec name dest path saved reload=0 unit
    local held=0

    # A restore can introduce a unit that also needs stopping before recovery.
    # A unit that refused to stop may still write. Its state can lie in or
    # around any other restored directory (the paths are configurable), so no
    # state is copied back then; the snapshots stay for a manual recovery and
    # the independent steps (unit, route, starts) still run.
    for unit in "${units[@]}"; do
        case "$(systemctl is-active "$unit" || true)" in inactive | unknown) continue ;; esac
        systemctl stop "$unit" || { rollback_failed "stop $unit"; held=1; }
    done
    # --checksum: a file the restore or a writer changed can keep its size and
    # mtime, which rsync's quick check would take for unchanged.
    if [ "$held" = 1 ]; then
        rollback_failed "restore $SITE skipped while a service may still run"
    elif [ -d "$safety" ]; then
        ensure_dir "$OWNER" "$GROUP" 0750 "$SITE" && rsync -a --checksum --delete "${site_excludes[@]}" "$safety/" "$SITE/" || rollback_failed "restore $SITE"
        if [ "$FIX_OWNERSHIP" = 1 ]; then chown_tree "$OWNER" "$GROUP" "$SITE" || rollback_failed "ownership of $SITE"; fi
    elif [ -e "$SITE" ]; then
        rollback_failed "inspect newly created $SITE (no prior site snapshot)"
    fi
    for spec in "${DIRS[@]}"; do
        IFS=: read -r name dest _ <<<"$spec"
        if [ -z "${copied[$name]:-}" ]; then continue; fi
        case "$dest/" in "$SITE/"*) ;; *) rollback_failed "inspect $dest (outside site snapshot)" ;; esac
    done
    for spec in "${EXTRAS[@]}"; do
        IFS=: read -r name dest _ <<<"$spec"
        if [ -z "${copied[$name]:-}" ]; then continue; fi
        if [ "$held" = 1 ]; then
            rollback_failed "restore $dest skipped while a service may still run"
        elif [ -d "$safety_extra/dirs/$name" ]; then
            rsync -a --checksum --delete "$safety_extra/dirs/$name/" "$dest/" || rollback_failed "restore $dest"
        elif [ -e "$safety_extra/absent/$name" ]; then
            rm -rf -- "$dest" || rollback_failed "remove $dest"
        else
            rollback_failed "missing snapshot for $dest"
        fi
    done
    if [ "$SYSTEM_FILES" = 1 ]; then
        for path in "$UNIT_PATH" "$TRAEFIK_PATH"; do
            saved="$safety_extra/system/$(basename "$path")"
            if [ -e "$saved" ] && cmp -s "$saved" "$path"; then
                chown --reference="$saved" -- "$path" || rollback_failed "ownership of $path"
                chmod --reference="$saved" -- "$path" || rollback_failed "mode of $path"
                continue
            fi
            if [ ! -e "$saved" ] && [ ! -e "$path" ]; then continue; fi
            if [ "$path" = "$TRAEFIK_PATH" ] && ! "${ROUTE_GUARD[@]}"; then
                rollback_failed "restore $path (a Traefik transaction is active)"
                continue
            fi
            if [ -e "$saved" ]; then
                cp -p -- "$saved" "$path" || rollback_failed "restore $path"
            else
                rm -f -- "$path" || rollback_failed "remove $path"
            fi
            [ "$path" = "$UNIT_PATH" ] && reload=1
        done
        if [ "$reload" = 1 ]; then systemctl daemon-reload || rollback_failed "systemctl daemon-reload"; fi
    fi
    for unit in "${resume_units[@]}"; do
        systemctl start "$unit" && wait_active "$unit" || rollback_failed "start $unit"
    done
    for unit in "${idle_units[@]}"; do
        systemctl stop "$unit" || rollback_failed "stop $unit"
    done
    if [ "$failures" = 0 ]; then
        rollback_status=complete
        echo "Rollback completed using snapshot $safety"
    fi
}

restore_files() {
    local spec name dest owner group mode
    for spec in "${copies[@]}"; do
        IFS=: read -r name dest owner group mode <<<"$spec"
        ensure_dir "$owner" "$group" "$mode" "$dest"
        rsync -a --checksum --delete "$snapshot/$name/" "$dest/"
    done
    # The units need their configured directories even on a fresh host.
    for spec in "${DIRS[@]}"; do
        IFS=: read -r name dest _ <<<"$spec"
        if [ ! -e "$dest" ] && [ ! -L "$dest" ]; then ensure_dir "$OWNER" "$GROUP" 0750 "$dest"; fi
    done
    if [ "$SYSTEM_FILES" = 1 ]; then
        local reload=0
        if [ -e "$snapshot/homeassistant.service" ]; then
            cmp -s "$snapshot/homeassistant.service" "$UNIT_PATH" || reload=1
            copy_file root root 0644 "$snapshot/homeassistant.service" "$UNIT_PATH"
        fi
        if [ -e "$snapshot/homeassistant.traefik.yml" ] && ! cmp -s "$snapshot/homeassistant.traefik.yml" "$TRAEFIK_PATH"; then
            # Route writers wait for no Traefik transaction.
            "${ROUTE_GUARD[@]}"
            copy_file root root 0644 "$snapshot/homeassistant.traefik.yml" "$TRAEFIK_PATH"
        fi
        if [ "$reload" = 1 ]; then systemctl daemon-reload; fi
    fi
    if [ "$FIX_OWNERSHIP" = 1 ]; then chown_tree "$OWNER" "$GROUP" "$SITE"; fi
}

verify() {
    # The restore can have installed or replaced the unit file.
    systemctl daemon-reload
    local available
    available=$(unit_available "$SERVICE")
    if is_managed "$OTBR_SERVICE"; then
        systemctl start "$OTBR_SERVICE"
        wait_active "$OTBR_SERVICE"
    fi
    if is_managed "$MATTER_SERVICE"; then
        systemctl start "$MATTER_SERVICE"
        wait_active "$MATTER_SERVICE"
    fi
    if [ "$available" != 1 ]; then
        echo "Home Assistant systemd unit not found; skipping service start and health verification."
        return 0
    fi
    systemctl start "$SERVICE"
    wait_active "$SERVICE"
    if [ "$VERIFY_HTTP" = 1 ]; then
        local headers=("${HEALTH_HEADERS[@]}") forwarded=$FORWARDED_FOR attempt code
        if [ "$forwarded" = "@default-ipv4" ]; then
            # Ansible's ansible_default_ipv4.address | default('192.168.0.1').
            forwarded=$(ip -4 route get 8.8.8.8 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p' | head -n 1)
            forwarded=${forwarded:-192.168.0.1}
        fi
        [ -n "$forwarded" ] && headers+=(-H "X-Forwarded-For: $forwarded")
        [ -n "$FORWARDED_PROTO" ] && headers+=(-H "X-Forwarded-Proto: $FORWARDED_PROTO")
        for ((attempt = 0; attempt <= HEALTH_RETRIES; attempt++)); do
            code=$(curl -sL --max-time 10 -o /dev/null -w '%{http_code}' "${headers[@]}" "$HEALTH_URL" || true)
            [ "$code" = "$HEALTH_STATUS" ] && break
            if [ "$attempt" -ge "$HEALTH_RETRIES" ]; then
                echo "$HEALTH_URL answered $code, expected $HEALTH_STATUS" >&2
                return 1
            fi
            sleep "$HEALTH_DELAY"
        done
    fi
    successful=1
}

set +e
(
    set -e
    restore_files
    verify
    # Hand the outcome to the parent shell.
    echo "$successful" >"$staging/.successful"
)
failed=$?
set -e
if [ "$failed" = 0 ]; then
    successful=$(cat "$staging/.successful")
else
    # The role rolls back after a failed verification; a failure while the
    # files were copied rolls back the same way.
    rollback
    echo "Home Assistant restore failed; see previous errors." >&2
    exit 1
fi
