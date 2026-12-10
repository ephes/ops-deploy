#!/usr/bin/env bash
set -euo pipefail

LOG_FILE="/var/log/mongodb/mongod.log"
PROC="/proc"
MAX_SIZE=$((500 * 1024 * 1024))

# True when mongod is stopped or its main process has LOG_FILE itself open.
log_is_open() {
  local pid fd
  pid=$(systemctl show -p MainPID --value mongod.service)
  [[ "${pid}" != 0 ]] || return 0
  for fd in "${PROC}/${pid}"/fd/*; do
    [[ "$(readlink "${fd}" 2>/dev/null)" == "${LOG_FILE}" ]] && return 0
  done
  return 1
}

# A rotation whose reopen signal never reached mongod leaves it writing to the
# renamed file, which no later rotation touches: reopen and verify.
if ! log_is_open; then
  echo "mongod does not write ${LOG_FILE}; reopening it" | logger -t mongodb-log-check
  # mongod would only rename an empty leftover; without it, it creates the file.
  if [[ -f "${LOG_FILE}" && ! -s "${LOG_FILE}" ]]; then
    rm -f -- "${LOG_FILE}"
  fi
  systemctl kill --signal=USR1 --kill-who=main mongod.service
  for _ in 1 2 3 4 5; do
    log_is_open && break
    sleep 1
  done
  if ! log_is_open; then
    echo "mongod did not reopen ${LOG_FILE}" | logger -t mongodb-log-check
    exit 1
  fi
fi

if [[ -f "${LOG_FILE}" ]]; then
  SIZE=$(stat -c%s "${LOG_FILE}")
  if [[ "${SIZE}" -gt "${MAX_SIZE}" ]]; then
    echo "MongoDB log larger than 500MB ($((SIZE / 1024 / 1024))MB)" | logger -t mongodb-log-check
    exec /usr/sbin/logrotate -f "/etc/logrotate.d/mongodb"
  fi
fi
