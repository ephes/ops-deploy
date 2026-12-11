#!/usr/bin/env bash
set -euo pipefail

target="${1:?Usage: $0 <target_dataset> [recursive]}"
case "${2:-false}" in
  true) depth=(-r) ;;
  false) depth=(-d 0) ;;
  *) echo "Invalid recursive flag" >&2; exit 1 ;;
esac
log_tag="zfs-syncoid-abort-partial"

fail() {
  logger -t "${log_tag}" "$*"
  exit 1
}

# ZFS may return partial rows and an iteration diagnostic even on exit 0.
err=$(mktemp)
trap 'rm -f "${err}"' EXIT
status=0
rows=$(LC_ALL=C zfs list "${depth[@]}" -H -t filesystem,volume -o name,receive_resume_token "${target}" 2>"${err}") || status=$?
if (( status != 0 )) && [[ -z "${rows}" && "$(<"${err}")" == "cannot open '${target}': dataset does not exist" ]]; then
  exit 0  # Initial replication.
fi
if (( status != 0 )) || [[ -s "${err}" ]]; then
  fail "Cannot inspect partial receives on ${target}: $(<"${err}")"
fi

pending=()
found_target=false
while IFS= read -r row; do
  ds=${row%%$'\t'*}
  token=${row#*$'\t'}
  if [[ "${row}" != *$'\t'* || -z "${token}" || "${token}" == *[[:space:]]* ]]; then
    fail "Unreadable receive_resume_token inventory for ${target}"
  fi
  if [[ "${ds}" == "${target}" ]]; then
    found_target=true
  elif [[ "${2:-false}" != true || "${ds}" != "${target}/"* ]]; then
    fail "Unexpected dataset in inventory for ${target}"
  fi
  if [[ "${token}" != "-" ]]; then
    pending+=("${ds}")
  fi
done <<< "${rows}"
[[ "${found_target}" == true ]] || fail "Target ${target} missing from its inventory"

for ((i=0; i<${#pending[@]}; i++)); do
  ds=${pending[i]}
  logger -t "${log_tag}" "Aborting partial receive on ${ds}"
  zfs receive -A "${ds}" || fail "Failed to abort partial receive on ${ds}"
done
