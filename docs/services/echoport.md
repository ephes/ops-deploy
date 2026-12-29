# echoport

Port of the `echoport_deploy` Ansible role (rsync method, uv) and of the steps
from the former `playbooks/deploy-echoport.yml` (removed 2026-11-16): the loopback
listener check and the Nyxmon health check. Echoport is the backup
orchestrator: a Django app (granian) on one SQLite database, behind Traefik,
with three cron jobs of the service user (scheduled backups, retention cleanup,
nightly staging database refresh).

```python
from ops_deploy.services.echoport import EchoportConfig, NyxmonCheck, deploy_echoport

cfg = EchoportConfig(
    source_path=Path("~/projects/echoport").expanduser(),
    secrets=SecretRef("secrets/prod/echoport.yml"),
    traefik_host="echoport.example.com",
    django_allowed_hosts=("127.0.0.1", "echoport.example.com"),
    minio_url="http://127.0.0.1:9020",
    nyxmon=NyxmonCheck(),
)
deploy_echoport(cfg, store.load(cfg.secrets))
```

With `minio_account=MinioAccount()` (as ops-control configures it) the cleanup
user's alias uses the scoped account `echoport-retention` instead of the
store's root account, and the deploy creates or updates that account through
RustFS's native admin API first (the `minio_*` names are historical; they name
rendered settings such as `MINIO_ALIAS` and stay). ops-control
registers it with secrets from three SOPS files (see its `docs/PYINFRA.md`).

## Secrets

| Key | Required | Used for |
|---|---|---|
| `django_secret_key` | yes | `.env` (`SECRET_KEY`) |
| `fastdeploy_base_url`, `fastdeploy_service_token` | yes | `.env` |
| `admin_username`, `admin_password` | yes | admin account (stdin only) |
| `admin_email` | no (empty: not enforced) | admin account |
| `basic_auth_password` | with Traefik and `basic_auth_enabled` | the route's bcrypt hash (computed on the controller) |
| `basic_auth_user` | no (`admin`) | the route's basic auth user |
| `minio_secret_key` | with `cleanup_enabled` or `minio_account` | the cleanup user's `mc` alias and, with `minio_account`, the account's secret (stdin only) |
| `minio_access_key` | with `cleanup_enabled` and no `minio_account` | the cleanup user's `mc` alias; refused with `minio_account` (its user is derived from the account name) |

