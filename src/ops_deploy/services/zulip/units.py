"""The systemd units of Zulip: what supervisor and cron do in Zulip's own installation."""

from __future__ import annotations

from dataclasses import dataclass

CURRENT = "/home/zulip/deployments/current"
BIN = f"{CURRENT}/.ops-deploy/bin"
MANAGE = f"{CURRENT}/.venv/bin/python manage.py"
WITH_SECRET = f"{CURRENT}/puppet/zulip/files/secret-env-wrapper"
# Belongs to systemd: requests wait here while Django restarts.
SOCKET = "zulip-web.socket"
FIREWALL = "zulip-firewall.service"
REDIS_PORT = 6380
EPMD_PORT = 4370
RABBITMQ_DIST_PORT = 25673
# Everything Zulip's processes listen on, besides the port of its nginx. All on loopback.
INTERNAL_PORTS = (REDIS_PORT, EPMD_PORT, RABBITMQ_DIST_PORT, 5672, 9800, 9900, 9292, 4750, 9700, 9790)

QUEUES = (
    "deferred_work digest_emails email_mirror embed_links embedded_bots email_senders deferred_email_senders "
    "missedmessage_emails missedmessage_mobile_notifications outgoing_webhooks thumbnail user_activity "
    "user_activity_interval"
)


@dataclass(frozen=True)
class Unit:
    name: str
    description: str
    command: str
    memory: str
    type: str = "simple"
    # Uses the database and starts after the instances of Redis, memcached and RabbitMQ.
    app: bool = False
    lines: tuple[str, ...] = ()
    unit_lines: tuple[str, ...] = ()


