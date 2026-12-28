# OS apt maintenance

`ops_deploy.services.os_apt_maintenance` ports the host-local maintenance runner,
weekly maintenance timer, daily index-refresh timer and authenticated state
endpoint from the `os_apt_maintenance` role. A separate Nyxmon deployment retains
the original orchestration playbook's check-update semantics.

```python
from ops_deploy.services.os_apt_maintenance import (
    OsAptMaintenanceConfig,
    deploy_os_apt_maintenance,
)

config = OsAptMaintenanceConfig(
    host_id="example-host",
    auth_user="nyxmon",
    secrets="secrets/example.yml",
    httpd_rust_version="0.1.3",
    httpd_rust_sha256="190c89c48d2fd270f876aec8142ac96e97ea5f764e7af7d3afb8f5e549cc3d76",
)
# Prepared SecretValues must provide endpoint_password.
deploy_os_apt_maintenance(cfg=config, secrets=prepared_secrets)
```

## Ownership and repeat behavior

The deploy manages the maintenance/HTTP scripts, five systemd units, endpoint
credentials and account, the state directory's ownership and permissions, and
the endpoint implementation selection. Dependencies are installed as present;
it does not request package upgrades. It does not manage unattended-upgrades,
apt sources or `/etc/apt` security policy.

An existing `state.json` is retained. Missing state is initialized through the
runner's `--init-state`, then the original first-deploy maintenance run occurs
when `run_on_first_deploy` is true. `run_on_deploy` explicitly requests a run
even with existing state. A failure to determine whether state exists fails
before initialization or a maintenance run. Automatic reboot defaults to false.

The weekly runner takes the maintenance lock before reading or writing state.
If the lock is busy, the runner skips APT, logs the skip to stderr (the systemd
journal), and exits with 75. The endpoint continues to show the lock holder's
result, including its completion time, steps, error and last success. Existing
`last_skipped_*` fields retain their historical values. A completed weekly run
returns zero on success or the failed step's exit code on failure. The daily
refresh skips a busy lock with exit zero and a journal message. Initialization
waits for the lock and creates the placeholder only if state is still missing.

The weekly service records its systemd `INVOCATION_ID` in `invocation_id`.
If the service ends with its own status still `running` (for example after a
signal or start timeout), the stop hook takes the same lock and records
`last_status=failed`, the finish time and systemd's result in `last_error`.
The endpoint then returns `summary.overall_ok=false` even after a recent
success. The previous success time and all recorded steps remain available.
A completed run, a different invocation and older state without an ID are
left intact. If an index refresh holds the lock for more than a minute, the stop
hook records the failure without it. The refresh leaves the run's result alone, and a
maintenance run replaces it with its own after taking the lock.

Unlike the Ansible role's unconditional daemon reloads, systemd reloads only
when a unit or implementation drop-in changes. A changed timer restarts that
timer; changed endpoint code, credentials, unit or implementation restarts the
endpoint once. A converged host with existing state runs no apt maintenance and
requests no managed file change, daemon reload or restart. Disabling refresh
stops/disables its timer and removes its units. Setting `enabled=false` skips
host resource management while retaining the playbook's endpoint URL pre-task.

Each attempted weekly step records the last 4,000 characters of stdout and stderr
in `stdout_tail` and `stderr_tail`. Invalid UTF-8 bytes appear as replacement
characters. A timeout records exit code 124, the elapsed time and the output
captured up to the deadline.

## Reboot status

The weekly runner compares the running release with installed kernel images
after the APT steps. It recognizes Debian and Ubuntu ABI numbers and Debian 13
releases such as `6.12.113+deb13-cloud-amd64`. Removed images and unversioned
metapackages do not contribute a version. A newer installed image adds
`stale_kernel` to `reboot_required_details.reasons`; the details identify the
running release, its version and the newest installed version. The
`/var/run/reboot-required` marker independently adds `reboot_required_flag`.
Either reason sets both `reboot_required` and `summary.reboot_required`.
If a package update replaces the kernel image under the same release name,
the release comparison cannot detect that update.

`reboot_required_since_epoch` says since when a reboot has been pending, and
`reboot_overdue` whether that is 14 days or more. The Nyxmon check warns on
`reboot_overdue`, not on `reboot_required`: a reboot in the days after an
update is routine. The first run that sees the pending reboot takes the
marker's modification time (or its own time without a marker); later updates,
which touch the marker again, do not move it. A reboot starts anew. The daily
refresh updates both fields, so the 14 days do not wait for the weekly run,
and keeps the state file's modification time, which the endpoint reads as the
time of the last maintenance run. The endpoint's unit
updates them as well before it starts (`ExecStartPre`, as root, no apt), so an
overdue reboot is settled as soon as the host is back. A failed kernel comparison leaves the age
of a reboot noted before as it is. A deploy adds the fields to the state of an
older runner (`--update-reboot-age`, no apt). Nyxmon treats a missing field as
a failed rule, so update every host before the checks.

