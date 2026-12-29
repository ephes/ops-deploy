# archive

Port of the `archive_deploy` Ansible role (rsync method) and of the steps
from the former `playbooks/deploy-archive.yml` (removed 2026-11-16): the Django app
`archive` (gunicorn) and the enrichment worker `archive-metadata-worker` on
one SQLite database, behind Traefik, with media in an S3 bucket (RustFS) or on
the local filesystem.

```python
from ops_deploy.services.archive import ArchiveConfig, EchoportTarget, deploy_archive

cfg = ArchiveConfig(
    source_path=Path("~/projects/archive").expanduser(),
    secrets=SecretRef("secrets/prod/archive.yml"),
    media_storage_backend="storages.backends.s3.S3Storage",
    media_storage_bucket_name="archive-media",
    media_storage_endpoint_url="http://127.0.0.1:9020",
    media_storage_access_key_id="archive-media",
    echoport=EchoportTarget(),
)
deploy_archive(cfg, store.load(cfg.secrets))
```

ops-control registers it with secrets from `secrets/prod/archive.yml` (see its
`docs/PYINFRA.md`).

## Secrets

| Key | Required | Used for |
|---|---|---|
| `django_secret_key`, `api_token`, `summary_api_key` | yes, more than 20 characters | `.env` |
| `admin_username`, `admin_password` | yes | admin account (stdin only) |
| `admin_email` | no (empty) | admin account |
| `transcription_api_key` | no (the summary key) | `.env` |
| `media_storage_secret_access_key` | with S3 storage | `.env`, the media migration's alias (stdin only) |

The deploy creates no bucket or account: on RustFS they come from the RustFS
deploy. (The playbook's MinIO bucket and service-account step, `MinioBootstrap`,
is removed with MinIO.)

These keys of the secrets file override the config when present, as the
former playbook's `archive_secrets.<key> | default(...)` did: `summary_api_base`,
`summary_model`, `transcription_api_base`, `transcription_model` and the
`media_storage_*` settings (backend, location, bucket, endpoint, region,
access key id, addressing style). They are validated like config fields.

Values must be single lines (this includes the playbook's assert that the
media secret has no CR or LF: it reaches the media migration as one line on
stdin); `CHANGEME` is refused. Errors name keys, never values.

## Configuration (`ArchiveConfig`)

Defaults follow the role's `defaults/main.yml`.

| Field | Default | Notes |
|---|---|---|
| `source_path` | required | archive checkout; must contain `src/django/manage.py`, `pyproject.toml`, `uv.lock` |
| `service_name`, `worker_service_name` | `archive`, `archive-metadata-worker` | |
| `user` / `site_path` | `archive` / `/home/archive/site` | home is `/home/<user>` |
| `source_excludes` | the role's rsync excludes | VCS/caches, `.env`, `/.env.shell`, `db.sqlite3*`, `archive-media/`, `staticfiles/`, `src/django/gunicorn.ctl` |
| `python_version` | `3.15.3` | `uv sync --python`; a minor series (`3.15`) or one patch release (`3.15.3`) |
| `app_host`, `app_port`, `workers` | `127.0.0.1`, `10041`, `2` | gunicorn |
| `metadata_worker_*`, `*_request_timeout` | `10`, `10`, `15`, `60`, `300` | worker arguments |
| `django_settings_module`, `django_debug` | `config.settings.production`, `false` | |
| `django_allowed_hosts`, `django_csrf_trusted_origins` | `127.0.0.1`, none | |
| `summary_api_base`, `summary_model`, `transcription_api_base`, `transcription_model` | OpenAI, `gpt-4o-mini`, the summary base, `gpt-4o-mini-transcribe` | |
| `media_storage_backend` | `FileSystemStorage` | or `storages.backends.s3.S3Storage` (needs bucket, endpoint, access key and the secret) |
| `media_storage_location` | `<site>/archive-media` | also the local tree the S3 migration reads; a normalized absolute path of letters, digits, `._-/` (inside the site it becomes a sync exclude) |
| `traefik_host`, `traefik_entrypoints`, `traefik_cert_resolver`, `traefik_middlewares` | role defaults | |
| `echoport` | `None` | `EchoportTarget(name, schedule, update_schedule, user, site_path)`: the playbook's backup target |

## What the deploy does

1. Checks secrets and settings (the role's and playbook's asserts) and
   renders both env files; fails before any operation.
2. `system_user`: user, group, `/home/archive`, `site`, `site/staticfiles` (`0750`: only
   the service and root read the database and the media there);
   runtime packages `python3`, `python3-venv`, `sqlite3`, `rsync` (the media
   migration uses `python3`).
3. `.env` (systemd format) and `.env.shell` (double-quoted) through
   `secret_file`, `0600`.
