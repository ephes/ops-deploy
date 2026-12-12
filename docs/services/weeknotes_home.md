# weeknotes_home

Port of the `weeknotes_home_deploy` Ansible role (rsync method) and of the
operations wiring in ops-control's former deployment playbook: the daybook
weeknotes.home steering inbox, a Django app served by gunicorn on PostgreSQL,
behind Traefik with basic auth, plus the playbook's FastDeploy service row,
Echoport backup target (with its FastDeploy service token) and Nyxmon checks.

```python
from ops_deploy.services.weeknotes_home import WeeknotesHomeConfig, deploy_weeknotes_home

cfg = WeeknotesHomeConfig(
    source_path=Path("~/projects/daybook").expanduser(),
    secrets=SecretRef("secrets/prod/weeknotes_home.yml"),
    traefik_host="weeknotes.home.example.com",
)
deploy_weeknotes_home(cfg, store.load(cfg.secrets))
```

ops-control registers it with secrets from three SOPS files (see its
`docs/PYINFRA.md`).

## Secrets

| Key | Required | Used for |
|---|---|---|
| `django_secret_key` | yes | env file (`DJANGO_SECRET_KEY`); more than 20 characters |
| `postgres_password` | yes | database role (as a SCRAM verifier) and `DATABASE_URL`; ASCII |
| `api_token` | yes | env file (`WEEKNOTES_HOME_API_TOKEN`); 32 to 256 characters of `A-Za-z0-9._~-` |
| `basic_auth_password` | yes | Traefik route (bcrypt hash only); printable ASCII |
| `basic_auth_user` | no | Traefik user; falls back to `basic_auth_user` in the config |
| `fastdeploy_token_user` | with `operations_wiring` | FastDeploy user the Echoport token is issued for |

Values must be single lines; `CHANGEME` is refused. Errors name keys, never
values. The FastDeploy user name counts as secret too: it reaches the host
only on stdin.

## Configuration (`WeeknotesHomeConfig`)

Defaults follow the role's `defaults/main.yml`.

| Field | Default | Notes |
|---|---|---|
| `source_path` | required | daybook checkout (`pyproject.toml`, `uv.lock`, `services/weeknotes_home/manage.py`, `src/daybook/cli.py`); synced as the site root |
| `service_name`, `user`, `group` | `weeknotes-home` | login shell `/bin/bash`, as the role |
| `home`, `site_path` | `/home/weeknotes-home`, `.../site` | the service lives in `site/services/weeknotes_home`, the venv in `site/.venv-weeknotes-home`, the env file is `site/.env.weeknotes-home`, cache and static in `site/cache/weeknotes-home` and `site/static/weeknotes-home` |
| `python_version` | `3.15.3` | `uv sync --python`; a minor series (`3.15`) or one patch release (`3.15.3`) |
| `app_host`, `app_port`, `workers`, `timeout` | `127.0.0.1`, `10062`, `2`, `120` | gunicorn, `wsgi_module` `weeknotes_home.wsgi:application` |
| `django_settings_module`, `django_debug`, `db_conn_max_age`, `cast_base_url` | role defaults | env file |
| `django_allowed_hosts`, `django_csrf_trusted_origins` | `127.0.0.1, localhost` / none | |
| `postgres_database`, `postgres_user` | `weeknotes_home` | `postgres_host` is `localhost` or `127.0.0.1` (the deploy manages the local cluster) |
| `run_migrations`, `collectstatic` | `true` | |
| `traefik_host`, `traefik_entrypoints`, `traefik_cert_resolver`, `traefik_middlewares`, `basic_auth_user` | role defaults | |
| `internal_ip_ranges` | the approved private and Tailnet ranges | clients that skip basic auth; must be canonical CIDRs inside those ranges (the role's `validate_auth.yml`) |
| `health_retries`, `health_delay` | `20`, `3` | `/healthz` check, as the role's |
| `operations_wiring` | `false` | the playbook's post tasks, see below |
| `fastdeploy_site_root`, `echoport_*`, `fastdeploy_token_*`, `nyxmon_*`, `backup_window_*` | the playbook's values | Echoport target and FastDeploy service names and schedule, token lifetime (at most 90 days) and rotate window, Nyxmon service name and interval, backup-window policy of the freshness check |

## What the deploy does

1. Checks the secrets and renders the env file (fails before any operation).
2. Port preflight (read-only): nothing but `weeknotes-home.service` may listen
   on `app_port` at a loopback or wildcard address, as the playbook's
   `preflight_ports` (`bind: loopback`). It cannot be skipped.
3. PostgreSQL service running, login role (SCRAM verifier computed on the
   controller; the password never reaches the host) and database owned by it.
   The server itself stays with the PostgreSQL deploy.
4. `system_user`, `home`, `site`.
5. `sync_tree` of the checkout to `site/` with the role's excludes (`.git`,
   `.venv`, `.envrc`, `.cache`, `/cache`, `/static`, `/site`, the env file,
   the venv, caches), owned by the service user, plus
   `/src/daybook.egg-info` (see below).
