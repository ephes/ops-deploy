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

# ZFS can report an iteration error on stderr and still exit 0 with partial
# output, so any diagnostic makes a listing unusable.
zfs_err=$(mktemp)
trap 'rm -f "${zfs_err}"' EXIT
_zfs_read() {
  local output status=0
  output=$(zfs "$@" 2>"${zfs_err}") || status=$?
  printf '%s' "${output}"
  [[ ${status} -eq 0 && ! -s "${zfs_err}" ]]
}
# One literal snapshot name: no ranges, lists or other destroy syntax.
snap_re='^[A-Za-z0-9_.: -]+$'

# Only an exact missing-dataset diagnostic permits skipping a pair.
_dataset_exists() {
  local ds="$1" probe status=0
  probe=$(LC_ALL=C zfs list -H -o name "${ds}" 2>"${zfs_err}") || status=$?
  if (( status == 0 )) && [[ ! -s "${zfs_err}" ]]; then
    [[ "${probe}" == "${ds}" ]] || fail "Unexpected dataset inventory for ${ds}"
    return 0
  fi
  if (( status != 0 )) && [[ -z "${probe}" && "$(<"${zfs_err}")" == "cannot open '${ds}': dataset does not exist" ]]; then
    logger -t "${log_tag}" "Dataset ${ds} not found; skipping."
    return 1
  fi
  fail "Cannot check dataset ${ds}: $(<"${zfs_err}")"
}

destroy_plan=()
declare -A destroy_reason=()
_plan_dataset() {
  local src_ds="$1" tgt_ds="$2" ds rows src_rows tgt_rows row full_name name guid i
  local last_common_idx=-1
  local -A source_guids=()
  local -a target_names=()

  if [[ "${src_ds}" != "${source_dataset}" ]]; then
    _dataset_exists "${src_ds}" || return 0
  fi
  # Target first: a snapshot that a concurrent send creates on both sides after
  # this point is then absent from the target inventory, never target-only.
  tgt_rows=$(_zfs_read list -H -p -d 1 -t snapshot -o name,guid -s creation "${tgt_ds}") ||
    fail "Cannot list snapshots of ${tgt_ds}: $(<"${zfs_err}")"
  src_rows=$(_zfs_read list -H -p -d 1 -t snapshot -o name,guid -s creation "${src_ds}") ||
    fail "Cannot list snapshots of ${src_ds}: $(<"${zfs_err}")"
  for ds in "${src_ds}" "${tgt_ds}"; do
    rows=${src_rows}
    [[ "${ds}" == "${src_ds}" ]] || rows=${tgt_rows}
    [[ -n "${rows}" ]] || continue

    while IFS= read -r row; do
      full_name=${row%%$'\t'*}
      name=${full_name#*@}
      guid=${row#*$'\t'}
      if [[ "${full_name}" != "${ds}@${name}" || ! "${name}" =~ ${snap_re} || ! "${guid}" =~ ^[0-9]+$ ]]; then
        fail "Invalid snapshot name or GUID in inventory for ${ds}"
      fi
      if [[ "${ds}" == "${src_ds}" ]]; then
        # A snapshot an earlier pair of an overlapping job will destroy is no anchor.
        [[ -n "${destroy_reason[${full_name}]:-}" ]] || source_guids["${name}"]=${guid}
      else
        if [[ "${source_guids[${name}]:-}" == "${guid}" ]]; then
          last_common_idx=${#target_names[@]}
        elif [[ -n "${source_guids[${name}]:-}" ]]; then
          destroy_plan+=("${full_name}")
          destroy_reason["${full_name}"]=conflicting
        fi
        target_names+=("${name}")
      fi
    done <<< "${rows}"
  done

  if _is_true "${prune_target_only}"; then
    if (( last_common_idx < 0 )); then
      logger -t "${log_tag}" "No common snapshot found for ${tgt_ds}; skipping target-only pruning"
      return
    fi
    for ((i=last_common_idx+1; i<${#target_names[@]}; i++)); do
      name=${target_names[i]}
      if [[ -z "${source_guids[${name}]:-}" ]]; then
        full_name="${tgt_ds}@${name}"
        destroy_plan+=("${full_name}")
        destroy_reason["${full_name}"]=target-only
      fi
    done
  fi
}

_dataset_exists "${target_dataset}" || exit 0

datasets=${target_dataset}
if _is_true "${recursive}"; then
  datasets=$(_zfs_read list -r -H -t filesystem,volume -o name "${target_dataset}") ||
    fail "Cannot enumerate datasets under ${target_dataset}: $(<"${zfs_err}")"
  [[ "${datasets%%$'\n'*}" == "${target_dataset}" ]] || fail "Missing root dataset ${target_dataset}"
fi
while IFS= read -r tgt_ds; do
  [[ "${tgt_ds}" == "${target_dataset}" || "${tgt_ds}" == "${target_dataset}/"?* ]] ||
    fail "Unexpected dataset in inventory for ${target_dataset}"
  _plan_dataset "${source_dataset}${tgt_ds#${target_dataset}}" "${tgt_ds}"
done <<< "${datasets}"

for full_name in "${destroy_plan[@]}"; do
  logger -t "${log_tag}" "Destroying ${destroy_reason[${full_name}]} snapshot ${full_name}"
  zfs destroy "${full_name}" || fail "Failed to destroy ${full_name}"
done