The weekly observation is recorded in `reboot_required_details.kernel_check`.
`compared` means the versions were compared. `no-dpkg-kernels` means the
query matched no packages (exit 1) or returned no installed, versioned image.
A failed query, timeout or unreadable running version records `error` and a
diagnostic in `kernel_check_error`. Both endpoints report
`summary.overall_ok=false` and Nyxmon warns until a new measurement succeeds.
The error alone does not request a reboot. The endpoints continue to serve
older state files without these fields using their previous health criteria.

Update the ops-control pin to a metrics-httpd
artifact containing this change before enabling the Nyxmon check. Version 0.1.2
drops the diagnostic and can report a failed measurement as healthy. Apply the
updated runner and endpoint on one maintenance host first.

On a host pinned to an older boot entry, `stale_kernel` persists while that
kernel runs. Follow the host's supervised kernel trial procedure. Automatic
reboot requires both a successful maintenance run and explicit opt-in. The
runner saves the APT success before requesting a reboot. If shutdown stops
the runner during that request, `auto_reboot_result` remains null. If the
request returns an error, the runner records the error and marks the run failed.

## Recovering from a partial index download

Both index updates use `APT::Update::Error-Mode=any`. If a mirror is unavailable,
the weekly run records a failed `update_cache` step, preserves the last successful
maintenance time and stops before upgrading packages. With `update_cache=false`
the weekly run skips that check. The daily refresh reports failure through its
own systemd unit and leaves the weekly result untouched. Its journal line
names the exit code (124 on timeout), the timeout reason if any and the last
captured stderr output, or stdout when stderr is empty.

After the mirror recovers, wait for the corresponding timer or retry the failed
unit with `systemctl start os-apt-maintenance.service` (full weekly maintenance)
or `systemctl start os-apt-maintenance-refresh.service` (index refresh only).
Use the configured unit name if it differs from the default.

## Configuration

The defaults follow the orchestration playbook's weekly policy, rather than
the role's standalone daily-maintenance defaults.

| Fields | Defaults / purpose |
| --- | --- |
| `host_id`, `auth_user`, `secrets` | Required host identity, non-placeholder HTTP user and secret reference. |
| `enabled` | `true`; manage host resources. |
| `state_dir`, `state_file` | `/var/lib/os-apt-maintenance`; file defaults to `state_dir/state.json`. |
| `lock_file`, `script_path` | `/run/os-apt-maintenance.lock`, `/usr/local/sbin/os-apt-maintenance`. |
| `maintenance_service_name` | `os-apt-maintenance`. |
| `update_cache`, `dist_upgrade`, `autoremove`, `autoclean` | `true`; actions of the scheduled runner, not actions of a converged deploy. |
| `auto_reboot`, `run_on_deploy`, `run_on_first_deploy` | `false`, `false`, `true`. |
| `apt_get_path`, `systemctl_path` | `/usr/bin/apt-get`, `/usr/bin/systemctl`; explicit executable overrides also support owned fixtures. |
| `command_timeout`, `freshness_max_age_seconds` | `7200`, `1209600` seconds. |
| `timer_on_calendar`, `timer_randomized_delay_sec`, `timer_accuracy_sec` | `Sun *-*-* 04:00:00`, `4h`, `1h`. |
| `timer_enabled`, `timer_persistent`, `timer_state` | `true`, `true`, `started`. |
| `refresh_enabled`, `refresh_service_name` | `true`, `os-apt-maintenance-refresh`. |
| `refresh_timer_on_calendar`, `refresh_timer_randomized_delay_sec`, `refresh_timer_accuracy_sec` | `*-*-* 06:00:00`, `1h`, `10m`. |
| `refresh_timer_enabled`, `refresh_timer_persistent`, `refresh_timer_state` | `true`, `true`, `started`. |
| `refresh_command_timeout` | `900` seconds. |
| `service_name`, `bind`, `port`, `path` | `os-apt-maintenance-endpoint`, host's own `tailscale ip --4`, `9106`, `/.well-known/os-apt-maintenance`. |
| `user`, `group` | `metrics`; group defaults to user. |
| `htpasswd_dir`, `htpasswd_file` | `/etc/os-apt-maintenance-endpoint`; credential file defaults to that directory's `htpasswd`. |
| `endpoint_timeout`, `endpoint_state_max_age_seconds` | `10`, `1296000` seconds. |
| `ip_allow` | `100.64.0.0/10`, with localhost allowed by the unit. |
| `maintenance_packages`, `packages` | `python3`; endpoint adds `apache2-utils`. |
| `httpd_rust_version`, `httpd_rust_sha256` | The [metrics-httpd](metrics_httpd.md) release that serves the endpoint; required. |

