# nyxmon

Port of the `nyxmon_deploy` Ansible role (rsync method only): the Django
dashboard `nyxmon` and the monitoring agent `nyxmon-monitor`, both on one
SQLite database, behind Traefik with basic auth.

```python
from ops_deploy.services.nyxmon import NyxmonConfig, deploy_nyxmon

cfg = NyxmonConfig(
    source_path=Path("~/projects/nyxmon").expanduser(),
    secrets=SecretRef("secrets/prod/nyxmon.yml"),
    agent_rust_version="0.1.1",  # the nyxmon-agent release nyxmon-monitor runs
    agent_rust_sha256="<sha256 of the release archive>",
)
deploy_nyxmon(cfg, store.load(cfg.secrets))
```

ops-control registers it with secrets from three SOPS files (see its
`docs/PYINFRA.md`).

## Secrets

| Key | Required | Used for |
|---|---|---|
| `django_secret_key` | yes | `.env` |
| `telegram_bot_token`, `telegram_chat_id` | yes | `.env` |
| `basic_auth_password` | yes | Traefik route (bcrypt hash only) |
| `basic_auth_user` | no | Traefik user; falls back to `basic_auth_user` in the config |
| `opsgate_submit_token` | when `opsgate_submit_base_url` is set | `.env`; at least 20 characters |

Values must be single lines; `CHANGEME` and the role's development placeholders are refused. Errors name keys, never values.

## Configuration (`NyxmonConfig`)

Defaults follow the role's `defaults/main.yml`.