UNITS = (
    Unit("zulip-redis", "own Redis", "/usr/bin/redis-server /etc/zulip/redis.conf", "256M", type="notify"),
    Unit(
        "zulip-memcached",
        "own memcached, on a socket only",
        "/usr/bin/memcached -m 128 -s /run/zulip/memcached.sock -a 0700",
        "256M",
    ),
    Unit(
        "zulip-rabbitmq",
        "own RabbitMQ",
        "/usr/lib/rabbitmq/bin/rabbitmq-server",
        "768M",
        type="notify",
        lines=(
            "NotifyAccess=all",
            "TimeoutStartSec=300",
            "LimitNOFILE=65536",
            "Environment=RABBITMQ_NODENAME=zulip@localhost RABBITMQ_MNESIA_BASE=/home/zulip/rabbitmq/db "
            "RABBITMQ_LOG_BASE=/var/log/zulip/rabbitmq RABBITMQ_LOGS=- RABBITMQ_CONFIG_FILE=/etc/zulip/rabbitmq "
            "RABBITMQ_ENABLED_PLUGINS_FILE=/etc/zulip/rabbitmq-plugins RABBITMQ_CONF_ENV_FILE=/dev/null",
            f"Environment=ERL_EPMD_ADDRESS=127.0.0.1 ERL_EPMD_PORT={EPMD_PORT} RABBITMQ_DIST_PORT={RABBITMQ_DIST_PORT}",
            "ExecStartPost=/usr/local/lib/zulip-release/rabbitmq-user.sh",
        ),
    ),
    Unit(
        "zulip-smokescreen",
        "proxy for requests to other servers",
        f"{BIN}/smokescreen --listen-ip 127.0.0.1",
        "256M",
    ),
    Unit(
        "zulip-camo",
        "proxy for pictures from other servers",
        f'{WITH_SECRET} GOCAMO_HMAC=camo_key {BIN}/go-camo --listen=127.0.0.1:9292 -H "X-Frame-Options: DENY" '
        "--allow-content-video --server-name go-camo",
        "256M",
        lines=("Environment=HTTP_PROXY=http://127.0.0.1:4750 HTTPS_PROXY=http://127.0.0.1:4750",),
        unit_lines=("After=zulip-smokescreen.service",),
    ),
    Unit(
        "zulip-katex",
        "formulas",
        f"{WITH_SECRET} SHARED_SECRET=shared_secret {BIN}/node "
        "/home/zulip/prod-static/webpack-bundles/katex_server.js 9700",
        "512M",
        lines=("Environment=NODE_ENV=production",),
    ),
    Unit(
        "zulip-avatars",
        "gives nginx the pictures of the private avatar bucket",
        "/usr/bin/rclone serve http avatars:${AVATARS_BUCKET} --addr 127.0.0.1:9790 --read-only --config /dev/null "
        "--dir-cache-time 5s --vfs-cache-mode off",
        "256M",
        lines=("EnvironmentFile=/etc/zulip/avatars.env",),
    ),
    Unit(
        "zulip-web",
        # Not Granian: it has no time limit for a request, so two that hang take Zulip down.
        "Django behind Gunicorn",
        f"{CURRENT}/.venv/bin/gunicorn --workers 2 --timeout 55 --graceful-timeout 30 --backlog 128 "
        "--forwarder-headers= --limit-request-line 8190 --limit-request-field_size 32768 zproject.wsgi:application",
        "1536M",
        type="notify",
        app=True,
        lines=("KillMode=mixed", "TimeoutStopSec=60", "ExecReload=/bin/kill -HUP $MAINPID"),
        unit_lines=(f"Requires={SOCKET}",),
    ),
    Unit(
        "zulip-tornado",
        "messages the moment they are sent",
        f"{MANAGE} runtornado 127.0.0.1:9800 --skip-checks",
        "1G",
        app=True,
        lines=("TimeoutStopSec=30",),
    ),
    Unit("zulip-tusd", "uploads", f"{MANAGE} runtusd 127.0.0.1:9900", "512M", app=True),
    Unit(
        "zulip-workers",
        "work in the background, one process with many threads",
        f"{MANAGE} process_queue --multi_threaded {QUEUES} --skip-checks",
        "1536M",
        app=True,
        lines=("Nice=10", "TimeoutStopSec=30"),
    ),
    Unit(
        "zulip-fts",
        "search index",
        f"{CURRENT}/.venv/bin/python puppet/zulip/files/postgresql/process_fts_updates --quiet",
        "256M",
        app=True,
    ),
    Unit("zulip-scheduled-messages", "scheduled messages", f"{MANAGE} deliver_scheduled_messages", "512M", app=True),
    Unit("zulip-scheduled-emails", "scheduled mails", f"{MANAGE} deliver_scheduled_emails", "512M", app=True),
    Unit(
        "zulip-nginx",
        "own nginx on loopback, which sees its own files in /etc/nginx",
        '/usr/sbin/nginx -g "daemon off;"',
        "512M",
        lines=(
            "BindReadOnlyPaths=/home/zulip/nginx:/etc/nginx",
            "BindPaths=/var/log/zulip/nginx:/var/log/nginx",
            "ExecReload=/bin/kill -HUP $MAINPID",
            "KillSignal=SIGQUIT",
            "TimeoutStopSec=15",
            "LimitNOFILE=65536",
        ),
    ),
    # One run of a management command; the timers below start it. The command is in TASKS.
    Unit(
        "zulip-manage@",
        "task %i",
        f"{MANAGE} $COMMAND",
        "1G",
        type="oneshot",
        app=True,
        lines=("EnvironmentFile=/etc/zulip/tasks/%i", "Nice=10"),
    ),
)
SERVICES = tuple(f"{unit.name}.service" for unit in UNITS if not unit.name.endswith("@"))

# Name -> (management command, schedule): puppet/zulip/manifests/app_frontend_once.pp of the release, without the
# mails and the push statistics.
TASKS = {
    "analytics": ("update_analytics_counts", "*-*-* *:05"),
    "announcements": ("send_zulip_update_announcements", "*-*-* *:47"),
    "archive": ("archive_messages", "06:00"),
    "attachments": ("delete_old_unclaimed_attachments -f", "05:00"),
    "channel-active": ("update_channel_recently_active_status", "Sun 05:00"),
    "clearsessions": ("clearsessions", "22:22"),
    "full-members": ("promote_new_full_members", "*-*-* *:35"),
    "soft-deactivate": ("soft_deactivate_users -d", "05:10"),
    "subscriber-counts": ("update_subscriber_counts", "06:10"),
}
TIMERS = tuple(f"zulip-{name}.timer" for name in TASKS)
