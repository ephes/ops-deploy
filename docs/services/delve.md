# delve

Port of the `delve_deploy` Ansible role: the Delve backend, one static Go
binary (`delved`) run as a systemd unit behind Traefik, with its state in one
SQLite database under `data_dir`. Also installs the Discovery collector
oneshot and timer (the timer stays disabled unless configured).

```python
from ops_deploy.services.delve import DelveConfig, build_delved, deploy_delve

binary = build_delved(Path("~/projects/podcast/apps/delve-backend").expanduser(), Path(tmp) / "delved")
cfg = DelveConfig(binary_path=binary, secrets=SecretRef("secrets/prod/delve.yml"), traefik_host="delve.example.org")
deploy_delve(cfg, store.load(cfg.secrets))
```

ops-control registers it for macmini (see its `docs/PYINFRA.md`).

## Building the binary

`build_delved(source_path, output, goarch="amd64")` runs the playbook's
pre-task on the controller: `go build -trimpath -ldflags=-s -ldflags=-w -o
OUTPUT ./cmd/delved` with `GOOS=linux`, `CGO_ENABLED=0`. Go builds are
reproducible, so the same source and toolchain give the same bytes and an
unchanged checkout uploads nothing and restarts nothing. `goarch="arm64"`
exists for the arm64 lima smoke VM.

## Secrets

| Key | Required | Used for |
|---|---|---|
| `session_secret` | yes | `DELVE_SESSION_SECRET`; at least 16 characters (the binary refuses less) |
| `dogfood_token` | no | `DELVE_DOGFOOD_TOKEN`; left out when missing or empty |
| `voxhelm_token` | with the analysis and `voxhelm_url` | Delve's voxhelm producer token, written to `voxhelm_token_path` (never into the env file) |
| `detector_api_key` | with the analysis and `detector_url` | the detector `llama-server`'s API key, written to `detector_api_key_path` |

Values must be single lines without `"` or `\` (they are written inside
double quotes in the env file); errors name keys, never values. The two
analysis secrets must also be at least 32 characters and not `CHANGEME` (the
role's check); they are checked before any operation runs. The detector API
key must match `DETECTOR_API_KEY_PATTERN` (`^[A-Za-z0-9._~+/=-]{32,}\Z`, the
pattern of ops-library's `llama_server_deploy` and `delve_deploy`):
llama-server reads its key file line by line without trimming and skips empty
lines and lines starting with `#`, so a key outside that set could be ignored
and leave the detector unauthenticated. `openssl rand -hex 32` makes one.

## Configuration (`DelveConfig`)

The role's variables without the `delve_` prefix; defaults follow its
`defaults/main.yml`.

