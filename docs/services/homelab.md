# homelab

Port of the `homelab_deploy` Ansible role (with the `homelab_shared` defaults
it read) as the former playbook ran it with the rsync method: the home dashboard, a
Django app on one SQLite database served by gunicorn (`uv run --no-sync
gunicorn`: the unit starts the venv the deploy's frozen sync built and
checked, without resolving again),
behind Traefik with basic auth outside the internal networks. Backup,
restore ([below](#backup-and-restore)) and removal ([Removal](#removal)) are
ported too.

```python
from ops_deploy.services.homelab import HomelabConfig, deploy_homelab

cfg = HomelabConfig(
    source_path=Path("~/projects/homelab").expanduser(),
    secrets=SecretRef("secrets/prod/homelab.yml"),
    traefik_host="home.example.com",
    django_allowed_hosts="127.0.0.1,home.example.com",
)
deploy_homelab(cfg, store.load(cfg.secrets))
```

ops-control registers it with secrets from two SOPS files (see its
`docs/PYINFRA.md`).

## Secrets

| Key | Required | Used for |
|---|---|---|
| `django_secret_key` | yes | `.env` (`DJANGO_SECRET_KEY`) |
| `basic_auth_password` | yes | Traefik route (bcrypt hash only) |
| `basic_auth_user` | no | Traefik user; falls back to `basic_auth_user` in the config |

Empty values and `CHANGEME` are refused, as the role asserts; values must be
single lines. The former role wrote `.env` unquoted and sourced it with bash for its
`manage.py` steps. The current file is also read by systemd and bash, so `django_secret_key` must also
be printable ASCII without whitespace, quotes, backslashes or
`` $ ` ; & | < > ( ) ~ `` (a value both read the same way). Errors name keys,
never values. `.env` reaches the host only on stdin.

## Configuration (`HomelabConfig`)

Defaults follow the retired role's `homelab_shared/defaults/main.yml`.

| Field | Default | Notes |
|---|---|---|
| `source_path` | required | a homelab checkout with `src/`, `manage.py`, `pyproject.toml`, `uv.lock` (the role's checks); `media/` is synced when present |
| `service_name`, `user`, `group` | `homelab` | `service_name` must equal `user` (the role names the unit after one and starts the other); login shell `/bin/bash` |
| `home`, `site_path` | `/home/homelab`, `.../site` | `.venv`, `.env`, `db.sqlite3`, `staticfiles`, `media`, `cache` below the site |
| `media_subdirs` | `services`, `services/logos` | created below `media` |
| `app_host`, `app_port`, `workers` | `127.0.0.1`, `10010`, `4` | gunicorn |
| `django_settings_module`, `django_admin_url`, `django_debug` | `config.settings.production`, `admin/`, `false` | `.env` |
| `django_allowed_hosts` | `127.0.0.1` | one comma-separated string, as the role's variable |
| `uv_path`, `python_version` | `/usr/local/bin/uv`, `3.15.3` | the venv's interpreter version: a minor series (`3.15`) or one patch release (`3.15.3`) |
| `uv` | `None` | a [`UvInstallConfig`](../base.md#uv_install): run the role's `uv_install` first; its `install_dir` must be `uv_path`'s directory |
| `traefik_host`, `traefik_cert_resolver`, `basic_auth_user` | role defaults | |
| `internal_ip_ranges` | the role's list | clients that skip basic auth |

Not ported, as the former playbook used none of them: `homelab_use_uv: false` (the
role refuses it too), `homelab_service_restart_on_change`,
`homelab_traefik_enabled` and `homelab_basic_auth_enabled` (always on), and
another `homelab_traefik_config_path` (always
`/etc/traefik/dynamic/<service_name>.yml`).

## What the deploy does

1. Checks the secrets and renders `.env` and the route inputs (fails before
   any operation).
2. `system_user` (`/bin/bash`; an existing user is not modified); `home`,
   `site`, `staticfiles`, `cache` and the media subdirectories `0750`: only the
   service and root read there.
3. `sync_tree` of `src/` into `site/src` **without `--delete`** and with the
   role's excludes (`__pycache__`, `*.pyc`, `.pytest_cache`, `.coverage`,
   `htmlcov`, `.mypy_cache`), owned by the service user; `manage.py` (`0755`),
   `pyproject.toml` and `uv.lock` (`0644`) copied. With a `media/` directory
   in the checkout it is synced into `site/media` the same way (no
   `--delete`, `.gitkeep` excluded; no restart).
4. The role's recursive owner fix of the site, when a read-only `find` finds
   a path not owned by the service user (or a directory was created this run).
5. `uv_install` when `uv` is set; then a read-only check that `uv_path` is an
   executable (fails before anything Python-related otherwise).
6. The interpreter: the release `python_version` names is installed first for the service user when uv does not find it (`ensure_python` with `uv_path`, from the pinned uv catalog; a failed download leaves the running venv in place). Then the venv: if `.venv/bin/python --version` fails or reports another
   Python than `python_version` (a patch pin must match exactly), `.venv` is
   removed; a missing venv is created with
   `uv venv --python <version> .venv`. The `venv -> .venv` link is created
   when nothing is at `venv` (an existing one is left alone).
7. `uv sync --frozen --python <python_version>` (with `VIRTUAL_ENV=.venv`, as
   the role) if the venv was created (then without the check: its interpreter
   may only be installed during the run), the source or the copied files
   changed, or a read-only `uv sync --frozen --python <python_version> --check`
   finds the venv out of step with `uv.lock`. `--python` keeps the source's
   `.python-version` from selecting another interpreter. The sync installs the
   project's default groups (homelab's include `dev`); the CPython 3.15.3
   rollout checked them with a wheel-only (`--no-build`) Linux dry run.
8. `.env` through `secret_file`, `0600`, owned by the service user.
9. `manage.py migrate --noinput` (the role's `. .env` in bash) if the code,
   copied files, venv, dependencies or `.env` changed, or a read-only
   `migrate --check --plan` finds unapplied migrations. The check runs only
   when `db.sqlite3`, `.env` and the venv exist.
10. `db.sqlite3` to `homelab:homelab 0600` (the role left it `0644`),
    when a read-only `stat` shows otherwise or the database appeared this run.
11. `manage.py collectstatic --noinput` after the same changes as migrate, or
    when a read-only `collectstatic --dry-run` would copy files.
12. `manage.py add_default_services` after a code change, or when the
    read-only probe `files/default_services_check.py` says it would write.
    The probe runs the command itself through `manage.py shell -c`, with every
    SQL `INSERT`/`UPDATE`/`DELETE`/`REPLACE`/`CREATE`/`DROP`/`ALTER` and every
    file-storage save or delete refused before it happens: "pending" when the
    command tried to write (a missing default service or logo), "current"
    otherwise. The probe runs the command in autocommit, without an outer
    transaction: since homelab `96f7f4e` the command refuses to run inside
    one, and a refused write never reaches the database.
13. Unit file and `service_rollout`: restart on a code, copied file, venv,
    dependency, `.env`, unit or migration change.
14. Traefik route with the role's own template (dual router, the HTTP router
    on `web`). The deployed bcrypt hash is kept while it matches the password,
    as the former role did from ops-library 2.49.1 onward; Traefik is not restarted (its file provider watches the directory, and the
    role had no handler either).

A probe that fails (rather than answering) does not stop planning: its step
runs, and the probe then runs again as a read-only operation that fails the
deploy if it still fails. The probes that run Python as the service user
(`.venv/bin/python --version`, `uv sync --check`, `migrate --check --plan`,
`collectstatic --dry-run` and the default-services probe, in planning and
when probed again) run with `PYTHONDONTWRITEBYTECODE=1`; see
[Ownership and the service user's group](#ownership-and-the-service-users-group). A run that failed after the source sync but before
the restart leaves the old code running: the next run finds the sync current
and does not restart (as chesslab); restart `homelab` by hand then.

## Ownership and the service user's group

The former role created the user with `group` as primary group, but an existing user
only gets `group` appended. A user from before (on one host the primary group
is `users`) writes every new file with its primary group: the venv and
packages from `uv venv`/`uv sync`, bytecode caches (`__pycache__/*.pyc` in
`src` and in the venv) from any Python run, the files `collectstatic` and
`add_default_services` write. The unit runs the service with
`Group=<group>`, so the service itself writes files with `group`.

Planning runs the ownership `find` (step 4) before the probes. A probe that
writes bytecode would leave a file with the wrong group after the run, and
the next run's `find` would plan the `chown` again: a converged host would not
stay converged. So the planning probes run with
`PYTHONDONTWRITEBYTECODE=1`. Only probes get it; the steps that change the host, the unit and `.env` are as in
the role.

Order of the steps that run: as in the role, the owner fix comes before
`uv venv`, `uv sync`, `migrate`, `collectstatic`, `add_default_services` and
the restart. When a run executes one of them (a code, dependency, `.env` or
venv change), files they create may carry the user's primary group until the
next run fixes them, which is then that run's only change (the former role left
the same files and fixes them on its next run too). A run that only fixes
ownership, the database mode or the route executes no Python as the service
user, so the run after it plans no mutating operation. Making the primary
group `group` (as the `django_site` port does) is not part of this port.

## Parity with the role and playbook

The `.env`, unit and Traefik route are **byte-identical** to the retired
role's output (its templates, last checked against ops-library main
`540ede2b`, 2.56.0, are the ones the deploy ships);
`tests/test_homelab_golden.py` keeps them so, against goldens in
`tests/golden/homelab`.

Differences:

- The former role ran `uv sync`, migrations, `collectstatic`,
  `add_default_services` and the recursive `chown` on every deploy; here they
  run only when needed, so a converged deploy changes nothing.
- A migration run also restarts homelab (a retry after a failed run must not
  leave old code on a new schema); the former role restarted only on code, file,
  venv, dependency, `.env` and unit changes.
- `add_default_services` is judged by its effect (any write attempt) rather
  than by its output; the role reports a change only for "Created service" or
  "Updated service", not for a logo it filled in.
- The former role's `synchronize` compared file times. Pyinfra compares file
  contents and skips a sync when only timestamps differ.
- The bcrypt hash is computed on the controller; the role's
  `apache2-utils` package (`htpasswd`) is not installed.
- `uv_install` runs only when `uv` is set. Its default pins uv (0.14.0
  today). With the default options (`update_existing` on, `force_reinstall`
  off) an older pair, or a pair whose binaries are at most the pin but
  disagree or miss one (`uvx`), is reinstalled; a consistent newer pair is
  kept. A pair with a binary newer than the pin that disagrees or misses its
  counterpart stops the deploy instead of downgrading, on every rerun, until
  the pair is fixed by hand. With `uv` unset the deploy
  uses the uv it finds at `uv_path` and refuses before any Python step when
  there is none (as the graphyard port).
- A new user is a system user (`useradd -r`); an existing one is untouched.
- The read-only probes run Python with `PYTHONDONTWRITEBYTECODE=1`. The
  former role had no such probes and ran `migrate`, `collectstatic` and
  `add_default_services` on every deploy, after its owner fix, so its runs
  leave new bytecode caches with the user's primary group behind.

## Removal

`remove_homelab(HomelabRemoveConfig(confirm=True))` ports the
`homelab_remove` role at ops-library `44a532ba`. The defaults are the role's and destructive:
`remove_user`, `remove_home`, `remove_database`, `remove_media` and
`remove_traefik_config` are all `True`; the paths are `homelab_shared`'s
(`/home/homelab`, `/home/homelab/site/db.sqlite3`, `/home/homelab/site/media`,
`/etc/systemd/system/homelab.service`, `/etc/traefik/dynamic/homelab.yml`).

Before any host probe it refuses without `confirm`, and it refuses keeping the
database or media (`remove_database=False` / `remove_media=False`) while the
home or the user goes, because both live inside the home directory, as the
role does. A root account, `/`, a top-level directory or a traversal as a path
is refused.

In the role's order:

1. when the database or the media directory exists and goes, the role's
   pause: this port asks on the controller's terminal (type `yes`) before the
   first change and refuses without a terminal unless `auto_confirm=True`
   (the role's `homelab_remove_auto_confirm`). This is stricter than the
   role: Ansible's `pause` went on without waiting when stdin was not a
   terminal;
2. only when the unit file exists (a dangling link counts, as for `stat`):
   stop, then disable the unit (failures ignored, as `failed_when: false`),
   remove the unit file and reload systemd;
3. remove the Traefik route (behind the Traefik transaction guard);
4. remove the database with `-wal` and `-shm`, the media directory, the home
   directory (only when it exists and the user stays) and the account
   (`userdel`, with `-r` when the home goes; a failure stops the removal).

The role's plan, warning and summary messages are not printed; the role's
informational re-check of the route is not run. No secrets are read; Echoport
archives stay.

## Backup and restore

`ops_deploy.services.homelab` also ports `homelab_backup` and
`homelab_restore` (with the `homelab_shared` defaults). Neither needs
secrets. Pyinfra can restore archives written by the former backup role.

| Function | Config | Role |
|---|---|---|
| `deploy_homelab_backup` | `HomelabBackupConfig(host_name=...)` | `homelab_backup` |
| `deploy_homelab_restore` | `HomelabRestoreConfig(host_name=...)` | `homelab_restore` |

The fields are the roles' variables without the `homelab_`,
`homelab_backup_` or `homelab_restore_` prefix (in the backup config `owner`
and `group` are the archive's, `homelab_backup_owner`/`_group`;
`homelab_restore_root` is `search_root` and
`homelab_restore_metadata_required_fields` is `required_fields`) (`site_path`, `root`,
`include_*`, `force_stop`, `archive`, `dry_run`, `create_safe_snapshot`,
`safe_snapshot_delete`, `healthcheck_url`, ...). `host_name` is the
inventory name written into `metadata.yml`; `ops_library_version` is the
archive metadata field kept from the former roles. Ops-control sets it to
`unknown` for backup and restore. Restore compares the value in
`metadata.yml` with the configured value and stops on a mismatch unless
`allow_version_mismatch` is set. To restore a versioned legacy archive with
validation enabled, set `HomelabRestoreConfig.ops_library_version` to the
`ops_library_version` recorded in the selected archive's `metadata.yml`.
`required_mount` and `retain_count`/`retain_days`
work as for the other ports ([Local backups](../concepts/local-backups.md)).

**Backup.** It refuses to start without the site directory. It records the
site's git commit (`unknown` without a repository), then one host script
creates `/opt/backups/homelab/<prefix>-<timestamp>/` with `database`,
`static`, `media`, `cache`, `configs` and `env` (`root:root 0700`),
restricts older archives in the root to `0600`, and copies the database with
`sqlite3 .backup` (4 attempts, 2 s apart). `sqlite3` and `runuser` must be
installed; without them the backup fails before homelab is stopped. The
`database` directory stays `root:root 0700` until the snapshot is verified.
The backup holds the host's Homelab restore lock from its first site check
through the snapshot. A competing backup or writing restore fails immediately
on lock contention. Packing and fetching use the completed snapshot.
When all hot attempts fail, or with `force_stop`, the backup checks the
service state. It copies offline while an inactive or failed service stays down. For
an active service it stops the service and attempts to restart it even if
the stop or SQLite copy fails. An unexpected state or failed stop aborts the copy. The database owner creates a private snapshot in `/var/tmp` (allow space
for one database copy) before it is copied into the backup tree.
Both modes include committed WAL data and
require `PRAGMA integrity_check` on the copy to return exactly `ok`. A failed
restart fails the backup before archiving. It then copies static and media (cache only with
`include_cache`) with `rsync -a --delete`, `.env`, the unit and the Traefik
route (`0600`), writes the role's `metadata.yml` (`sqlite_mode` `hot`,
`offline` or `missing`) and `manifest.sha256`, packs `<dir>.tar.gz`
(`0600`) and fetches it into `~/backups/homelab` (`0700`, the copy `0600`).

With checksums enabled, the backup hashes every regular payload file, including
nested files named `manifest.sha256`. A listing, sort or checksum failure stops
the backup before packing. Restore checks the entries recorded in the archive's
root manifest. Restore and dry-run validation require one matching checksum for every
regular payload file. Missing, malformed or incomplete manifests stop the run
before service actions. For an independently verified legacy archive without
complete checksums, explicitly set `validate_checksums=False` on
`HomelabRestoreConfig` for that restore.

**Restore.** One host script, in the role's order:

1. Create a unique work directory under `staging_dir`, pick `latest` (the newest `*.tar.gz` by
   mtime directly in the search root) or a name below it, unpack it, check
   `slug: homelab`, the required fields (`slug`, `timestamp`, `host`), the
   ops-library version and `manifest.sha256`, and print the plan.
   If the archive contains a database, it must be a regular file that
   resolves inside staging, has no archived `-wal`, `-shm` or `-journal`
   file next to it and carries the SQLite file header, and the
   target's `sqlite3` must report `ok` for its integrity check in staging. An archive without a database
   leaves the live database in place.
2. With `dry_run`, stop here.
3. Acquire the host's Homelab restore lock
   (`/run/ops-deploy-homelab-restore.lock`, `0600`). A competing writer exits
   before any service call. The lock is released automatically when the restore
   exits. With `create_safe_snapshot`, it reserves
   `<site>.pre-restore-<timestamp>.incomplete`. An existing partial or
   completed copy for that timestamp stops the restore before any service call. A reserved copy that stays
   empty is removed again on exit. The `manage.py` runs as `homelab` do not
   receive the lock's descriptor; the restore keeps holding it while they run. When the archived route differs from the live one and a Traefik
   transaction holds its lock, stop here too (nothing changed yet). A lock
   taken later, during the copy, leaves the route as it is; the restore
   finishes, starts `homelab` and then fails, keeping the pre-restore copy.
4. Record the service state and stop `homelab`. A failed stop aborts the restore and attempts to start a previously running service.
   Once the site copy succeeds, rename it to `<site>.pre-restore-<timestamp>`.
   If copying fails, the original site is untouched. The restore starts a previously
   running service again and reports a failed start. A nonempty partial copy keeps
   its `.incomplete` suffix and must never be used for recovery.
5. Put back static, media and cache
   (`rsync -a --checksum`, with `--delete` when configured), the database (copied beside the live file, then the stale
   `-wal`/`-shm`/`-journal` go and the copy is renamed into place), all with the deploy's modes (directories `0750`,
   database `0600`), `.env`, the unit and the route, fix ownership, reload systemd and
   Traefik when their files changed, run `manage.py check --deploy` and
   `showmigrations` as `homelab`, check the database's integrity, restart
   `homelab` and probe the health URL (6 tries, 3 s apart).

A failure during live writes leaves the service stopped and the completed site copy
available for manual recovery when snapshots are enabled.

Cleanup removes only the current work directory. With `cleanup=False`, the
script keeps it and prints its path. Each retained copy can include the database
and `.env`. Remove that directory by hand after inspection. Payloads left by
older restores directly under the base also need manual removal.
The staging base stays in place. It must
be a real directory (not a symlink) owned by the restore user that denies group
and other write access, and `staging_mode` must not grant group or other write
either. The restore checks every path component from `/` down: each must be
a real directory (a symlinked component is refused; give the resolved path)
owned by root or the restore user and be writable by others only when sticky
(as `/tmp`); a missing part is created with mode `0700`. Otherwise the restore
refuses before it unpacks anything. The same refusal follows when another user created the base
first (for example the default `/tmp/homelab-restore`); remove it or set
`staging_dir` to a root-controlled path. Keep it
outside the site and restored paths. It must not contain those paths or the search root.
Comparing file contents catches same-size changes with matching timestamps. Reading large
media trees can prolong downtime. The plan restores static, media and cache only when the corresponding
`include_*` value is explicitly true and the archive contains a real
directory. This includes an empty tree, which clears the destination when
`use_rsync_delete` is enabled (static only without `rebuild_static`, which
runs `collectstatic` instead, only when the site has an `.env` after the
restore, and leaves files it does not manage). "Explicitly true" means one
plain top-level `include_*: true` line with `true`, `True` or `TRUE`
(`TrUe`, `yes` and the like are not true). False, missing, duplicate or unrecognized
flags (also a second spelling such as `include_media : false`) skip the
tree, including ownership repair and static rebuilding. `metadata.yml` is
read only in the one-line form the backup writes (printable ASCII, plain
keys, every value closed on its line, `- ` items in column 0 only below a key without a
value); any other line (a multi-line, escaped or commented value, a quoted,
explicit, aliased or tagged key, a document marker, a tab, CR or another
line break) skips every optional tree. A skipped destination
that does not exist is created empty (the unit names it), an existing one keeps
its contents, owner and mode. A planned destination below or behind a
symlink to a skipped one, or a skipped destination that is a dangling
symlink, stops the restore before homelab is stopped. Both dry runs and live
restores also reject two planned copies to the same directory or nested
directories, including through symlinks. The error names both archive directories.
For a legacy archive, extract any skipped files separately and reconcile
them by hand. New backups omit an included source that was absent.
The safety copy covers only the site. A failed restore keeps and reports it.
A successful restore removes it only with `safe_snapshot_delete`.
Restored directories receive their configured modes after copying. The systemd and Traefik
reloads follow content changes only. `sqlite3`, the controller directory's
`0700` and the `*.tar.gz` pattern of `latest` are fixed, not configurable.

Tests: `tests/test_homelab_backup_restore.py` (planned settings, and both
scripts end to end in a temporary tree with stubbed `systemctl`, `runuser`
and `curl`).

