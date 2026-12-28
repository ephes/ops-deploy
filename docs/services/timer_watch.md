# timer_watch

A timer that stops, fails or hangs is silent: systemd says so only to somebody
who asks. `timer_watch` asks every ten minutes, writes one JSON report and
serves it for a Nyxmon check. It only reads; it never starts, stops or changes
another unit.

```python
from ops_deploy.services.timer_watch import (
    TimerWatchChecksConfig,
    TimerWatchConfig,
    deploy_timer_watch,
    deploy_timer_watch_checks,
    watch_rules,
)

cfg = TimerWatchConfig(
    secrets="secrets/example.yml",  # endpoint_password
    auth_user="nyxmon",
    httpd_rust_version="0.1.3",
    httpd_rust_sha256="...",
    timers={"site-backup": {}, "zpool-scrub@tank": {"max_runtime_hours": 30}},
    jobs={"cleanup": {"log": "/home/app/cleanup.log", "success": r"^Complete: ", "max_age_hours": 30}},
)
deploy_timer_watch(cfg, secrets)

# On the Nyxmon host: one check per watched host.
checks = TimerWatchChecksConfig(
    secrets="secrets/example.yml",
    checks=[
        {
            "service_name": "Timers",
            "name": "Timers example",
            "check_interval": 600,
            "auth_username": "nyxmon",
            "data": {
                "url": "http://example.invalid:9111/.well-known/timers",
                "checks": watch_rules(cfg.timers, cfg.jobs),
            },
        }
    ],
)
deploy_timer_watch_checks(checks, secrets)
```

## Which timers

Every enabled or active timer whose unit file lies in `unit_dirs` (default
`/etc/systemd/system`), so the operator's own and not the distribution's. A new
timer is watched from its first collection on.

`timers` lists the ones a rule names. Nyxmon's message carries the path of a
failed rule, not its value, so `watch_rules` makes one rule per listed timer
(`$.timers.<name>`). All others share `$.unlisted`, which holds the name and
problem of each; the message then only says that an unlisted timer has a
problem. A listed timer that is not installed or disabled is a problem too, so
take a removed timer off the list. A timer that is disabled and not listed is
left alone.

## What is a problem

| Problem | When |
|---|---|
| The last run failed | at once when the timer runs less often than every three hours (after two hours while the service's own `Restart=` still retries it); otherwise after two periods, at least 30 minutes, without a success |
| The timer fires, but the service does not start | for two hours; a unit it `Requires=` failed |
| Overdue | the run due after the last one is late by one period (30 minutes to 6 hours) on top of the timer's `RandomizedDelaySec` and `AccuracySec` |
| Running too long | longer than the service's own `TimeoutStartSec` plus a margin (10 minutes to 2 hours); without a limit, twelve periods (1 to 6 hours) |
| Enabled, but not active | for two hours |
| Listed, but missing or disabled | for two hours |
| The unit file cannot be loaded | at once |

A run that a condition skipped counts as a success. Since when
a timer has been failing or missing is kept in `state.json`, because systemd
forgets a unit's last result at a reboot. `*:0/5`, `Mon 05:00` or a monthly
schedule need no setting: the period and the due time come from
`systemd-analyze calendar` in the host's own time zone. Monotonic timers count
with `OnUnitActiveSec` and `OnUnitInactiveSec`.

`TimerPolicy` changes this for one timer: `max_runtime_hours`, `failing_hours`
(how long its last run may have failed) and `minor` (its rule only warns).

## Jobs without a unit

A cron job leaves nothing but its log. `jobs` checks the last success in it:
`success` with a group `time` (ISO 8601) dates itself; without one it must match
the log's last line, and the file's modification time counts. `<log>.1` is read
when the log itself has no such line yet, for example after a rotation. The
collector remembers the last success it saw, so a run in progress is no alarm,
and one failed run is none before `max_age_hours`.

## The report

`$.timers.<name>`, `$.jobs.<name>`: `"ok"` or what is wrong. `$.unlisted`:
`"none"` or a list. `$.unlisted_names`: the watched timers nobody listed.
`$.watched`: how many timers were looked at. `$.meta.age_seconds` comes from the
server; the rule on it fails after 40 minutes without a new report. One timer
that cannot be judged says `unreadable` and does not hide the others.

## What is installed

| Path | Purpose |
|---|---|
| `/usr/local/lib/timer-watch/timer_watch.py`, `/etc/timer-watch/config.json` | the collector and its settings |
| `timer-watch-collector.service`, `.timer` | every ten minutes, as root, with a read-only file system except for `site_path` |
| `/var/lib/timer-watch/{report,state}.json` | the report and the collector's memory |
| `timer-watch-endpoint.service` | [metrics-httpd](metrics_httpd.md) on port 9111, only reachable from the tailnet, with basic auth |

## Rollback

Remove the Nyxmon checks first, then stop and disable
`timer-watch-collector.timer` and `timer-watch-endpoint.service`. Nothing else
depends on them.