4. With S3 storage: the playbook's local media migration (`mc mirror` and the
   `.minio-migrated` marker, the app's alias imported from stdin into a
   temporary mc configuration), only when the local tree has files newer than
   the marker. It uses the `mc` the Echoport deploy installs.
5. `sync_tree` of the checkout to `site/` (with `--delete`, owned by the
   service user).
6. `uv sync --no-dev --python 3.15.3` if the source changed, the venv is missing
   or runs another Python version, the interpreter was just installed, or
   `uv sync --check` finds packages missing (an earlier sync failed): the release `python_version` names is installed first for the service user when uv does not find it (`ensure_python`, from the pinned uv catalog; a failed download leaves the running venv in place).
   Before any operation, a `uv.lock` in the source that locks certifi or pip
   below the [security floors](../concepts/helpers.md#certifipip-security-floors-ops_deployservices_python_security)
   fails the deploy; after this step `verify_trust` checks the venv read-only
   on every run, also when nothing was synced.
7. `python manage.py migrate` and `collectstatic` (in `src/django`, env from
   `.env.shell`, as the service user) if source, dependencies or env changed.
8. Admin account: a read-only probe (`manage.py shell`) prints, per staff or
   superuser account, digests of name, email and password hash plus the
   hash's algorithm, iterations and salt. The deploy rehashes the configured
   password (pbkdf2_sha256) and runs `ensure_admin_user --password-stdin`
   only if the account is missing or differs. Names and passwords travel on
   stdin.
9. Both units (`service_rollout`: reload on unit change, restart on code,
   dependency or `.env` change); removes the retired
   `archive-quote-classifier` timer/service if present.
10. Traefik route `/etc/traefik/dynamic/archive.yml` from the role's template;
    Traefik restarts only if it changed.
11. Read-only checks: port, then HTTP 200 on `/` (20 tries, 3 s apart).
12. With `echoport`: requires `<echoport site>/manage.py`, then a dry run of
    the playbook's upsert (`manage.py shell` as `echoport`); writes only if
    the target differs. A schedule set in the Echoport UI is kept unless
    `update_schedule`.

## Parity with the role

The deploy ships the role's four templates unchanged and renders them with
Ansible's template options, so `.env`, `.env.shell`, both units and the
Traefik route are **byte-identical** to what the retired role wrote
(`tests/test_archive_golden.py` keeps them so, against goldens in
`tests/golden/archive`). The route has no basic-auth hash, so unlike nyxmon
even the Traefik file stayed untouched on the switch.

Differences, all on the "change only what differs" side:

- migrate, collectstatic, the admin account, the media migration and the
  Echoport upsert run only when needed (the former role and playbook ran them on
  every deploy);
- the role's recursive `chown` of the site is replaced by `--chown` on synced
  files;
- a media location inside the site other than `archive-media/` is excluded
  from the sync too, so `--delete` cannot remove uploads;
- `db.sqlite3*` (also `-journal`/`-wal`) is excluded from the sync, where the
  role excludes only `db.sqlite3`.

Not ported: the git deploy method, `archive_traefik_enabled: false`, and the
`uv_install` role (uv must already be at `/usr/local/bin/uv`).

## Backup (`ArchiveBackupConfig`)

`deploy_archive_backup(ArchiveBackupConfig(prefix=...))` is the port of
the former `playbooks/archive/backup.yml` (removed 2026-11-16). It refuses with the
play's message ("echoport-backup must be registered before Archive backups
can run.") unless `/usr/local/libexec/fastdeploy/echoport-backup/backup.py`
exists, then runs the play's shell task unchanged: a private `mktemp
/tmp/archive-backup-XXXXXX.json` (removed by an `EXIT` trap) with the target's
Echoport environment (`ECHOPORT_DB_PATH=/home/archive/site/db.sqlite3`, no service stop),
handed to the runner with `--config`. The runner uploads the backup to the
object store; nothing is kept on the host or fetched. The run id is
`<prefix>-<UTC %Y-%m-%dT%H-%M-%S>`, the key prefix `<target>/<run id>`. Shared with the Chesslab and Archive
backups: `ops_deploy.services._lifecycle.echoport_runner`
(`tests/test_echoport_runner_backup.py` runs the script through bash).

## Tests

- `tests/test_archive.py` (fake connector): first run, converged second run
  (filesystem and S3), code change, `.env` rotation, admin password rotation,
  worker unit change, route drift, retired units, CR/LF in the media secret,
  pending media migration, Echoport upsert and missing
  Echoport, settings from the secrets file, validation, leak checks.
- `tests/test_archive_golden.py`: the env files, units and route against their goldens.
- `tests/smoke/test_archive_smoke.py` (`just smoke`, needs `ARCHIVE_SOURCE` or
  `PROJECTS_ROOT`): two real deploys plus a fresh-clone run of the committed
  `HEAD`; converged reruns, units active, env files private, migrations
  applied, the admin can authenticate, Traefik serves the app, no secret
  outside its files. Filesystem storage only.