Values must be single lines. `django_secret_key` must not be `CHANGEME` or the
role's development key; `minio_secret_key` and `basic_auth_password` must not
be `CHANGEME`. With `minio_account`, `minio_secret_key` must have 32 to 40
characters (the input check of `minio_deploy`'s `backup_account`). Errors name
keys, never values.

## Configuration (`EchoportConfig`)

Defaults follow the role's `defaults/main.yml`.

| Field | Default | Notes |
|---|---|---|
| `source_path` | required | echoport checkout; needs `src/django/manage.py`, `pyproject.toml`, `uv.lock` and every `rsync_additional_paths` entry |
| `service_name` | `echoport` | |
| `user`, `group`, `home`, `site_path` | `echoport`, `echoport`, `/home/echoport`, `/home/echoport/site` | the site is below the home |
| `rsync_additional_paths` | `("src/backups/",)` | synced below the site (the package the venv installs from); each must be `src/<name>...` without `.` or `..` components, so it can never reach the site root or its state |
| `python_version` | `3.15.3` | `uv sync --python`; a release missing from uv's store is installed first (`ensure_python`), then a venv on another Python is removed; a minor series (`3.15`) or one patch release (`3.15.3`) |
| `app_host`, `app_port`, `workers` | `127.0.0.1`, `10018`, `2` | the host must stay on loopback (Echoport answers unauthenticated monitoring requests) |
| `allowed_path_prefixes` | `/home/ /opt/ /var/lib/ /mnt/cryptdata/` | `ECHOPORT_ALLOWED_PATH_PREFIXES` |
| `stale_run_grace_seconds`, `late_result_window_seconds`, `health_overdue_grace_minutes` | none | left out of `.env` unless set |
| `django_settings_module`, `django_allowed_hosts`, `django_debug` | `config.settings.production`, `127.0.0.1`, `false` | |
| `traefik_enabled`, `traefik_host`, `traefik_cert_resolver`, `traefik_middlewares` | `true`, `echoport.example.com`, none, none | |
| `basic_auth_enabled`, `basic_auth_user`, `internal_ip_ranges` | `true`, `admin`, five private ranges | dual router: no auth from the internal ranges, basic auth from everywhere else |
| `scheduler_enabled`, `scheduler_interval` | `true`, `*/5` | crontab minute field |
| `cleanup_enabled`, `cleanup_hour` | `true`, `3` | needs `minio_url` |
| `minio_mc_path`, `minio_alias`, `minio_url`, `minio_verify_bucket` | `/usr/local/bin/mc`, `minio`, none, `backups` | the cleanup user's alias and the bucket it must reach |
| `minio_account` | `None` | `MinioAccount(name, bucket, allow_put, allow_delete, policy_dir, provisioner, rustfs_env_file, provision)`, defaults `echoport-retention`, `backups`, `false`, `true`, `/etc/minio/policies`, `rustfs_admin` (the only value), `/etc/default/rustfs`, `true`: the alias's own account (see below); needs `cleanup_enabled` |
| `store_aliases` | `()` | `StoreAlias(alias, url, verify_bucket, account)`: one more alias of the cleanup user per other object store, each with its own account there (see "One alias per store"); needs `minio_account` |
| `staging_db_refresh_*` | off | `enabled`, `hour` (`2`), `minute` (`20`), `targets`, `triggered_by` |
| `token_warn_days` | `21` | the daily token check fails when a service token expires within this many days (step 15) |
| `logrotate_enabled`, `logrotate_keep`, `logrotate_max_size` | `true`, `12`, `50M` | logrotate for the enabled cron jobs' logs in `/etc/logrotate.d/echoport` (fixed path; see step 11); needs a `home` of letters, digits, `/`, `.`, `_`, `-` |
| `nyxmon` | `None` | `NyxmonCheck(...)`: the playbook's Nyxmon check (see below) |

Not ported: the pip/venv branch (`echoport_use_uv: false`), a pyproject other
than the checkout's (`echoport_use_source_pyproject: false`),
`echoport_rsync_extra_files`, `echoport_skip_django_manage`, the unused
`echoport_django_admin_url`, `echoport_service_restart_on_change: false`, and
the `uv_install` role (uv must already be at `/usr/local/bin/uv`, see
`deploy_uv_install`). Of the playbook's MinIO account steps: its fallback to
MinIO's root account while `secrets/prod/minio-backup-accounts.yml` has no
`echoport-retention` secret (ops-control requires that secret, so the root
credentials never leave the controller) and its ops-library version assert.

## The pinned `mc`: `ops_deploy.services._echoport.mc`

`install_mc(path="/usr/local/bin/mc")` installs the pinned `mc`
(`MC_VERSION` `RELEASE.2025-08-13T08-35-41Z`, linux-amd64, `MC_SHA256`),
`root:root 0755`. A file that already has the pinned sha256 is kept and only
its owner and mode are enforced, so a converged host plans no change; anything
else is downloaded with `curl` into a private temporary directory next to the
target, checked with `sha256sum -c` and only then moved over it. The Echoport
deploy and the Echoport runner registrations call it before they configure
their `mc` aliases. `pinned_binary(path, checksum, url, title)` is the same
for another single-file release.

## What the deploy does

1. Checks secrets and renders the env file; fails before any operation.
   Then the pinned `mc` at `minio_mc_path` (`ops_deploy.services._echoport.mc.install_mc`:
   kept when its sha256 is the pinned one, else downloaded and verified;
   `root:root 0755`), which Echoport (`MINIO_MC_PATH`) and the cleanup alias
   use. While planning, a host without `mc` reads the alias as missing.
2. With `minio_account`, the playbook's `backup_account` include of
   `minio_deploy`, on RustFS, before anything else: a read-only check that
   RustFS's admin API answers with the root credentials of `rustfs_env_file`
   (no change without it); `/etc/minio/policies` (`0750`, the path is kept) and
   the policy `backup-echoport-retention.json` (`0640`, the role's template:
   list, read (`GetObject`, `GetObjectVersion`) and delete in the whole bucket,
   no `PutObject`); `create-policy` when the file changed or the server's
   policy is missing or differs; `add-user` (user and secret on stdin, output
   withheld) for the user `bk-` + the first 17 hex digits of SHA-256 of the
   name, when the user is missing or the secret is not proven (the cleanup
   user's alias does not already hold it, or cannot list the bucket with it);
   `attach` when the policy is not attached. A read-only probe (the account's
   secret is not an argument) decides; a read-only check at the end is the
   role's last assert: the user is enabled, holds exactly that policy, belongs
   to no group, and the policy holds the document. The root credentials never
   leave the host.
3. `system_user`: group, user, `/home/echoport`, `site`, `site/cache`,
   `logs`. The site is `0750`, because the database is in it; the home and
   `logs` stay `0755` for a log shipper with its own account. An existing user is not modified (on macmini it is a non-system
   user with group `users`, which the role created without a system flag);
   differences are logged as warnings.
4. `sync_tree` of `src/django/` to `site/` (`--delete`, files owned by the
   service user; the role's excludes, so `db.sqlite3*`, `media/`,
   `staticfiles/`, `cache`, `src/` and the files the deploy writes itself
   survive), then `src/backups/` to `site/src/backups/`, then
   `pyproject.toml` and `uv.lock` next to `manage.py`. If anything below the
   site is not owned by the service user, the role's recursive `chown` runs
   (the owner only: processes started by `runuser` or cron have the user's
   primary group, so group drift would reappear after every run).
5. The release `python_version` names is installed first for the service user
   when uv does not find it (`ensure_python`, from the pinned uv catalog; a
   failed download leaves the running venv in place). A venv whose Python does
   not run, or is not `python_version`, is removed.
   `uv sync --frozen --no-dev --no-default-groups --python <version>` runs if
   a source file changed, the venv is missing, the interpreter was just
   installed or `uv sync --check` finds packages missing (an earlier sync
   failed); `site/venv` links to `.venv`.
   Before any operation, a `uv.lock` in the source that locks certifi or pip
   below the [security floors](../concepts/helpers.md#certifipip-security-floors-ops_deployservices_python_security)
   fails the deploy; after this step `verify_trust` checks the venv read-only
   on every run, also when nothing was synced.
6. `.env` (`0600`) through `secret_file`.
7. `manage.py migrate --noinput` when anything above changed or a probe
   (`migrate --check`, read-only) finds pending migrations (also after an
   earlier run that synced but failed; the service is then restarted, since its
   workers still run the old code); `collectstatic --noinput` when
   anything changed or the manifest `staticfiles/staticfiles.json` is missing.
   Both run as the service user in the site root with only
   `DJANGO_SETTINGS_MODULE` in the environment; the settings read `.env`.
8. Admin account: a read-only probe (`manage.py shell`) prints digests of
   each staff or superuser account (name, email, password hash) and the hash's
   algorithm, iterations and salt. The deploy rehashes the configured password
   (pbkdf2_sha256) and runs `ensure_superuser` only if the account is missing
   or differs. Name, email and password travel on stdin.
9. The unit (`service_rollout`: reload on unit change, restart on code,
   dependency, `.env`, migration or unit change, not right after this run started it).
10. The Traefik route `/etc/traefik/dynamic/echoport.yml` from the role's
    template. The bcrypt hash is computed on the controller; the hash in the
    deployed file is reused while it still verifies against the password, so
    the route (and Traefik) stay untouched. Traefik restarts only if it changed.
11. The crontab of the service user, in the format of Ansible's `cron` module
    (`#Ansible: <name>` above the job): `Echoport scheduled backups`,
    `Echoport cleanup old backups`, `Echoport staging DB refresh`, each present
    or absent as configured, with their log files (`0640`) and, for the staging
    refresh, `staging-db-refresh.sh` (`0750`). A script reads the crontab,
    changes only the job's two lines (a header-less identical job line is
    adopted, as the former role did) and writes it back only if something
    differs, so other entries survive and no duplicate is added.
    `/etc/logrotate.d/echoport` (`root:root 0644`) rotates the enabled jobs'
    logs weekly or from `logrotate_max_size`, as the service user (`su`: the
    log directory is not root's), keeping `logrotate_keep` compressed copies;
    `create` is enough because each cron run reopens its log. Without
    `logrotate_enabled` or without any job the file is removed. Before
    2026-11-19 nothing rotated them (macmini: `scheduler.log` 263 MB,
    `cleanup.log` 111 MB).
12. With `cleanup_enabled`: the service user's `mc` alias (with
    `minio_account`: its user and `minio_secret_key`). A read-only probe
    prints a digest of the stored URL and credentials; if it differs from the
    configured ones, `mc alias import` is run with the credentials on stdin
    (the former role's `mc alias set` put them in the host's process list). Then a
    read-only `mc ls <alias>/<bucket>` proves the bucket is reachable. The
    same for each of `store_aliases`, after `minio_alias`.
13. Read-only checks: Echoport listens on the app port and only on
    `127.0.0.1` (15 tries, 2 s apart).
14. With `nyxmon`: if `/home/nyxmon/site/db.sqlite3` exists, a dry run of the
    playbook's upsert (as `nyxmon`, SQLite opened read-only) and, only if it
    reports a difference, the upsert itself (service `echoport` and the
    `json-metrics` check on `/api/health/` with the four target freshness
    conditions and the backup-window suppression). The check reaches the
    script as JSON on stdin in both passes, never on the command line.
    Without the database it warns and skips, like the playbook.

15. `echoport-token-check.timer` runs Echoport's `manage.py check_service_tokens
    --warn-days <token_warn_days>` every day at 07:20 as the service user. The
    run fails when the global FastDeploy service token or the token of a target
    that is not disabled expires within that time, has expired or cannot be
    used; its journal lists name, expiry and status, never a token. It renews
    nothing and alarms nobody by itself: [timer_watch](timer_watch.md) reports
    the failed run. After renewing a token,
    `systemctl start echoport-token-check.service` clears it at once. Before
    pinning a commit without this timer, stop and disable it and remove
    both units: an older deploy leaves them in place.

## Rendered files

The deploy ships the role's four templates unchanged and renders them with
Ansible's template options (including its `quote` filter), so `.env`, the
unit, the Traefik route (given the same hash) and `staging-db-refresh.sh`
stayed **byte-identical** to what Ansible wrote when the hosts moved over. The
MinIO account's policy file is `minio_deploy`'s
`backup-account-policy.json.j2`; since 2026-12-18 its bucket statement also
allows `s3:GetBucketObjectLockConfiguration` (obs-2026-12-18-2): `mc cp`
reads the bucket's object lock settings before every upload, and RustFS
logged an `AccessDenied` for each backup run without it (about 65 a day on
fractal; the uploads went on). The action reads bucket metadata only.
`tests/test_echoport_golden.py` keeps these files as hosts have them
(`tests/golden/echoport`, see [Testing](../concepts/testing.md)).

### Other S3 stores

Echoport's cleanup job and the alias are store-neutral: `mc rm`, `mc ls` and
`mc stat` behave the same against any S3 store (checked against RustFS 1.0.3
with mc RELEASE.2025-08-13, including the `--json` "Object does not exist"
error Echoport reads). Only creating the account is store-specific.
`_minio_account` runs it through an `AccountProvisioner` (`deploy.py`):
`require_admin`, `state` (probe/verify), `create_policy`, `add_user` (stdin)
and `attach_policy`, each a shell command. `MinioAccount.provisioner` names
the implementation; `rustfs_admin` (`RustfsAdminProvisioner`) is the only one
(`mc_admin`, MinIO's admin API through root's `mc` alias, is removed with
MinIO). It speaks RustFS's native admin API (`/rustfs/admin/v3`). Every
command runs `files/rustfs_account.py` with the RustFS deploy's
`files/iam_host.py` loaded as its library
(`ops_deploy.services.rustfs.deploy.iam_client_command`), so there is one
SigV4 client. It reads the root credentials, the loopback address and the
region from RustFS's root-only environment file on the host
(`rustfs_env_file`, what `services/rustfs` writes); they never reach the
controller or a command line. A disabled user refuses instead of being
upserted (like the RustFS deploy, which never enables a user). `attach` adds
the policy and keeps others, so verify then refuses the extra ones.

The provisioner compares policies after normalizing statement order,
Action/Resource sets and Condition string values. Condition string-list order is
ignored, and a scalar string equals a one-element list for every operator and key.
Different Condition values still differ.

Point `minio_url` at the RustFS primary; with that one alias, the retention
job and `mc stat` checks reach only the store it names.

When the primary runs on another host, its own deploy has to create the
account. Set `provision=False` then: step 2 is left out, so this deploy needs
no RustFS on its host. The alias uses the account as before, and step 12 still
proves it against the store. An account that this deploy created on a local
RustFS earlier stays there.

### One alias per store

While targets move from one store to another one at a time, the cleanup user
needs an alias for each store, and the caller picks one per target (the
upload check through `EchoportSite.minio_alias`, Echoport's retention per
target). `store_aliases` adds them next to `minio_alias`: for example
`StoreAlias(alias="rustfs", url="http://127.0.0.1:9020",
account=MinioAccount())`. For each, before anything else, step 2 runs with
that alias's account, and step 12
imports and proves that alias; step names carry ` (<alias>)`, the steps of
`minio_alias` keep theirs. Every account takes `minio_secret_key`; with the
same `name` it is the same user and policy on each store. Refused: two
aliases with one name or one URL (retention would read the wrong store, where
every object counts as already deleted), accounts sharing a policy file with
different grants, and `store_aliases` without `minio_account`. Removing an
entry later does not remove its alias or account from the host.
`tests/test_echoport_rustfs_account_docker.py` runs every provisioner command
against a real RustFS 1.1.0 container (`just test-echoport-rustfs`, needs
Docker): probe states, policy round trip, upsert and rotation, attach, what
the account may and may not do, the refusals, and no credential in any output.

Differences, all on the "change only what differs" side:

- migrate, collectstatic, the admin account, the account's policy and user
  (the former role created the policy and upserted the user on every run), the `mc`
  alias, the crontab and the Nyxmon check run only when needed (the former role and playbook ran migrate,
  collectstatic and `ensure_superuser` on every deploy and rewrote the route
  with a fresh bcrypt hash, so Traefik restarted every time);
- the recursive `chown` of the site runs only when a file is not owned by the
  service user (the former role also reset the group on every run and reported it as a change);
- the venv is removed and recreated only when it is broken or on the wrong
  Python, as in the role;
- `db.sqlite3-*` (journal, WAL, SHM) is excluded from the sync as the role's
  `db.sqlite3-*` exclude does, and the role's file-time comparison is a
  checksum comparison here, so differing timestamps alone do not trigger a sync.

## Tests

- `tests/test_echoport.py` (fake connector): first run, converged second run,
  code change, package source change, lockfile change, secret rotation, admin
  password rotation, unit and route drift, basic auth rotation, each cron job,
  disabled jobs, missing log files and staging script, the logrotate file, `mc` alias drift and an
  unreachable bucket, the scoped account on RustFS (each probe state, policy
  file drift, a secret the store refuses, secret rotation, missing RustFS
  admin access, a failed verification, the derived user name and secret
  rules), pending migrations, missing static manifest, a venv on
  the wrong Python, foreign-owned files, the Nyxmon check (differs, missing
  database, payload), a listener failure, validation, leak checks.
- `tests/test_echoport_golden.py`: the env file, unit, staging script, route
  and account policy against the recorded renders, and what the policy grants.
- `tests/test_echoport_scripts.py`: the host scripts run against a stand-in
  `crontab`, a stand-in `mc` and a real SQLite file (Ansible's header format,
  adoption, removal, the Nyxmon upsert and its dry run, the MinIO account
  probe and its final check).
- `tests/smoke/test_echoport_smoke.py` (`just smoke`, needs `ECHOPORT_SOURCE`
  or `PROJECTS_ROOT`): real deploys of the committed `HEAD` (first, converged,
  a fresh clone, a code change); no secret outside its files, the database
  kept across the code change, units, loopback listener, the route's basic
  auth, the crontab. No MinIO and no Nyxmon.