The optional `on_endpoint` callback receives the endpoint URL during planning,
after the host's bind is resolved. It permits orchestration to retain the
original pre-task fact even when later endpoint work fails.

## Nyxmon checks

`OsAptNyxmonConfig` and `deploy_os_apt_maintenance_nyxmon` accept a fixed-order
list of `{display_name, url}` targets. Defaults are user `nyxmon`, database
`/home/nyxmon/site/db.sqlite3`, service `OS package maintenance`, check interval
3600 seconds and auth user `nyxmon`. The secret is `endpoint_password`.

Only type, URL, interval and normalized data determine whether a named check
needs an update. A current manually disabled check remains disabled. A real
update re-enables it but preserves status, schedule and processing fields.
Missing checks begin idle; unrelated checks are untouched. No new 0600 guard or
processing refusal is introduced. An absent database skips provisioning as in
the playbook.

The comparison probe reads only the named checks and returns digests. Passwords
are sent only through masked stdin when an upsert is needed. Skipping an upsert
means zero managed row changes; SQLite reader bookkeeping is not a global
zero-I/O guarantee.

If an active refresh timer’s unit files have already been removed outside the
deploy, stopping it can succeed before systemd’s disable command reports a
missing unit. The role and port both tolerate that error; the combined pyinfra
operation may report failed/unchanged despite the physical stop. Ansible’s
unconditional reload and pyinfra’s conditional reload leave different cached
unit metadata in this damaged state. This is a separately recorded fault,
not a healthy zero-change repeat. Restoring the declared configuration recovers
the units; normal refresh disable and its repeat are qualified separately.

## Qualification status

At initial qualification, actual `ansible.builtin.template` output from ops-library
`cf3a0c74b10ed83a43fa79c4d1f3a57fffc89641` matched all seven rendered files in
weekly and custom cases, including timer booleans and newline behavior.
The weekly and custom runner fixtures now include the Debian 13 reboot check.
The owned `os-apt-maintenance-integration` workflow exercises real systemd and
HTTP on Ubuntu 24 and Debian 13 userspace (sharing the Ubuntu runner kernel),
both with the pinned metrics-httpd binary. Synthetic apt/reboot executables exercise the
runner's argument and state transitions without performing upgrades or reboots.
The harness includes strict repeats, credential/timer changes, Nyxmon ownership
and actual cf3 role coexistence. Its code and limits are documented in
`tests/integration/os_apt_maintenance/README.md`.

Native run [40601741102](https://github.com/ephes/ops-deploy/actions/runs/40601741102)
passed all 26 phases on each platform using immutable artifact
`7f6379e52d1c0dd52431c955cb9ed961f67afb76`. All 617 installed resources matched
Git exactly. Healthy repeats and the full cf3 Ansible coexistence repeat kept
managed files, PID, timer state, package versions, apt policy and reboot flags
unchanged, including the actual Rust release/pin tree. The damaged-unit oracle
retains the distinct systemd 255/257 outcomes described in the harness README;
it does not establish identical cached-unit metadata. (The harness has since
dropped the Ansible repeat and the role's fault run; the rendered files are pinned
by `tests/test_os_apt_maintenance_golden.py`.) Earlier failed fixture
runs remain part of the evidence, including their missing Rust-tree coverage.
The coordinated four-host inventory plan, default first deployment and explicit
macmini repeat also passed on immutable artifact `db2d4d3`. Each deployment
completed the four endpoints and Nyxmon stage with 117 successful operations,
zero managed changes and zero uploads. Protected files, process identities,
packages, apt/reboot policy, mounts and declared check rows remained unchanged.
Only the live main SQLite file's mtime changed between phases; its cause is
unproven, and no global zero-I/O claim is made. An initial read-only plan stopped
on a receipt-parser error before apply; the failed evidence was retained and
the corrected plan reran before the first deployment. The private control plane
records the detailed receipt and released deployment lock.