6. Cache and static directories.
7. `uv sync --frozen --group weeknotes-home --python 3.15.3` if the source
   changed, the venv is missing or runs another Python than `python_version`,
   the interpreter was just installed, or `uv sync --check` finds packages
   missing (an earlier sync failed): the release `python_version` names is installed first for the service user when uv does not find it (`ensure_python`, from the pinned uv catalog; a failed download leaves the running venv in place).
   Before any operation, a `uv.lock` in the source that locks certifi or pip
   below the [security floors](../concepts/helpers.md#certifipip-security-floors-ops_deployservices_python_security)
   fails the deploy; after this step `verify_trust` checks the venv read-only
   on every run, also when nothing was synced.
8. The env file through `secret_file`, `0600`, and the env loader
   `files/env_exec.py` as `/home/weeknotes-home/env-exec.py` (`root:root`,
   `0644`). Every `manage.py` call runs
   `python -I env-exec.py <env file> manage.py ...`: it reads the env file
   (undoing the template's escapes) and replaces itself by `manage.py`, so no
   secret is on a command line. It is a file, not `python -c <source>`,
   because its regex needs backslash pairs, which root's fish login shell
   would halve on the way (the first live deploy failed on exactly that).
9. `migrate --noinput` if the source, dependencies or env file changed or a
   read-only `migrate --check --plan` finds unapplied migrations (so a failed
   run is retried); `collectstatic --noinput` likewise, with `collectstatic
   --dry-run` (read-only). Both probes are strict
   ([strict probes](../concepts/helpers.md#strict-probes-ops_deployhelpersprobes)):
   before the venv, `manage.py`, env file and loader exist they answer
   "pending"; an error is not read as "pending" but runs the step and then
   the probe again ("Probe again: ..."), which fails the deploy if it still
   fails.
   On hosts set up by the former role, the first pyinfra deploy added the
   loader, ran both commands and restarted the service once.
10. Unit file and `service_rollout`: restart on code, dependency or env
    change, and when migrations run (a retry after a failed run must not leave old code on the new schema; the former role restarted on neither).
11. Traefik route with the role's own template (dual router, the HTTP router
    with its redirect, `X-Forwarded-Host`), restart Traefik on change.
12. Read-only `/healthz` check (200).
13. Wiring, with `operations_wiring` (the playbook's post tasks):
    - Read-only guards: Echoport (`/home/echoport/site/manage.py`), the
      FastDeploy service config (`.../services/weeknotes-home-backup/config.json`;
      "run just register-weeknotes-home-backup") and Nyxmon's database must
      exist, else the run fails.
    - FastDeploy `service` row: the row of the backup service mirrors its
      `config.json`; written (through `psql` on stdin) only when it differs.
    - FastDeploy token and Echoport target in one remote script: a read-only
      "check" run in the Echoport shell decides whether anything is to do (the
      target's fields, or a token that is missing, undecodable, scoped to
      another service, a legacy token without `jti` or within the rotate
      window, or `fastdeploy_token_force_rotate`). If so, an apply pass
      stores the target; when it needs a token, `issueservicetoken` runs
      (FastDeploy's CLI is called in-process, the user name read from stdin, so it is in no process's arguments) and the token goes through a pipe into the
      second apply pass. It never reaches the controller, a file or a command
      line; the script's stderr is dropped. A target named
      `weeknotes-home` (legacy) is renamed.
    - Nyxmon checks ("local health" and "backup freshness") by direct SQLite
      upsert as the `nyxmon` user, after a read-only check pass, same SQL as
      the playbook. The checks reach the script as JSON on stdin in both
      passes, never on the command line.
    - The service-row query and both check passes are strict probes: an
      error applies and probes again instead of passing as "differs".

## Parity with the role and playbook

The env file, unit and Traefik route are **byte-identical** to the retired
role's output (which is why the route says "Managed by Ansible" and
`removeHeader: True`), and `DATABASE_URL` quotes the password as the role's
default did. With the route hash reused, hosts the role set up were taken
over without rewriting files or restarting weeknotes-home or Traefik.
`tests/test_weeknotes_home_golden.py` keeps the files so, against goldens in
`tests/golden/weeknotes_home`.

Differences:

- `src/daybook.egg-info` is excluded from the sync. `uv sync` builds the
  project and leaves it. The former role's sync deleted it, so each deploy
  reported a sync change, reran `uv sync` and restarted the service.
- The former role ran migrations and `collectstatic` on every deploy; here they run
  when needed (see 9), so a converged deploy changes nothing.
- The former playbook's upserts always reported a change; here they run only when
  something differs.
- `uv sync` uses `--frozen` and runs only when needed. The former role also used `--frozen`.
- `apache2-utils` is not installed (the bcrypt hash is computed on the
  controller); the role's `uv_install` and `postgres_install` dependencies
  are not run (uv must be at `/usr/local/bin/uv`, see `deploy_uv_install`;
  PostgreSQL must be installed, see `deploy_postgres_install`).
- Not ported (the former playbook used none of them): the `git` deploy method,
  `traefik_enabled`, `basic_auth_enabled`, a precomputed password hash,
  `service_restart_on_change`. The backup and restore playbooks are ported
  separately ([Backup and restore](#backup-and-restore-wagtail_backup-wagtail_restore)).

## Tests

- `tests/test_weeknotes_home.py` (fake connector): first run, converged second
  run (no mutating change), code change, env rotation, PostgreSQL password
  rotation, basic-auth rotation, pending migrations and collectstatic,
  wiring drift and opt-out, token issue through a pipe, missing dependencies,
  port collision, shell syntax of the generated scripts, leak checks (no
  secret in commands, op names/args or uploads), validation, failing probes
  (the step runs, then "Probe again").
- `tests/test_remote_shell_execution.py`: the `manage.py` command, sent as
  pyinfra sends it through bash and through fish, starts `manage.py` with an
  env value full of quotes, backslash pairs, `$` and backticks intact.
- `tests/smoke/test_weeknotes_home_smoke.py` (`just smoke`, needs
  `DAYBOOK_SOURCE` or `PROJECTS_ROOT`; resets weeknotes-home on a lima VM):
  the port preflight refuses another listener, then real deploys of the
  committed `HEAD`: second and fresh-export runs have no mutating change, a
  code change runs migrations and `collectstatic` and restarts once, and a
  row in the database and files in cache and static survive; root's login
  shell is fish and `manage.py`, run as pyinfra sends it, sees a secret key
  with quotes and backslash pairs exactly. The service is healthy, the env file private, the database
  owned by the role, the Traefik route requires basic auth. The wiring runs
  against stand-ins for Echoport, FastDeploy and Nyxmon (their real
  interfaces: `manage.py shell -c`, `commands.py issueservicetoken`, the
  SQLite database, the `service` table): applied once and settled, an
  unusable token is replaced and a legacy target adopted, no secret on disk.

## Backup and restore (`wagtail_backup`, `wagtail_restore`)

`ops_deploy.services._lifecycle.wagtail` ports the two generic Wagtail roles;
ops-control uses the settings from the former
`playbooks/weeknotes_home/{backup,restore}.yml` (removed 2026-11-16). The
pyinfra restore uses the deployed site (`user` `weeknotes-home`, `site_path`
`/home/weeknotes-home/site`). The former restore playbook used the role default
`/home/weeknotes_home/site`, so it stopped the unit and failed before restoring
the database. Pyinfra can read archives from the former backup playbook.

| Function | Config | Role |
|---|---|---|
| `deploy_wagtail_backup(cfg, secrets)` | `WagtailBackupConfig(service_name=...)` | `wagtail_backup` |
| `deploy_wagtail_restore(cfg, secrets)` | `WagtailRestoreConfig(service_name=...)` | `wagtail_restore` |

The fields are the role variables without their `wagtail_backup_`,
`wagtail_restore_` or `wagtail_` prefix, with the role defaults; the ones that
default to the service name (`root`, `systemd_unit_name`,
`postgres_database`, `postgres_user`, the restore's `staging_dir`, `user`,
`home`, `site_path` and what follows from it, `postgres_admin_user`) follow
`service_name`. `postgres_port` takes `""` (omitted, the libpq default) as the
playbooks pass it. `secrets` holds `postgres_password` (required, not
`CHANGEME`; for the restore, whose passfile holds it, no line break) and optionally `postgres_admin_password`
(default: `postgres_password`). Both reach the host only on the program's
stdin. `required_mount` (backup only) keeps the backup root on an external
disk ([Local backups](../concepts/local-backups.md)).

**Backup.** One host program (`_lifecycle/files/wagtail_host.py`) creates the
root, the backup directory and `database/` with the configured owner, group
and mode, restricts every archive directly in the root to `0600`, stops the
unit only with `stop_service` (and starts it again only if it ran or the
stop failed), dumps the database as `postgresql_db: state=dump` does
(`pg_dump <db> --host --port --username <target_opts>` as the become user,
piped through `pigz` or `gzip`, the password as `PGPASSWORD`), writes the
role's `manifest.yml` and packs `<dir>.tar.gz` as `archive: format=gz` packs
a directory (its contents below its name, `0600`). The archive is fetched to
`~/backups/<service_name>` (`local_dir_mode`, a private `0600` file), then the
role's retention removes all but the newest `retain` archives and directories
of the prefix by mtime. `wagtail_backup_metadata_extra`, which the playbook
sets, is not read by the role and has no field.

**Restore.** The same program selects the archive (`latest`: the newest
`*.tar.gz` directly in the root; a name below the root; an absolute path; an
archive or a backup directory), refuses overlapping site, staging and source
paths with ops-library's `preserve.py` (shipped unchanged as
`_lifecycle/files/preserve.py`), unpacks an archive into
`staging_dir`, checks the dump (`gzip -t` and the
`-- PostgreSQL database dump complete` trailer) and, with `dry_run`, stops
there and removes the staging directory. Otherwise it checks the site copy's
space, writes a private passfile, stops the auxiliary units and the unit,
keeps the site directory as a verified `site.pre-restore-*` copy, takes and
verifies the safety dump into it, drops (`WITH (FORCE)` from PostgreSQL 13)
and recreates the database, restores the dump in one transaction, grants
`ALL` on the database, runs the enabled `manage.py` steps as the site user and
starts the units again. A failure after the database was touched leaves the
units stopped; before the SQL replacement committed it brings back the
safety dump with `pg_restore --single-transaction --exit-on-error`. The run
fails with the role's message, removes the passfile directory and reports the
retained copy in every case. As with the role, a failed run leaves the
staging directory; copies are pruned by hand.

Deviations: the archive is written under a hidden name and renamed, so a
failed backup never leaves a partial `latest`; `latest` with no archive fails
with "No Wagtail backup archives found" (the role's expression falls through
to "archive not found: <root>/latest"); the password checks run on the
controller before the first step; a missing `site_path` is refused before
any unit stops (the former role stopped them and only then failed "Require existing
Wagtail site for safety dump"); more than one payload directory in staging is
refused; an unknown or unreadable unit with `stop_service` fails as the systemd module
does.
`archive_format` is `gz` only. Like the
role's `no_log`, the dump, the SQL restore and the recovery `pg_restore` keep
their output to themselves: a failure reports the step and exit status, not
the rows PostgreSQL would print.

Tests: `tests/test_wagtail_lifecycle.py` (plans against the fake connector;
the host program against temporary directories with stubbed `systemctl`,
`runuser`, PostgreSQL clients, `findmnt`, `df`, `du` and `rsync`).
