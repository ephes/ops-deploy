#!/bin/bash
# After every start of Zulip's RabbitMQ: the one user, with the password from zulip-secrets.conf.
# Passwords go over stdin. Managed by ops-deploy (zulip service), do not edit.
set -euo pipefail
ctl() { /usr/lib/rabbitmq/bin/rabbitmqctl -q "$@"; }
password=$(sed -n 's/^rabbitmq_password = //p' /etc/zulip/zulip-secrets.conf)
[ -n "$password" ]
ctl await_startup --timeout 120
if ctl list_users --no-table-headers | cut -f1 | grep -qx guest; then ctl delete_user guest; fi
if ctl list_users --no-table-headers | cut -f1 | grep -qx zulip; then
    ctl authenticate_user zulip <<<"$password" >/dev/null 2>&1 || ctl change_password zulip <<<"$password" >/dev/null
else
    ctl add_user zulip <<<"$password" >/dev/null
fi
ctl set_permissions -p / zulip '.*' '.*' '.*'