| Field | Default | Notes |
|---|---|---|
| `binary_path` | required | the built binary on the controller |
| `service_name`, `user`, `group` | `delve` | |
| `site_path` | `/opt/delve` | the role's `install_dir`; the binary is `<site_path>/delved` |
| `data_dir`, `config_dir` | `/var/lib/delve`, `/etc/delve` | env file `<config_dir>/delve.env` |
| `listen_address`, `port` | `127.0.0.1`, `10026` | |
| `public_url`, `traefik_host` | `https://delve.example.com`, `delve.example.com` | |
| `traefik_enabled`, `traefik_entrypoints`, `traefik_cert_resolver` | `true`, `("web-secure",)`, `""` | empty resolver: `tls: {}` |
| `traefik_admin_ip_allowlist` | `DEFAULT_INTERNAL_IP_RANGES` (LAN + tailnet) | sources that may reach `/admin`; empty serves it to everyone |
| `admin_emails`, `apple_client_id`, `env` | `""` | left out of the env file when empty |
| `apple_server_notifications`, `profile_legacy_reregister`, `apple_signin_legacy_no_nonce` | `None` | `None` leaves the variable out (the role's empty string); notifications need `apple_client_id` |
| `storekit_root_certs_path` | `None` | a host path enables StoreKit; then `storekit_bundle_id` and `storekit_product_ids` are required |
| `storekit_allowed_environments` | `None` (not rendered: delved accepts `Production` only) | App Store environments that may unlock Pro, rendered as `DELVE_STOREKIT_ALLOWED_ENVIRONMENTS` (comma-joined): `Production`, `Sandbox`, `Xcode`, `LocalTesting`; non-empty, no duplicates, needs StoreKit. Honoured by delved from podcast `04c410da`; older delved ignores the line and accepts every environment |
| `storekit_root_certs_src` | bundled Apple Root CA - G3 PEM | |
| `discovery_collector_timer_enabled`, `discovery_collector_timer_state` | `false`, `started` | |
| `discovery_collector_calendar`, `discovery_collector_randomized_delay_sec` | `*-*-* 03,15:17:00`, `3600` | |
| `discovery_collector_concurrency` | `2` | 2-8 |
| `discovery_poll_interval_seconds`, `discovery_poll_jitter_seconds` | `43200`, `3600` | interval 6-24 h |
| `discovery_episode_ttl_seconds`, `discovery_max_items_per_feed`, `discovery_max_sources_per_run` | `7776000`, `100`, `100` | items ≤ 500, sources ≤ 100 |
| `systemd_nofile` | `65536` | |
| `healthcheck_enabled`, `healthcheck_timeout`, `healthcheck_retries` | `true`, `30`, `10` | |
| `public_health_check` | `false` | also check `/health` through Traefik (see below) |
| `packages` | `("ca-certificates",)` | |
| `smart_skip_analysis` | `false` | server ad analysis (below); off renders none of the fields after it |
| `smart_skip_analysis_profile_src` | `None` | the analysis profile JSON on the controller; required when on, must be a JSON object |
| `smart_skip_analysis_profile_path` | `<config_dir>/smart-skip-analysis-profile.json` | `DELVE_SMART_SKIP_ANALYSIS_PROFILE` |
| `analysis_media_dir` | `None` | `DELVE_ANALYSIS_MEDIA_DIR`; `None`: Delve's `<data_dir>/smart-skip-media`. Not the data directory itself |
| `analysis_media_disk_cap_bytes` | `None` | `DELVE_ANALYSIS_MEDIA_DISK_CAP_BYTES` (Delve's default 20 GB) |
| `ffprobe_path`, `ffmpeg_path` | `None` | `DELVE_FFPROBE_PATH`, `DELVE_FFMPEG_PATH`; `None`: on `PATH` |
| `smart_skip_packages` | `("ffmpeg",)` | apt packages added when on |
| `voxhelm_url`, `detector_url` | `""` | bare origins `http(s)://host[:port]`; empty leaves the stage unconfigured (jobs wait) |
| `voxhelm_token_path`, `detector_api_key_path` | `<config_dir>/voxhelm-token`, `<config_dir>/detector-api-key` | `DELVE_VOXHELM_TOKEN_FILE`, `DELVE_DETECTOR_API_KEY_FILE` |
| `voxhelm_timeout_seconds`, `voxhelm_upload_timeout_seconds`, `voxhelm_poll_seconds`, `detector_timeout_seconds` | `None` | positive; `None` keeps Delve's defaults (60, 1800, 30, 300) |

The role's `delve_service_enabled`/`delve_service_state` are not ported: the
service is always enabled and started.

Paths are absolute, without `..`, whitespace, quotes, backslashes, `$` or
backticks (they are rendered inside double quotes).

## Server ad analysis

`smart_skip_analysis=True` mirrors the role's `delve_smart_skip_analysis`
(podcast repo, `docs/player/specs/server-ad-analysis-design.md`): apt
`ffmpeg`; the media directory `delve:delve 0700` before the unit names it (a
directory outside `data_dir` gets its own `ReadWritePaths` line); the profile
as `root:delve 0640`; the voxhelm token and the detector API key as their own
files (`root:delve 0640`, through `secret_file`, trimmed plus one newline,
exactly what the role's `copy` writes) for each configured URL; and the env
lines `DELVE_SMART_SKIP_ANALYSIS*`, `DELVE_ANALYSIS_MEDIA_*`,
`DELVE_FF*_PATH`, `DELVE_VOXHELM_*` and `DELVE_DETECTOR_*` (only those that
are set). A new profile or secret file restarts `delve`. Off, or with a URL
unset, the matching secret file is removed (no restart of its own; the env
file changes with it). The media directory and the profile are never removed.

## What the deploy does

1. `ca-certificates`, and `curl` for the read-only checks (apt cache
   refreshed when older than an hour); with the analysis also `ffmpeg`.
2. Group and system user (`/usr/sbin/nologin`, home `data_dir`, not created
   by `useradd`); `data_dir` `delve:delve 0750`, `site_path` `root:root 0755`,
   `config_dir` `root:delve 0750`; with the analysis, the media directory
   `delve:delve 0700`.
3. The binary as `root:root 0755`. New bytes are uploaded next to it and
   renamed over the old file: writing into a running executable fails with
   `ETXTBSY`, and pyinfra's `files.put` writes in place.
4. With StoreKit, the PEM as `root:delve 0644`.
5. `delve.env` (`root:delve 0640`) through `secret_file`; with the analysis,
   the profile and the secret files (above), otherwise the secret files are
   removed.
6. `delve.service`, the collector `.service` and `.timer`; systemd is
   reloaded when a unit changed; the timer is enabled and started only when
   configured, otherwise disabled and stopped.
7. The Traefik route `/etc/traefik/dynamic/delve.yml` from the role's own
   template. Traefik is not restarted: the role's `reload traefik` handler
   fails on a unit without `ExecReload` and is ignored, and the file
   provider's watcher applies the route. The app API (`/v1/…`, `/health`) is
   public. While `traefik_admin_ip_allowlist` is non-empty, a second router
   `delve-admin` (`Path(/admin) || PathPrefix(/admin/)`, priority 200) puts an
   `ipAllowList` in front of the operator dashboard, so other sources get
   `403` before the admin login. The public router then excludes those paths,
   so a dropped admin router leaves `/admin` a `404`, never the login. A LAN client that reaches the host over its
   public IPv6 address is outside the list; use the tailnet.
8. `delve` enabled and started; restarted when the binary, the PEM, the env
   file, the analysis profile or secret files, or the unit changed (not right
   after this run started it).
9. Read-only checks: the port opens, `GET /health` answers 200 with
   `"status": "ok"`. With `public_health_check`, the same through Traefik on
   the host (`curl --resolve <traefik_host>:443:127.0.0.1`, TLS verified):
   the playbook's post-deploy smoke gate ran this from the controller.

The unit, env and route files are byte-identical to the retired role's,
including its `# Managed by Ansible (delve_deploy)` header, so hosts the role
set up were taken over without a rewrite or restart; `tests/test_delve_golden.py`
keeps them so. The deploy never touches the database.

## Tests

- `tests/test_delve_golden.py`: the units, env file and route against their
  goldens (`tests/golden/delve`) for the defaults, the ops-control
  playbook's settings and every optional branch.
- `tests/test_delve.py`: fake connector runs (first run, converged no-op,
  binary/PEM/secret/unit/collector/route changes, staged binary rename,
  secrets never recorded, the role's validations, the build command; the
  analysis: first and converged runs, profile and secret file changes,
  switching it off, secret and setting validations).
- `tests/smoke/test_delve_smoke.py`: needs the Delve backend source
  (`DELVE_SOURCE_PATH`, else `$PROJECTS_ROOT/podcast/apps/delve-backend`) and
  Go. Four runs on the smoke VM: first, converged, a rebuilt binary (no-op),
  and a changed binary over the running one (install + restart).

## Echoport restore

The archive holds the database, the images attached to feedback
(`feedback-attachments` next to the database, since 2026-12-29), the
environment file, the unit and the route. A restore replaces the present images with
those of the archive and keeps them, like the database, as
`feedback-attachments.pre-restore-<time>`; delete both when the restored state is
confirmed. An older archive without images leaves the present ones in place.

The runner downloads, extracts and verifies the archive, including a SQLite
integrity check of its database, while Delve is still available. It then stops
the discovery timer, its oneshot collector (when installed) and Delve, confirms
each stop, and only then takes the optional safety snapshot, so the snapshot
holds the last committed transaction. Allow for the SQLite copy time in the
maintenance window. If stopping or snapshotting fails, the live database stays
in place and the runner resumes the units that were active before.

After a restore or a verified rollback, the runner starts and health-checks
Delve only if it was active before maintenance, then resumes a previously
active timer. The runner itself starts no unit that was failed or inactive
before and never starts the oneshot collector; a resumed timer with
`Persistent=true` may still start the collector on its schedule, including a
collection it missed during the window, as after any timer restart. A timer that does not resume after a
successful restore fails the run (`Data restored; resuming ... failed`)
without rolling the data back.

## Recovering an interrupted Echoport restore

Before replacing an existing database, the runner publishes its completed
safety snapshot in a private `delve-recovery-*` directory under the configured
work root on the encrypted disk. The safety snapshot step records the exact
path. Stale-run cleanup leaves these directories in place.

The snapshot records previously absent environment, systemd unit and Traefik files
in `absent-config.json` using archive-relative paths. Automatic rollback restores
the saved originals and removes files this restore created at those paths before
reloading systemd. If removal fails or another file occupies the path, the runner
still puts the other files back, reports a failed rollback naming each failed
path and retains the snapshot. For older snapshots without
the list, check the prior configuration independently before removing a file.

After a failed or interrupted replacement, check the restore result (a run
ended by a signal may leave none) and runner stderr. Confirm that Delve is stopped before copying any files. Use the retained
database and configuration, or a verified backup if the run had no snapshot.
`absent-config.json` names files that did not exist before the restore
(`config/<name>` is the environment file, `system/<name>` the unit or the route).
Remove one that exists now only if its timestamps and the deploy history show
that the failed restore wrote it; a later deploy can have written the same
content, so keep the file when its origin is unclear.
The previous images are not in the snapshot but in `feedback-attachments.pre-restore-<time>` next to the
database, if the restore had already replaced them.
Check SQLite integrity and ownership. Always run `systemctl daemon-reload`, also
when the unit file already looks right (a failed rollback skips the reload),
then start Delve and verify its HTTP health endpoint and the recovered data.
Only then remove that run's retained directory manually. A successful restore
or verified automatic rollback cleans up its own copy.

SIGTERM or Ctrl-C ends a running restore through the same failure path. Once
the runner's final cleanup has begun, it ignores both signals, also for the
`systemctl stop` it starts, so they cannot skip the stop of a Delve that may run
on unconfirmed data; if that stop fails, stderr names the unit to stop by hand.