| Field | Default | Notes |
|---|---|---|
| `source_path` | required | nyxmon checkout; must contain `src/django`, `src/nyxmon`, `src/nyxboard`, `pyproject.toml`, `uv.lock`, `README.md` |
| `service_name`, `monitor_service_name` | `nyxmon`, `nyxmon-monitor` | |
| `user` / `site_path` | `nyxmon` / `/home/nyxmon/site` | home is `/home/<user>` |
| `persistent_excludes` | see below | host-side state the syncs never delete |
| `source_excludes` | `.vault_password`, `*.pyc`, caches, `node_modules` | never shipped |
| `python_version` | `3.15.3` | `uv sync --python`; a minor series (`3.15`) or one patch release (`3.15.3`) |
| `app_host`, `app_port`, `workers` | `127.0.0.1`, `10017`, `4` | granian |
| `django_settings_module` | `config.settings.production` | |
| `django_allowed_hosts`, `django_admin_url`, `django_debug` | `127.0.0.1`, `admin/`, `false` | |
| `require_login` | `false` | `NYXBOARD_REQUIRE_LOGIN` |
| `notify_*`, `processing_lease_seconds`, `check_batch_size` | `2`, `21600`, `86400`, `900`, `5` | ranges as in the role, lease ≥ (batch + 5) min |
| `notify_warning_delivery` | `individual` | `digest` (needs Rust agent 0.1.2): warnings send nothing, and `nyxmon-warning-digest.timer` reports all open warnings in one silent message; other values stop the timer and remove its units |
| `warning_digest_on_calendar` | `Mon *-*-* 09:00:00` | systemd `OnCalendar` of that timer |
| `notify_delivery_retry_seconds` | `0` | `NYXMON_NOTIFY_DELIVERY_RETRY_SECONDS`, written only when set (`60` to `3600`): an alert whose send failed is sent again with the next failing sample this much later. `0`: not before the reminder |
| `notify_recovery` | `false` | `true` installs `nyxmon-recovery-notice.timer`, see [Recovery notice](#recovery-notice); `false` removes it |
| `notify_recovery_checks` | `()` | with `notify_recovery`: the names of the only checks that get a notice; empty: every check |
| `opsgate_submit_base_url` | `""` | empty disables the OpsGate producer and its check |
| `opsgate_approval_base_url` | `""` | empty: the submit URL |
| `opsgate_ticket_expires_seconds`, `opsgate_submit_timeout_seconds`, `opsgate_submit_include_warnings` | `14400`, `10`, `false` | |
| `traefik_host`, `traefik_cert_resolver`, `traefik_middlewares`, `internal_ip_ranges` | role defaults | |
| `agent_rust_version` | `""` | Rust release `nyxmon-monitor` runs, e.g. `0.1.0`; required by the deploy (empty stops it before any operation); see [Monitoring agent](#monitoring-agent-rust) |
| `agent_rust_sha256` | `""` | sha256 of the release archive (64 lowercase hex digits); required with a version unless `agent_rust_local_archive` is set |
| `agent_rust_release_url` | the GitHub release asset | download URL; `{version}` stands for the version |
| `agent_rust_local_archive` | none | controller path of an archive with the release layout, uploaded instead of the download; checked against `agent_rust_sha256` when both are set |
| `agent_rust_install_root` | `/opt/nyxmon-agent` | versions go to `<root>/<version>/nyxmon-agent`; absolute, not `/`, no trailing slash |
| `agent_rust_keep_versions` | `3` | newest installed versions the pruning keeps |
| `retired_units` | `()` | units (names without `.service`) of an earlier, unmanaged install this deploy takes over, such as staging's Ansible-era `nyxmon_monitor`: stopped, disabled and their files in `/etc/systemd/system` removed before any other step, so two agents never write one database; may not name `service_name`, `monitor_service_name`, the digest or the recovery notice units |
| `retired_route_files` | `()` | file names in `/etc/traefik/dynamic` of that install's Traefik route (for example `nyxmon.traefik.yml`), removed right after the managed route is written, under the Traefik transaction guard; may not name the managed `<service_name>.yml` |

### Host-side state (`persistent_excludes`)

`cache`, `.env*`, `db.sqlite3*`, `*.sqlite3`, `media/`, `staticfiles/`, and the
site-root paths this deploy writes after the sync: `/src/`, `/venv`,
`/.env.shell`, `/pyproject.toml`, `/uv.lock`, `/README.md`. The same list as
the role's `nyxmon_rsync_excludes`/`nyxmon_rsync_django_excludes` (with `.env*` for `.env`) plus its
root-anchored excludes, so the database survives `--delete`.

### Recovery notice

The agent clears an incident silently on the first ok sample. With
`notify_recovery`, `nyxmon-recovery-notice.timer` runs
`/usr/local/libexec/nyxmon-recovery-notice.py` every two minutes as the Nyxmon
user. It reads the agent's notification state (database opened read-only),
remembers every check that has alerted, and sends one Telegram message with
the bot and chat of `.env` when such a check is ok again:

```text
✅ Recovered: macmini reachable (from staging)
Down since 2026-12-22 03:40, back since 2026-12-22 04:15 CET (35 min)
```

With `notify_recovery_checks` only the checks with those names are reported. A
failure that never alerted sends nothing, and checks that return in the same
run share one message. A failed send makes the unit fail and is repeated by
the next run; the log names the kind of error, never the token. A check that is deleted
or disabled meanwhile is forgotten without a message. The open incidents are
kept in `/var/lib/nyxmon-recovery-notice/incidents.json`, so a reboot loses
nothing. A message can repeat when the run dies between the send and the
write. An incident that begins and ends while the timer is stopped is not
reported. Check intervals below two minutes can hide a short incident too.

## What the deploy does

1. Checks secrets and renders both env files (fails before any operation).
   With `retired_units`, each of those units that still has a unit file is
   stopped and disabled, its file is removed and systemd reloaded.
2. `system_user`: user, group, `/home/nyxmon`, `site`, `site/cache`, `logs`,
   `site/src`, `site/src/nyxmon`, `site/src/nyxboard`.
3. `sync_tree`: `src/django/` to `site/`, `src/nyxmon/` and `src/nyxboard/` to
   `site/src/...`, owned by the service user; copies `pyproject.toml`,
   `uv.lock`, `README.md` (`0644`).
4. `.env` (systemd format) and `.env.shell` (double-quoted for `sh`) through
   `secret_file`, `0600`.
5. `uv sync --frozen --no-dev --no-default-groups --python 3.15.3` if the source
   changed, the venv is missing or runs another Python than `python_version`,
   the interpreter was just installed, or `uv sync --check` finds packages
   missing (an earlier sync failed); `site/venv` symlink to `.venv`. Before it,
   the release `python_version` names is installed first for the service user when uv does not find it (`ensure_python`, from the pinned uv catalog; a failed download leaves the running venv in place).
   Before any operation, a `uv.lock` in the source that locks certifi or pip
   below the [security floors](../concepts/helpers.md#certifipip-security-floors-ops_deployservices_python_security)
   fails the deploy; after this step `verify_trust` checks the venv read-only
   on every run, also when nothing was synced.
6. `migrate` and `collectstatic` if the sync ran or the source changed.
7. The pinned Rust agent release is installed
   and validated, or validated read-only when it is installed already (see
   [Monitoring agent](#monitoring-agent-rust)).
8. Traefik route (dual router, basic auth). Traefik is not restarted: its
   file provider watches `/etc/traefik/dynamic` and loads the change itself
   (as the role since ops-library 2.31.47).
   Then each `retired_route_files` entry is removed (`route_absent`).
9. For each unit: unit file, `sqlite-privacy.conf` drop-in (`UMask=0077`),
   `service_rollout` (daemon-reload on unit/drop-in change; restart on code,
   dependency or `.env` change). The `nyxmon-monitor` unit names the
   versioned Rust binary; the `agent-impl.conf` drop-in of a pre-2.75.0
   deploy is removed, which reloads systemd and restarts the monitor.
10. Database and sidecars `0600 nyxmon:nyxmon` (only when a file is exposed or
    the database is new; fails if `db.sqlite3` is missing).
11. Read-only checks: port, HTTP (200/301/302), that `nyxmon-monitor` is
    active and runs the pinned Rust agent (the role's `agent_verify.yml`, 10
    tries 3 s apart), and with OpsGate enabled, that its live environment
    carries the rendered OpsGate URLs.
12. Old Rust agent versions are pruned, after the agent check.

## Parity with the role

The `.env`, `.env.shell` and unit files are **byte-identical** to the
retired role's output. That is why the env file still says "Managed by
Ansible": identical bytes let hosts the role set up be taken over without
rewriting files or restarting nyxmon. `tests/test_nyxmon_golden.py` keeps
them so (goldens recorded while they equalled the role's, `tests/golden/nyxmon`).
The only file that differs is the Traefik route (comments; see
[helpers](../concepts/helpers.md#parity-differences-from-the-ansible-roles)).

Not ported (production uses none of them): the git deploy method, pip
instead of uv, a templated `pyproject.toml`, switching off Traefik, basic
auth or the monitor, `nyxmon_service_restart_on_change: false`, and the
`uv_install` role (uv must already be at `/usr/local/bin/uv`). A Python
version change is left to `uv sync --python` on the next dependency change;
the former role removed a mismatched venv on every run.

### Monitoring agent (Rust)

The port of the role's `agent_rust.yml` and `agent_verify.yml` (ops-library
2.75.0). `nyxmon-monitor` runs the Rust agent `nyxmon-agent`, a single binary
published as a nyxmon GitHub release (`agent-rs-v<version>`); the unit's
`ExecStart` names the versioned binary. The host-side steps are one script,
`services/nyxmon/files/agent.sh` (`install`, `validate`, `prune`).

The Python agent fallback is retired (2026-10-25): `agent_impl` and the
`agent-impl.conf` drop-in that pointed the unit's Python `ExecStart` at the
Rust agent are gone. `agent_impl` is an unknown field now, and a deploy
without `agent_rust_version` stops before any operation.

1. **Install.** With `<root>/<version>/` missing,
   after the migrations: the archive is downloaded on the host with `curl`
   (or `agent_rust_local_archive` is uploaded), its sha256 must be the pinned
   one, and `tar --list` must show only the regular files `nyxmon-agent` and
   `LICENSE`, once each (links, devices, directories and other members are
   refused before anything is extracted). It is unpacked into
   `<root>/.staging/`, made root-owned (`nyxmon-agent` `0755`), the checksum
   is recorded in `<root>/<version>/.archive-sha256`, and the directory is
   moved into place.
2. **Validate.** As the service user, by the versioned path: `nyxmon-agent
   --version` must print `nyxmon-agent <version> (<commit>)` and
   `nyxmon-agent --check-schema --db <site>/db.sqlite3` must pass. A fresh
   install that fails is removed again and nothing is switched. An installed
   version is validated read-only on every deploy.
3. **Never in place.** An installed version whose `.archive-sha256` is not
   the pinned checksum (or is missing) stops the deploy before any change.
4. **Select.** The unit file names the versioned binary
   (byte-identical to the role's, see `tests/test_nyxmon_golden.py`), so a
   version change reloads systemd and restarts the monitor, and a deploy that
   changes nothing restarts nothing for it. When the version the unit ran so
   far differs from the pin and its directory still exists, it is written to
   `<root>/.previous-version` (the rollback target). On a host deployed
   before ops-library 2.75.0 that version comes from the old drop-in, which
   overrode the unit; that drop-in, exactly
   `/etc/systemd/system/nyxmon-monitor.service.d/agent-impl.conf`, is removed
   (one reload and restart; the other drop-ins stay). Anything at that path
   but a regular file stops the deploy.
5. **Check.** After the restart: `readlink /proc/<pid>/exe` is the versioned
   binary.
6. **Prune.** After the check: version-shaped
   directories beyond the `agent_rust_keep_versions` newest (by mtime) are
   removed, except the pinned version, the one in `.previous-version` and the
   one the live process runs. Other entries are never touched. A dry run
   plans the pruning; it runs when that finds something, or when this deploy
   installed a version, changed the unit or removed the old drop-in.

Rollback is pinning the previous version and its checksum again; it is still
installed. There is no switch back to the Python agent; it exists only in the
git history (ops-deploy before this change, ops-library before 2.75.0).

Not ported: `nyxmon_monitoring_enabled: false` (the port always runs the
monitor).

## Backup, restore and removal

`ops_deploy.services.nyxmon` also ports `nyxmon_backup`, `nyxmon_restore` and
`nyxmon_remove`. None of them needs secrets. Pyinfra can restore archives written by the former backup role.

| Function | Config | Role |
|---|---|---|
| `deploy_nyxmon_backup` | `NyxmonBackupConfig(host_name=...)` | `nyxmon_backup` |
| `deploy_nyxmon_restore` | `NyxmonRestoreConfig(host_name=...)` | `nyxmon_restore` |
| `deploy_nyxmon_remove` | `NyxmonRemoveConfig(confirm=True)` | `nyxmon_remove` |

`host_name` is the inventory name. The backup writes it into
`metadata.yml`, and the restore uses it in its error messages. The other
fields are the roles' defaults under shorter names: `prefix`, `root`,
`include_logs`, `include_cache`, `include_static`, `use_sqlite_backup`,
`fetch_local` and `local_dir` for the backup; `archive`, `dry_run`,
`create_safety_backup`, `verify_http` and `health_url` for the restore.
`required_mount` (both) and `retain_count`/`retain_days` (backup) keep the
backup root and the restore's staging directory on an external disk and
bound the snapshots kept ([Local backups](../concepts/local-backups.md)).

**Backup.** It refuses to start when the site directory, `.env`, the
database, `staticfiles` (when `include_static` is set) or the logs (when
`include_logs` is set) are missing. It installs `sqlite3`, then takes the host-wide restore lock. A busy lock aborts the backup before any service calls.
With `stop_services` (the default), it records both service states, then stops the active
services in monitor-first order. It copies the database and the media, static,
cache and log directories, the config files, units and Traefik route into
`/opt/backups/nyxmon/<prefix>-<timestamp>/`. SQLite enables `query_only` on the source and uses
`.backup` whether services stop or keep running, including committed WAL data.
The database owner creates a private snapshot in `/var/tmp` (allow space
for one database copy) before it is copied into the backup tree.
Each attempt waits up to 30 seconds for a lock and requires `PRAGMA integrity_check`
on the copy to return exactly `ok`. With `use_sqlite_backup` enabled, a failed
attempt is retried up to twice, 5 seconds apart. Everything there is
`root:root 0700/0600`, as are the parent directories it creates. After a successful copy or an error, the backup restarts the services it stopped
in reverse order before releasing the lock. A restart failure fails the backup.
With `stop_services=False`, the copy still holds the lock and makes no service calls.
`use_sqlite_backup` now only controls the retries. Then the
backup writes the role's `metadata.yml` (`to_nice_yaml`) and
`manifest.sha256`, packs `<dir>.tar.gz` and fetches the archive into
`~/backups/nyxmon` (`0700`). With `required_mount`, the copy script first
checks the mount and stops before creating anything otherwise; with
retention, the recorded snapshots are pruned after packing, before the fetch.

With checksums enabled, the backup hashes every regular payload file, including
nested files named `manifest.sha256`. A listing, sort or checksum failure stops
the backup before packing. Restore checks the entries recorded in the archive's
root manifest. Restore and dry-run validation require one matching checksum for every
regular payload file. Missing, malformed or incomplete manifests stop the run
before service actions. For an independently verified legacy archive without
complete checksums, explicitly set `validate_checksums=False` on
`NyxmonRestoreConfig` for that restore.

New archives use `umask 077` and finish at `0600`. Every backup also restricts
existing regular archives directly in the root to `0600`, without following
symlinks or descending into snapshot directories.

**Restore.** One bash script on the host runs the role's phases in order:

1. Validate. With `required_mount`, check the mount first. The site path is
   resolved (`realpath`), so the snapshot always lies beside the real site
   directory. Choose a named archive or `latest`, the newest non-hidden regular
   `*.tar.gz` file directly in the search root by modification time, skipping symlinks. Ties go
   to the last filename in byte order. Unpack it into this run's own directory
   `<staging_dir>/<timestamp>.<random suffix>` (`mktemp`; default
   `staging_dir` is `/tmp/nyxmon-restore`), check the metadata fields and
   `manifest.sha256`. On exit the run removes only its own directory.
   The staged database must be a nonempty regular file that resolves inside
   the staging directory, without archived `-wal`, `-shm` or `-journal` files
   next to it, whether or not `verify_sqlite` is enabled. With `verify_sqlite`
   enabled (the default), it must also carry the SQLite file header, the
   target needs `sqlite3`, and the integrity check must return `ok` for the
   staged database and again after copying it.
2. Check disk space (twice the archive size) and report the directory plan.
   Media is unconditional. Static, cache and logs require exactly one true
   `include_*` flag (one plain top-level line, `true`, `True` or `TRUE`) and a
   real archive directory. An included empty directory clears its
   destination. Missing directories and false, missing, duplicate or
   unrecognized flags skip the optional tree and its ownership repair.
   `metadata.yml` is read only in the one-line form the backup writes
   (printable ASCII, plain keys, every value closed on its line, `- ` items
   in column 0 only below a key without a value); any other line (a multi-line, escaped
   or commented value, a quoted, explicit, aliased or tagged key, a document
   marker, a tab, CR or another line break) skips every optional tree. A
   skipped destination that does not exist is created empty for the units'
   `ReadWritePaths`, an existing one is left as it is. A planned destination
   that overlaps a skipped one (also through symlinks) or a dangling symlink
   at a skipped destination stops the restore before the services stop.
   Both dry runs and live restores also reject two planned copies to the same
   directory or nested directories, including through symlinks. The error names
   both archive directories.
   To recover skipped legacy content, extract it separately and reconcile it
   by hand. New backups omit included source directories that were absent.
3. With `dry_run`, stop here. Otherwise take the host-wide restore lock
   (`flock` on `/run/nyxmon-restore.lock`, mode `0600`, whatever the staging
   directory); a restore that finds it held by a backup or restore stops before changing
   anything.
4. Stop the optional warning digest timer and its oneshot, then the monitor
   and web service. Take a safety copy of the site directory (`<site>.pre-restore-<timestamp>`).
   When restoring archived systemd files, save the original main and monitor
   definitions selected for replacement in a sibling directory with suffix
   `.systemd`. A `.absent` marker records each previously missing definition.
5. Put back the database (`nyxmon 0600`): copy it beside the live file,
   then remove the replaced database's `-wal`, `-shm` and `-journal` files
   (the safety copy keeps them) and rename the copy into place. Run its
   integrity check, then the directories (`rsync -a --checksum --delete`), config files and
   units. Restore destination directory modes to `0755` after rsync, fix
   ownership of the copied directories and start both services. The content comparison
   catches same-size changes with matching timestamps. Reading large trees can prolong downtime.
6. Start `nyxmon.service`, run the Django checks when `manage.py`
   exists, and run the configured HTTP probe. Resume a previously active digest timer,
   then enable the primary service for boot.

A copy, start or verification failure stops the writers again before syncing
the complete safety snapshot back. After recovering the site, restore the saved unit files and remove definitions
that were previously absent. Reload systemd before restarting previously active
services and the timer. If restoring a definition or reloading systemd fails,
the writers stay stopped and the safety copies remain for manual recovery. If the rollback copy fails or the
snapshot was disabled, writers stay stopped for manual recovery. An incomplete
snapshot is removed before writers restart. If removal fails, writers stay
stopped. A digest timer restart failure also triggers rollback. The failure output reports the retained snapshot
path and current unit states. External logs remain outside the snapshot. Staging is cleaned on exit.
Each snapshot uses a fresh directory, so `safety_rsync_delete` has no effect.
Only a verified restore removes its snapshot when `cleanup_safety_backup` is enabled.

Like the role, the restore does not put the Traefik route back. The role's
condition (`is exists`) was evaluated on the Ansible controller, where the
staging path did not exist, so the former role never restored the route. The
route on the host is not changed by a restore.

**Removal.** It needs `confirm`. It stops and disables both units and the
digest and recovery notice timers, then
removes the unit files, the recovery notice's script and state, the route and `/home/nyxmon` (with the database). It
ends every process of the `nyxmon` user (SIGTERM, then SIGKILL, then
`systemd-run pkill`), removes the user and group, the `/tmp/*nyxmon*` entries
and the runtime drop-ins in `/run/systemd/system`. It removes the owned
`sqlite-privacy.conf` drop-ins in `/etc/systemd/system/nyxmon*.service.d/`,
then removes only empty directories with nonrecursive `rmdir`. Operator
drop-ins remain untouched. It only acts on what exists, so a
second run changes nothing.

## Tests

- `tests/test_nyxmon_recovery_notice.py`: the recovery notice script against a
  SQLite database and a fake Telegram (one message per incident, none without
  an alert, repeat after a failed send, no token in the error).
- `tests/test_nyxmon.py` (fake connector): first run, converged second run
  (no mutating change), code change, lockfile change, `.env` secret rotation,
  basic-auth rotation (no Traefik restart), monitor unit change, missing
  drop-in, the retired agent drop-in (removed, monitor restarted), the Rust
  unit and agent check, a deploy without a pin and the retired `agent_impl`
  (refused),
  exposed database, OpsGate disabled, leak checks (no secret in commands, op names/args or
  uploads; env files only on stdin), validation.
- `tests/test_nyxmon_agent.py` (fake connector): the agent settings and the
  role's refusals, a deploy without a pin, the first deploy, a converged run
  (no mutating change), the migration of a pre-2.75.0 host (Python unit plus
  drop-in: one restart, only that drop-in removed, a non-file refused), a
  version change and a rollback, `.previous-version` (from the unit or the old
  drop-in), an
  installed version from another archive or without a checksum (refused
  before any change), the local archive, the pruning gate; the `validate`
  step of `files/agent.sh` through bash and fish with a fake binary.
- `tests/smoke/test_nyxmon_agent_smoke.py`: `files/agent.sh` as root on the
  smoke VM (see [smoke](../concepts/smoke.md)).
- `tests/smoke/test_nyxmon_smoke.py` (`just smoke`, needs `NYXMON_SOURCE` or
  `PROJECTS_ROOT`, and `NYXMON_AGENT_ARCHIVE`, a `nyxmon-agent` release
  archive built for the VM's architecture): two real deploys of the committed
  `HEAD` of a nyxmon checkout over a pre-2.75.0 agent drop-in (removed; every
  run's Rust agent check passes); second run converged, units active with `UMask=0077`, database and
  env files private, migrations applied, Traefik 401 without auth, no secret
  outside its files.
- `tests/test_nyxmon_lifecycle.py` (fake connector): backup settings,
  metadata, archive and fetch, refusals before any change; the restore
  script's settings, removal order and confirmation. Temporary site and archive
  files exercise a verified restore, an HTTP failure, a failed rollback and
  cleanup after a partial snapshot.
- `tests/smoke/test_nyxmon_lifecycle_smoke.py`: backup with a marker account
  and media file, a dry-run restore (nothing restored), the restore (both
  back, no staging or safety copy left), removal twice (the second without
  change), then a fresh deploy.
