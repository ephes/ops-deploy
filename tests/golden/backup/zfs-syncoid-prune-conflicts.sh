#!/usr/bin/env bash
set -euo pipefail

source_dataset="${1:-}"
target_dataset="${2:-}"
recursive="${3:-false}"
prune_target_only="${4:-false}"
log_tag="zfs-syncoid-prune"

if [[ -z "${source_dataset}" || -z "${target_dataset}" ]]; then
  logger -t "${log_tag}" "Usage: ${0} <source_dataset> <target_dataset>"
  exit 1
fi

_is_true() {
  case "${1}" in
    1|true|TRUE|True|yes|YES|on|ON) return 0 ;;
    *) return 1 ;;
  esac
}

fail() {
  logger -t "${log_tag}" "$*"
  exit 1
}

_process_dataset() {
  local src_ds="$1" tgt_ds="$2" ds rows row full_name name guid i
  local last_common_idx=-1
  local -A source_guids=()
  local -a target_names=() conflicts=()

  for ds in "${src_ds}" "${tgt_ds}"; do
    if ! rows=$(LC_ALL=C zfs list -H -p -d 1 -t snapshot -o name,guid -s creation "${ds}" 2>&1); then
      if [[ "${ds}" == "${src_ds}" && "${ds}" != "${source_dataset}" &&
            "${rows}" == "cannot open '${ds}': dataset does not exist" ]]; then
        logger -t "${log_tag}" "Source child ${ds} no longer exists; skipping ${tgt_ds}."
        return
      fi
      fail "Cannot list snapshots of ${ds}: ${rows}"
    fi
    [[ -n "${rows}" ]] || continue

    while IFS= read -r row; do
      full_name=${row%%$'\t'*}
      name=${full_name#*@}
      guid=${row#*$'\t'}
      if [[ "${full_name}" != "${ds}@"?* || ! "${guid}" =~ ^[0-9]+$ ]]; then
        fail "Invalid snapshot name or GUID in inventory for ${ds}"
      fi
      if [[ "${ds}" == "${src_ds}" ]]; then
        source_guids["${name}"]=${guid}
      else
        if [[ "${source_guids[${name}]:-}" == "${guid}" ]]; then
          last_common_idx=${#target_names[@]}
        elif [[ -n "${source_guids[${name}]:-}" ]]; then
          conflicts+=("${full_name}")
        fi
        target_names+=("${name}")
      fi
    done <<< "${rows}"
  done

  for full_name in "${conflicts[@]}"; do
    logger -t "${log_tag}" "Destroying conflicting snapshot ${full_name}"
    zfs destroy "${full_name}" || fail "Failed to destroy ${full_name}"
  done
  if _is_true "${prune_target_only}"; then
    if (( last_common_idx < 0 )); then
      logger -t "${log_tag}" "No common snapshot found for ${tgt_ds}; skipping target-only pruning"
      return
    fi
    for ((i=last_common_idx+1; i<${#target_names[@]}; i++)); do
      name=${target_names[i]}
      if [[ -z "${source_guids[${name}]:-}" ]]; then
        logger -t "${log_tag}" "Destroying target-only snapshot ${tgt_ds}@${name} (newer than last common)"
        zfs destroy "${tgt_ds}@${name}" || fail "Failed to destroy ${tgt_ds}@${name}"
      fi
    done
  fi
}

# ZFS returns the same exit status for an absent target and for read errors.
if ! probe=$(LC_ALL=C zfs list -H -o name "${target_dataset}" 2>&1); then
  if [[ "${probe}" == "cannot open '${target_dataset}': dataset does not exist" ]]; then
    logger -t "${log_tag}" "Target dataset ${target_dataset} not found; skipping."
    exit 0
  fi
  fail "Cannot check target ${target_dataset}: ${probe}"
fi
[[ "${probe}" == "${target_dataset}" ]] || fail "Unexpected target inventory for ${target_dataset}"

datasets=${target_dataset}
if _is_true "${recursive}"; then
  datasets=$(zfs list -r -H -t filesystem,volume -o name "${target_dataset}") ||
    fail "Cannot enumerate datasets under ${target_dataset}"
  [[ "${datasets%%$'\n'*}" == "${target_dataset}" ]] || fail "Missing root dataset ${target_dataset}"
fi
while IFS= read -r tgt_ds; do
  [[ "${tgt_ds}" == "${target_dataset}" || "${tgt_ds}" == "${target_dataset}/"?* ]] ||
    fail "Unexpected dataset in inventory for ${target_dataset}"
  _process_dataset "${source_dataset}${tgt_ds#${target_dataset}}" "${tgt_ds}"
done <<< "${datasets}"
