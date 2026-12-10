#!/usr/bin/env bash
set -euo pipefail

LOG_FILE="/var/log/mongodb/mongod.log"
PROC="/proc"
MAX_SIZE=$((500 * 1024 * 1024))

# How mongod's main process holds its log: "open" (LOG_FILE itself, by device
# and inode), "stranded" (only a renamed or deleted mongod.log), "none" (no log
# descriptor, e.g. while starting) or "stopped". Exits when it cannot tell.
log_state() {
  local pid fd target id want state=none fds
  pid=$(systemctl show -p MainPID --value mongod.service) || exit 1
  if ! [[ "${pid}" =~ ^[0-9]+$ ]]; then
    echo "unexpected MainPID of mongod.service: ${pid}" >&2
    exit 1
  fi
  if [[ "${pid}" == 0 ]]; then
    echo stopped
    return
  fi
  if ! [[ -d "${PROC}/${pid}/fd" ]]; then
    echo "cannot inspect the descriptors of mongod (PID ${pid})" >&2
    exit 1
  fi
  want=$(stat -L -c %d:%i "${LOG_FILE}" 2>/dev/null) || want=""
  fds=("${PROC}/${pid}"/fd/*)
  if ! [[ -L "${fds[0]}" ]]; then
    echo "cannot list the descriptors of mongod (PID ${pid})" >&2
    exit 1
  fi
  for fd in "${fds[@]}"; do
    # A descriptor closed meanwhile is skipped; any other lookup error fails.
    if ! target=$(readlink "${fd}" 2>/dev/null) || ! id=$(stat -L -c %d:%i "${fd}" 2>/dev/null); then
      [[ -L "${fd}" ]] || continue
      echo "cannot inspect ${fd} of mongod" >&2
      exit 1
    fi
    if [[ -n "${want}" && "${id}" == "${want}" ]]; then
      echo open
      return
    fi
    case "${target}" in
      */mongod.log.* | */"mongod.log (deleted)") state=stranded ;;
    esac
  done
  echo "${state}"
}

# A rotation whose reopen signal never reached mongod leaves it writing the
# renamed file, which no later rotation touches: reopen and verify. MongoDB
# renames a leftover mongod.log itself, so nothing is deleted here.
state=$(log_state)
if [[ "${state}" == stranded ]]; then
  echo "mongod does not write ${LOG_FILE}; reopening it" | logger -t mongodb-log-check
  systemctl kill --signal=USR1 --kill-who=main mongod.service
  for _ in 1 2 3 4 5; do
    sleep 1
    state=$(log_state)
    if [[ "${state}" == open ]]; then
      break
    fi
  done
  if [[ "${state}" != open ]]; then
    echo "mongod did not reopen ${LOG_FILE} (${state})" | logger -t mongodb-log-check
    exit 1
  fi
fi

# Forced rotation signals mongod too: only while it writes the log itself.
if [[ "${state}" == open && -f "${LOG_FILE}" ]]; then
  SIZE=$(stat -c%s "${LOG_FILE}")
  if [[ "${SIZE}" -gt "${MAX_SIZE}" ]]; then
    echo "MongoDB log larger than 500MB ($((SIZE / 1024 / 1024))MB)" | logger -t mongodb-log-check
    exec /usr/sbin/logrotate -f "/etc/logrotate.d/mongodb"
  fi
fi
