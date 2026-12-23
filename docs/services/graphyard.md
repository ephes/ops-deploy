# graphyard

Ports of the `graphyard_deploy`, `graphyard_vector_deploy`,
`graphyard_ingress_deploy` and `graphyard_auth_bootstrap_deploy` Ansible roles
together with the steps from ops-control's former playbooks. Graphyard is a
Django app (granian web unit and an agent unit) with InfluxDB 2 and Grafana in
Docker Compose under one systemd unit, a Traefik route for the app and
Grafana, a Vector host-metrics producer per host, and a reconcile of the login
credentials.

```python
from ops_deploy.services.graphyard import (
    GraphyardAuthConfig,
    GraphyardConfig,
    GraphyardIngressConfig,
    GraphyardStackConfig,
    GraphyardVectorConfig,
    deploy_graphyard,
)

cfg = GraphyardStackConfig(
    core=GraphyardConfig(
        source_path=tree.path, source_commit=tree.commit, secrets=SecretRef("secrets/prod/graphyard.yml")
    ),
    vector=GraphyardVectorConfig(host_id="macmini", ingest_url="http://127.0.0.1:8051/v1/metrics"),
    ingress=GraphyardIngressConfig(graphyard_host="graphyard.example.com", grafana_host="grafana.example.com"),
    auth=GraphyardAuthConfig(grafana_shared_network_name="graphyard-monitoring"),
)
deploy_graphyard(cfg, secrets)  # core, Vector, ingress, auth: deploy-graphyard.yml's order
```

Six entry points, corresponding to the six former playbooks: `deploy_graphyard` (stack),
`deploy_graphyard_core(cfg, secrets)`, `deploy_graphyard_vector(cfg, secrets)`,
`deploy_graphyard_ingress(cfg, secrets)`, `deploy_graphyard_auth(cfg, secrets)`
and `deploy_graphyard_conditions(cfg)` (separate from the stack).
The roles' dependencies are the ported [`docker_install`, `vector_apt_install`](../infra.md)
and, on request, [`uv_install`](../base.md).

The files are byte-identical to what the retired roles wrote
(`tests/test_graphyard_golden.py` keeps them so, against goldens in
`tests/golden/graphyard`), with three exceptions: the compose file, whose Grafana
service also reads the optional Flux token env file (2026-11-24), with basic
auth the ingress route, which adds `graphyard-ingest-ext` and its
connection-closing middleware (2026-12-12), and the Vector fragment's
`max_events` (2026-12-23). Unlike the roles, steps
that would change nothing are skipped. The core, Vector, ingress and auth
configuration paths retain their existing no-file-write/no-restart repeat proof.
The separate conditions deployment below distinguishes zero managed changes
from SQLite reader bookkeeping.

## Secrets

| Key | Part | |
|---|---|---|
| `django_secret_key`, `influx_token` | core | the env file; the Influx token is also the InfluxDB init password and admin token (the role's defaults) |
| `grafana_admin_password`, `grafana_influx_password` | core (with a runtime), auth | compose file; Grafana's InfluxDB v1 login |
| `inventory_monitor_token` | core | must be present; empty disables machine access, else 32-128 URL-safe characters |
| `health_export_token` | core | optional, 32-128 URL-safe characters when set |
| `homeassistant_api_token`, `nyxmon_storage_metrics_password`, `homeassistant_unifi_password` | core | only when a metric collection spec refers to them |
| `vector_ingest_token` | Vector | |
| `basic_auth_password`, `basic_auth_user` (optional) | ingress | Traefik basic auth |
| `django_bootstrap_username`, `django_bootstrap_password` | auth | |

The env file, the compose file, the metric spec file and the Vector fragment
hold secrets and are written with `secret_file` (stdin, never a command line
or an upload). Commands that need a credential read it from stdin: the
InfluxDB v1 login check and creation, the Django user reconcile, the Grafana
password reset and the datasource health check. `django_secret_key` and
`influx_token` are written unquoted into the env file, which systemd reads and
bash sources (the role's `manage.py` commands), so values with whitespace,
quotes, backslashes or `` $ ` ; & | < > ( ) ~ `` are refused before any
connection.

The core deploy also removes `src/django/.env` from the site when it exists:
a Django `.env` from before the managed env file (macmini, 2026-03: `0644`,
with the secret key, the Influx token and unused `HOME_ASSISTANT_*` values).
The settings still `read_env()` that path, but it never overrides a variable
that is already set, and every key the code reads comes from the env file
(systemd and the `manage.py` commands); the Home Assistant collectors take
their URL and token from the metric collection specs. Nothing restarts. The
source sync still excludes `src/django/.env`, so a local one is never shipped.

## Health Auto Export

Deploy ingress with `health_export_ip_ranges` set to the HTTPS receiver's
trusted client networks before adding the `health_export_token` SOPS secret.
The exact-path Traefik router forwards the Bearer token and checks the
connection's source IP. Its access log is disabled. Graphyard's backend
binds to loopback in the standard deployment.

The core deploy supplies the secret in the protected Graphyard environment
file. With the managed InfluxDB runtime, it creates the `graphyard_health`
bucket when missing. The bucket has no expiry and is independent of the
monitoring bucket and Grafana's existing permissions. For an external
InfluxDB runtime, provision that bucket and give the configured Influx token
permission to write it before enabling exports. To disable the receiver,
remove the secret and deploy core. The bucket retains its stored records.

## Core (`GraphyardConfig`)

| Field | Default | |
|---|---|---|
| `source_path` | required | a Graphyard tree with `src/django`, `src/graphyard`, `pyproject.toml`, `uv.lock` (the role's checks): a checkout or a [git source](../concepts/git-source.md) |
| `source_commit` | `None` | the git source's commit, recorded in `<site>/.ops-deploy-source` |
| `user`, `group`, `home`, `site_path`, `env_dir` | `graphyard`, `/opt/apps/graphyard`, `<home>/site`, `/etc/graphyard` | |
| `source_excludes` | the role's | plus `.inventory-releases.lock`, as the role adds; `agent-rs/target/` (the Rust agent's Cargo output) is one of the role's |
| `python_version`, `uv_sync_args`, `uv` | `3.15.3`, `--no-default-groups --no-dev`, `None` | `uv=UvInstallConfig()` runs `uv_install` as the former role did; by default uv must be at `/usr/local/bin/uv` |
| `django` | `Django()` | settings module, allowed hosts, CSRF origins, admin/login URLs, cookie age |
| `influx` | `Influx()` | image `influxdb:2.7`, container, ports, data and config dirs with their numeric owners, org, bucket, measurement, `retention_apply`/`bucket_retention` |
| `grafana` | `Grafana()` | image `grafana/grafana-oss:12.4.0@sha256:b0ae311af06228bcfd4a620504b653db80f5b91e94dc3dc2a5b7dab202bcde20`, container, ports, data dir (`472:472`), provisioning and dashboards paths, admin user, InfluxDB login name, `base_url` |
| `runtime` | `Runtime()` | unit `graphyard-runtime`, Compose project, compose path, Docker network, `migrate_unmanaged_containers`, `docker`; `None` = no runtime |
| interval, heartbeat and SQLite fields | the role's | the env file's `GRAPHYARD_*` values |
| `require_bound_ingest_tokens` | `False` | the role's `graphyard_require_bound_ingest_tokens`: `True` appends `GRAPHYARD_REQUIRE_BOUND_INGEST_TOKENS=true` to the env file, and Graphyard answers every ingest token without a subject binding with `403`; `False` writes no line, so the env file stays byte-identical and nothing restarts. Switching restarts `graphyard-web` and `graphyard-agent` once |
| `web_*`, `agent_*` | the role's | unit names, bind address, workers, restart delays |
| `agent_impl` | `python` | the role's `graphyard_agent_impl`: `python` (the venv's `manage.py start_agent`) or `rust`; see [Agent](#agent-python-or-rust) |
| `agent_rust_version` | `""` | Rust release to install, e.g. `0.1.0`; empty installs, validates and prunes nothing. Required for `rust` |
| `agent_rust_sha256` | `""` | sha256 of the release archive (64 lowercase hex digits); required with a version unless `agent_rust_local_archive` is set |
| `agent_rust_release_url` | the GitHub release asset | download URL; `{version}` stands for the version |
| `agent_rust_local_archive` | none | controller path of an archive with the release layout, uploaded instead of the download; checked against `agent_rust_sha256` when both are set |
| `agent_rust_install_root` | `/opt/graphyard-agent` | versions go to `<root>/<version>/graphyard-agent`; absolute, not `/`, no trailing slash |
| `agent_rust_keep_versions` | `3` | newest installed versions the pruning keeps |
| `healthcheck` | `HealthCheck()` | `None` skips the health checks |
| `metric_specs` | `None` | `MetricSpecs(specs, prune)`: write and apply the declarative specs |
| `inventory_release_sources` | `None` | the weekly public release refresh; `None` stops an installed timer |
| `skip_django_manage` | `False` | no `manage.py` command (the role's emergency switch) |

`Influx.data_dir_mode` defaults to `"0755"` (the role's mode). Set `"0700"`
for an existing installation whose InfluxDB process keeps its data directory
private; convergence then preserves that mode instead of loosening it on
each deploy.

### What the core deploy does

1. Group and user `graphyard` (shell bash), home and site, `/etc/graphyard`
   (`root:graphyard 0750`).
2. The source sync (`--checksum`, `--delete`, owned by `graphyard`), then the
   role's recursive owner fix of the site, only when a file has another owner
   or group.
3. Docker Engine and Compose (Compose 2.24.0 or later, a plain release
   version, checked read-only before the container takeover: the compose
   file's optional `env_file` needs it); `/var/lib/graphyard` and the InfluxDB and
   Grafana data directories with their numeric owners (compared by id); the
   Grafana provisioning assets must exist; the Docker network; containers with
   the runtime's names that Compose does not own are removed (the role's
   takeover); compose file (`root:root 0640`) and runtime unit; the unit is
   enabled and started and restarted only when one of them changed or a
   container was removed. InfluxDB must answer `influx ping`. Both
   containers log to the host journal (Docker's `journald` driver, tagged
   with the container name), which Logyard ships as `service=<container name>`.
4. Grafana's InfluxDB v1 login: probed by name (`influx v1 auth list`),
   created only when missing, then checked with its password on every run
   (read-only). Creation and check go through InfluxDB's HTTP API on the
   published port (the endpoints `influx v1 auth create` calls) from a small
   Python script on the host, with the admin token and the password on stdin;
   the former role passed the password on the `influx` command line.
   Grafana's Flux read token: a host-side script checks the token in
   `<env_dir>/grafana-flux.env` (`0600 root`; not configurable, so it can
   never be another Graphyard file)
   against the bucket and against the running Grafana container's
   environment on every run (read-only). No working token: it reuses or
   creates the read-only InfluxDB authorization
   `grafana.flux_token_description` (default `graphyard-grafana-flux-read`,
   `read` on the bucket only, admin token on stdin), deletes its own other
   authorizations (active, that description, exactly `read` on the bucket)
   and writes the file atomically.
   Then, or when the Grafana container is not running with the recorded
   token (an earlier run stopped before the restart), the runtime unit
   restarts and `influx ping` is awaited again; the restart checks once more
   first and is skipped when a compose change in the same run already
   started Grafana with the token, and afterwards fails unless Grafana runs
   with a working token. Only an authorization with that description and
   exactly `read` on the bucket counts as Graphyard's: a recorded token must
   be one of those (checked with the admin token on stdin), and no other
   credential is ever reused or deleted. This needs InfluxDB to list token
   values (2.7); with hashed tokens the deploy stops with a message. The requests go straight to the local
   API (no proxy, no redirects). Compose hands the file to Grafana as an
   optional `env_file` (`GRAPHYARD_INFLUX_FLUX_TOKEN` for the Flux
   datasource); the token never leaves the host.
5. `uv_install` when configured; the release `python_version` names is installed first for the service user when uv does not find it (`ensure_python`, from the pinned uv catalog; a failed download leaves the running venv in place; the sync is then due, and its dry
   run while planning is skipped, as it is when the source sync is planned); the venv (created once with `uv venv --python <python_version>`),
   `uv sync --python <python_version>` (so the source's `.python-version`
   cannot pick another interpreter; it replaces a venv of another Python
   itself) when its dry run finds work (a planned environment replacement
   counts, even with an empty package plan) or the source sync or owner fix
   touched the site (uv decides whether
   to reinstall the project from file metadata both change). The sync step
   runs the same dry run first against the newly synced source: `uv sync
   --python` replaces the venv before it resolves the lock, so a lock that
   does not resolve fails the step with the old venv in place.
6. The env file (`root:graphyard 0640`); migrate when one is pending or code,
   dependencies or the env file changed; collectstatic when its dry run
   (`--dry-run`, read-only) would copy something or code, dependencies or the
   env file changed; the database's owner and mode; the metric specs file
   and `apply_metric_collection_specs` when the file changed, a migration ran
   or Graphyard holds other specs (a read-only probe compares digests of the
   rows with the file's specs as the command normalises them).
7. With `agent_rust_version` set: the pinned Rust agent release is installed
   (once) and validated against the migrated database (see
   [Agent](#agent-python-or-rust)).
8. Bucket retention: read with `influx bucket list`, updated only when it
   differs.
9. The web and agent unit files and the agent drop-in `agent-impl.conf`
   (written for `rust`, removed for `python`). With a runtime, both units
   have `Wants=` and `After=` on it, not `Requires=`. A restart, a stop and
   start, or a failed start of `graphyard-runtime` leaves web and agent
   running. The container CA activation stops and starts that unit, and with
   `Requires=` web and agent stayed down afterwards. The role README's
   "Unit dependencies" section has the comparison and its systemd test. Release refresh: registry file,
   `--check` validation (read-only), units and timer.
10. Web and agent units started, restarted when code, venv, dependencies, the
    env file or their unit changed (the agent also when its drop-in changed). Then the
    check that the agent unit runs the selected agent, the pruning of old Rust
    agent versions (with a version set), the health checks (port,
    `/v1/health` with `X-Forwarded-Proto: https`, both units active) and the
    source record.

### Agent (Python or Rust)

The port of the role's `agent_rust.yml` and `agent_verify.yml` (ops-library
`08faab6a`; the contract is section 8.3 of graphyard's `agent-rs/PLAN.md`).
`graphyard-agent.service` runs the Python agent from the venv (`manage.py
start_agent`) or its Rust port `graphyard-agent`, a single binary published as
a graphyard GitHub release (`agent-rs-v<version>`). Both use the same
database, env file, user and working directory, so only one runs at a time.
The host-side steps are one script, `services/graphyard/files/agent.sh`
(`install`, `validate`, `prune`), ported from nyxmon's; nyxmon's module is
left as it is (a shared helper is a later decision).

1. **Install.** With `agent_rust_version` set and `<root>/<version>/` missing,
   after the migrations: the archive is downloaded on the host with `curl`
   (or `agent_rust_local_archive` is uploaded), its sha256 must be the pinned
   one, and `tar --list` must show exactly the regular files `graphyard-agent`
   and `LICENSE`, once each (links, devices, directories and other members are
   refused before anything is extracted). It is unpacked into
   `<root>/.staging/`, made root-owned (`graphyard-agent` `0755`), the
   checksum is recorded in `<root>/<version>/.archive-sha256`, and the
   directory is moved into place. A pinned version is installed with either
   implementation, so the binary can be in place before the switch.
2. **Validate.** As the service user, by the versioned path and without the
   env file: `graphyard-agent --version` must print `graphyard-agent <version>
   (<commit>)` and `graphyard-agent --check-schema --db <django>/db.sqlite3`
   must pass. A fresh install that fails is removed again and nothing is
   switched. An installed version is validated read-only on every deploy.
3. **Never in place.** An installed version whose `.archive-sha256` is not
   the pinned checksum (or is missing) stops the deploy before any change.
4. **Select.** `rust` writes
   `/etc/systemd/system/graphyard-agent.service.d/agent-impl.conf` (an
   `ExecStart=` override naming the versioned binary with `--db`; the role's
   template shipped unchanged, see `tests/test_graphyard_golden.py`); `python`
   removes it. The base unit (`User`, `EnvironmentFile`, `WorkingDirectory`,
   `Wants=`/`After=graphyard-runtime.service`) applies to both. The version is part
   of the file, so a switch or a version change reloads systemd and restarts
   the agent (not the web unit), and a deploy that changes neither restarts
   nothing for it. When the selection moves away from a Rust version whose
   directory still exists, that version is written to
   `<root>/.previous-version` (the rollback target).
5. **Check.** After the restarts, every run (read-only, 10 tries 3 s apart):
   for `rust`, `readlink /proc/<pid>/exe` is the versioned binary; for
   `python`, the argv holds `<venv>/bin/python`, `manage.py` and
   `start_agent` and the executable is not below the install root.
6. **Prune.** With a version set, after the check: version-shaped
   directories beyond the `agent_rust_keep_versions` newest (by mtime) are
   removed, except the pinned version, the one in `.previous-version` and the
   one the live process runs. Other entries are never touched. A dry run
   plans the pruning; it runs when that finds something, or when this deploy
   installed a version or changed the drop-in.

Rollback is a switch: `agent_impl="python"` removes the drop-in and restarts
the agent on the venv's `manage.py start_agent`. The binary stays installed,
so switching forward again downloads nothing. For a bad release, pin the
previous version and its checksum again; it is still installed. Emergency on
the host: remove the drop-in, `systemctl daemon-reload`, restart
`graphyard-agent`, then set `agent_impl` to `python` before the next deploy.

## Ingress (`GraphyardIngressConfig`)

`graphyard_host`, `grafana_host` (required, not the examples), backend URLs,
`traefik_cert_resolver`, middlewares, `basic_auth_enabled`/`basic_auth_user`,
`internal_ip_ranges`, `inventory_enabled` (the private inventory router).
With basic auth, `/v1/metrics` from other sources goes through
`graphyard-ingest-ext`: the same 401 without credentials, but with
`Connection: close`. Vector drops a batch on 401 and keeps its connection, so a
roaming producer that connected before its tailnet was up would otherwise stay
on the public address until the network changes.
Writes `/etc/traefik/dynamic/graphyard.yml`; the bcrypt hash already in the
file is reused while it matches, and Traefik is not restarted (file
provider). With `manage_graphyard_env` it sets `DJANGO_ALLOWED_HOSTS`,
`DJANGO_CSRF_TRUSTED_ORIGINS`, `GRAFANA_BASE_URL` and (when set)
`DJANGO_ADMIN_URL` in the env file like `lineinfile` does (the last matching
line replaced, else appended, owner and mode kept, a
`<file>.<pid>.<time>~` backup before a change) and restarts web and agent when
a line changed. Only those lines are read while planning; the file holds
secrets.

The core deploy renders the same keys from its own config, so the two must
agree (ops-control builds both from the same inventory values); otherwise
each run of one rewrites what the other wrote, as with the roles.

## Vector (`GraphyardVectorConfig`)

When the global and producer fragments already match the rendered content,
`root:vector` ownership and `0640` mode, validate the existing live directory
without staging files. This observational check preserves the existing
health-check policy. Any content or metadata drift uses staged validation
before replacing either live fragment. Staging creates and removes temporary
files and is counted as a mutating operation; a fully converged repeat uses
only the live-directory check.

`host_id` and `ingest_url` (required), `service_id`, `source_tag`,
collectors, metric prefixes, filesystem mountpoint excludes, sink tuning.
`batch_max_events` (default 500) is the most metrics one request carries: a
scrape goes out in one or two requests instead of one per 50 metrics. Graphyard
answers for the whole request, so a refused one loses up to that many metrics.
500 metrics are about 150 KB, far below Django's 2.5 MB request limit.
The default branch uses Linux apt and systemd. It installs Vector from apt,
creates the data and config
directories, validates the config directory with this fragment and the global
fragment swapped in (`vector validate --config-dir`, like the role without
`--skip-healthchecks`) before anything live changes, points
`/etc/default/vector` at `config.d`, removes the legacy `vector.yaml`, writes
the shared `00-global.yaml` (a different `data_dir` already there stops the
deploy) and the Graphyard fragment, and restarts Vector when one of them
changed. The Logyard producer shares the directory, the global fragment and
the service.


### Native macOS producer

Select the role's existing Homebrew/launchd branch with the nested typed
`darwin` configuration. No Linux logging or shell feature is invented for
macOS. The Graphyard fragment and global config use the same role templates.

Homebrew 6 requires its owner to trust third-party formulae before loading
them. For a fresh owner the role's declared formula can be selected with
`brew trust --formula vectordotdev/brew/vector`. That existing Homebrew trust
prerequisite is separate from deployment: this API does not manage the owner's
trust store. `brew_update` remains false by default; an explicit request uses
standard `brew update` without upgrading the Vector formula. An already-installed
producer keeps its existing package, tap and trust selection.

```python
from ops_deploy.services.graphyard import (
    GraphyardVectorConfig,
    GraphyardVectorDarwinConfig,
    deploy_graphyard_vector,
)

cfg = GraphyardVectorConfig(
    host_id="workstation",
    service_id="workstation_host_metrics",
    ingest_url="https://graphyard.example.com/v1/metrics",
    filesystem_mountpoint_excludes=("/Volumes/Backups of workstation",),
    darwin=GraphyardVectorDarwinConfig(brew_user="operator"),
)
deploy_graphyard_vector(cfg, secrets)  # vector_ingest_token, as above
```

| Native field | Default/behavior |
|---|---|
| `brew_user` | Required existing Homebrew owner; commands use that owner's home and sudo context. |
| `brew_bin`, `binary_path` | Resolve `/opt/homebrew/bin/brew` then `/usr/local/bin/brew`; Vector defaults to `<brew prefix>/bin/vector`. |
| `brew_package`, `brew_service_name` | `vector`; ensures the `vectordotdev/brew` tap and installs an absent formula. Installed formulas are not upgraded. |
| `brew_update` | `false`; explicit `true` requests Homebrew metadata update, not formula upgrade. That requested update is a mutation. |
| `disable_brew_service` | `true`; stop a registered/running Homebrew Vector service to avoid duplicate producers. |
| `runtime_user`, `runtime_group`, `validation_group` | Existing `root`, `wheel`, `wheel`; the former role did not create runtime accounts. |
| `launchd_label`, `launchd_plist_path` | `de.wersdoerfer.graphyard.vector`, `/Library/LaunchDaemons/<label>.plist`. |
| `launchd_keepalive`, `launchd_path` | `true`; `/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin`. Working directory is the main config's `data_dir`. |
| `log_dir`, `stdout_log_path`, `stderr_log_path` | `/var/log/vector`; derived `graphyard-vector.log` and `graphyard-vector.err.log` within it. |
| `newsyslog_conf_path`, `log_rotation_enabled` | `/etc/newsyslog.d/graphyard-vector.conf`, `true`. |
| `log_rotation_owner_group`, `log_rotation_mode` | `root:wheel`, `640`. |
| `log_rotation_count`, `log_rotation_size_kb` | `7`, `10240`. |
| `log_rotation_when`, `log_rotation_flags` | `*`, `ZN`. |

Darwin's default filesystem excludes are empty; Linux retains its Docker
excludes. Literal spaces in exclude paths are JSON-quoted; control characters
are rejected. The native branch retains shared fragments and buffer contents,
uses nonrecursive directory ownership/mode convergence and asserts the same
shared global `data_dir`. It validates a complete private candidate directory
before publishing configuration. The ingest token reaches apply only on
masked stdin, never argv, environment or debug host data; validation errors
never forward output that could quote credentials.

Intentional plist or pipeline changes restart the selected launchd job.
Missing/stopped jobs are recovered. Matching live configuration and a running
job retain their PID, even if a formula's installed binary changed separately.
A no-op creates no uploaded helper, staging directory or marker; its explicit
read-only verification validates the live directory. An active Vector process
may naturally append/rotate buffers or write logs: that daemon activity is
separate from deployment mutations. Do not freeze or hash large live buffers
to establish idempotence; compare config metadata, job identity and buffer
ownership/path/inode continuity.

The owned workflow `host-exceptions-native.yml` exercises both native hostname
and Vector branches on a disposable hosted macOS runner, with unique label,
paths and local ingest endpoint. It installs an absent real formula, exercises
present/update/config/fault/recovery/duplicate-service paths, and records actual
version/hash, source/installed resource parity and zero-repeat results. It
never uses an inventory machine as a fixture or reads private logs/buffers.
On the Homebrew 6 runner, setup trusts only the exact role formula using the
standard command above. The tap and formula remain absent until the API adds
and installs them. Evidence classifies this owned trust setup separately from
installer/configuration operations; it is not a production trust-policy change.

## Auth bootstrap (`GraphyardAuthConfig`)

A deploy-time reconcile, not a one-time bootstrap: `deploy-graphyard.yml`
runs the role after every stack deploy and each of its steps compares before
it writes. Here the comparisons happen while planning:

- the Django user (active, staff, superuser, the secret's password) through
  `manage.py shell` as the role reads it; the probe prints digests and the
  hash parameters, the password is checked on the controller (PBKDF2-SHA256);
  on a difference the role's own script runs with the credentials on stdin;
- Grafana's admin password (the role's PBKDF2 check, on the controller),
  datasource URL and lockout rows from Grafana's database (read-only); the
  datasource provisioning file with the role's rewrite logic in a dry mode.

Writes happen only on a difference: InfluxDB attached to the shared network,
the datasource URL in the database and the provisioning file (Grafana
restarts then), the admin password reset (`grafana cli ...
--password-from-stdin` instead of the role's argument; verified afterwards),
the lockout rows deleted. The InfluxDB ping from Grafana and the datasource
health through the API are checked on every run (read-only). Only the shared
network mode is ported (`grafana_shared_network_name` is required).

## Living with Logyard

Logyard's Grafana files live in Graphyard's site. One rule, implemented in
both ports, decides who owns what below `/opt/apps/graphyard/site/deploy/grafana`:

| Path | Written by | Owner, mode |
|---|---|---|
| `provisioning/datasources/logyard.yaml` | Logyard | `root:root 0644` |
| `dashboards/logyard/` and everything in it | Logyard | `root:root 0755` / `0644` |
| everything else, the directories `provisioning/datasources/` and `dashboards/` included | Graphyard | `graphyard:graphyard` |

Graphyard's sync excludes Logyard's two paths (the role did too), and its
ownership step skips them (`foreign_paths`, default the two Logyard paths);
Logyard's deploy creates the two shared directories only when they are
missing and never changes their owner or mode. The former Graphyard role
changed ownership of the whole site, and the former Logyard role set the
shared directories to root. The current ownership rules keep the two deploys
from changing each other's files.

Docker creates `deploy/grafana/provisioning/dashboards-json/` in the site as
the mount point of the dashboards bind mount whenever Grafana starts. The
former role's sync (`--delete`) removed it, detaching the dashboards mount in
the running Grafana container (loaded dashboards stayed, but file changes
were not provisioned until Grafana restarted). The port excludes it from the sync, so
it survives; its owner becomes `graphyard` like the rest of the site.

## Differences from the roles

- The `graphyard` user is a system user created without a skeleton home
  (`system_user`); an existing user is left as it is.
- `rsync` is installed with apt when missing (the role assumes it).
- The sync excludes `deploy/grafana/provisioning/dashboards-json/`, and the
  ownership step skips Logyard's files (see above).
- `uv_install` does not run unless `uv` is set: the former role installed its pinned
  uv on every deploy and so replaced a newer uv on the host.
- In the stack, the auth step also plans the provisioning file rewrite when
  the file the source sync installs needs one (the former role also synced and then rewrote the file on each run).
- On a fresh stack the auth steps cannot read Grafana while planning; they
  check on the host instead, and the datasource URL step restarts Grafana once.
- Services restart in the order of their steps, not all at the end.
- The Rust agent archive is downloaded on the host with `curl` (the former role used
  `get_url`), and the archive checks, staging and validation run as one host
  script.

## Tests

`tests/test_graphyard_golden.py`, `tests/test_graphyard.py`,
`tests/test_graphyard_parts.py` (fake connector: first runs, converged
no-ops, each kind of change and what it restarts, secrets never on a command
line) and `tests/test_graphyard_scripts.py` (the probes and host scripts run
through bash and fish). `tests/test_graphyard_agent.py` covers the agent
settings and every agent transition on the fake connector (pin without
switch, first Rust deploy, switch both ways, version change, refused
reinstall, local archive, pruning) and the `validate` step of
`files/agent.sh` through bash and fish with a fake binary;
`tests/smoke/test_graphyard_agent_smoke.py` runs `files/agent.sh` as root on
the smoke VM (install, refused archives and checksums, rejected candidates,
pruning against a live process).

## Per-container replacement CA store

`runtime.ca_store_root` optionally names an absolute host directory containing prepared
`<container-name>/bundle.pem` and `<container-name>/empty` stores. The
container retains its pinned application image and receives a read-only mount
at `/run/managed-ca`, with `SSL_CERT_FILE` and `SSL_CERT_DIR` pointing there.
Prepare from each image’s own trust material before deployment, verify the
specific runtime honors the overrides, and refresh preparation after image or
custom CA changes. The default is unset and preserves existing image behavior.
This option replaces default native trust paths; explicit application CA
overrides still require a separate audit.

Refreshing store files alone does not trigger compose change detection. Explicitly
restart/recreate affected containers to discard loaded trust contexts, then repeat
negative and positive TLS probes. The preparation role owns root:root 0755 for
the managed store root; LiveKit declares the same metadata for bind validation.

When replacement trust is enabled, preconditions require the prepared bundle, empty directory and manifest before any service changes. A missing store fails deployment; prepare the target image first rather than allowing Compose to create a missing source.


## Disk-usage conditions (`GraphyardConditionsConfig`)

`deploy_graphyard_conditions(cfg)` ports `seed-graphyard-conditions.yml` and
requires an existing Graphyard installation. It is independent of the stack:
calling `deploy_graphyard` does not seed conditions.

```python
from ops_deploy.services.graphyard import GraphyardConditionsConfig, deploy_graphyard_conditions

cfg = GraphyardConditionsConfig.model_validate(
    {
        "conditions": [{"host": "storage", "mountpoint": "/", "warning_threshold": 0.8, "critical_threshold": 0.9}],
    }
)
deploy_graphyard_conditions(cfg)
```

The non-empty conditions list accepts `host`, absolute `mountpoint`, ordered
numeric thresholds in `(0, 1]`, optional `name`, `operator` (default `gte`),
`window_minutes` (30), `breach_minutes` (5), and `enabled` (true). Disabled
entries are skipped; no row is removed. The application command remains the
authority for operator/window validation.

Defaults: `python=/opt/apps/graphyard/site/.venv/bin/python`,
`manage_py=/opt/apps/graphyard/site/src/django/manage.py`, `workdir` its directory,
`system_user=graphyard`, `home=/opt/apps/graphyard`,
`env_file=/etc/graphyard/graphyard.env`, and
`conditions_url=http://127.0.0.1:8051/v1/conditions`. These are independently
configurable absolute paths/user/URL. The SQLite database is `db.sqlite3` beside
`manage_py`, as in Graphyard's settings.

The service environment is sourced as the service user and must set
`DJANGO_SETTINGS_MODULE`. Comparison uses standard-library SQLite `mode=ro`
with query-only enabled, querying only the declared names and managed columns.
A current row causes no Django startup or seed command. Missing or changed rows
are seeded through Graphyard's `seed_disk_usage_condition`, with specs on masked
stdin and bytecode writes disabled. A post-write probe verifies the managed
fields; the API must return 200 and list every enabled name.

Owned fields are enabled, metric, host/subject/service/tag filters, operator,
thresholds and window/breach minutes. Existing evaluation fields and staleness
settings are preserved. Unlike the original playbook seed, the public seed
passes an existing `stale_after_seconds` through `--stale-after-seconds` and
passes `--intermittent` when `alert_when_stale` is false. True omits that flag;
null omits the allowance flag. New rows keep the upstream defaults. This is a
deliberate preservation refinement: the upstream command does reset staleness
on updates when no flags are given, contrary to the initial migration survey.
The seed script is therefore derived from, rather than byte-identical to, the
playbook script. The former Ansible seed also left an already-converged row unchanged.

The owned native fixture in `tests/integration/graphyard_conditions` uses pinned
real Graphyard, Django, SQLite and its HTTP API with synthetic operational rows.
It covers first/repeat/update, nondefault staleness with both flag states,
disabled/unrelated rows, missing settings and API omissions. Its Ansible
coexistence phase (the original seed run by the playbook, then a pyinfra repeat) was dropped on 2026-11-16 together with the harness's Ansible install;
no host runs the playbook any more. Inventory rollout is a separate
qualification step.

Native run `40590096323` qualified implementation `82b2cd3` in 20 phases against
Graphyard `1918198`. The ten successful pyinfra repeats/recoveries made no
managed changes or uploads; the Ansible seed repeat (since removed) reported
`changed=0`.
The original failed run `40589106951` remains retained: its repeat had unchanged
rows, main database, environment and PID, but WAL/SHM bookkeeping changed.
The observer then explicitly closed its own SQLite connections and added
isolated observations before stabilizing the fixture. A direct read-only probe
changed SHM bookkeeping; the real HTTP request changed WAL and SHM bookkeeping.
Neither changed rows, the main database, environment or PID.

The successful fixture holds one idle service-user Django connection, checks
that it remains alive, and compares all database sidecars without exclusions.
This qualifies zero managed changes with stable connection lifetime, not global
zero I/O on an idle database. No connection keeper is installed by the deploy.
The native proof uses a local pyinfra connector and fish command transport;
actual inventory SSH and live service behavior remain a separate rollout gate.

### Grafana image pin

The default preserves the repository-recorded Grafana OSS 12.4.0 image. On
2026-11-08, Docker Hub's registry manifest for `grafana/grafana-oss:12.4.0`
returned `sha256:b0ae311af06228bcfd4a620504b653db80f5b91e94dc3dc2a5b7dab202bcde20`;
the manifest body's SHA-256 matched. No host inspection was performed.
Keep a stable release tag plus the verified registry digest when updating this
default, and update the ops-control inventory and rollback fallbacks together.

## Echoport restore recovery

The `graphyard-backup` runner stops active agent and web units before taking
its safety snapshot (in a private `graphyard-recovery-*` directory created
with the work directory's mount and owner checks) and checks afterwards that
neither unit changed state meanwhile. A failure before the first data write
restores the units that were running. A successful restore starts and validates both services.

After a data write starts, rollback stops the writers and restores each
attempted component (InfluxDB, SQLite, configuration) from the snapshot.
Even a failed full InfluxDB restore may have changed data. If rollback or
service recovery fails, the Echoport failure result lists the unresolved
components and the private `graphyard-recovery-*` directory on the work
mount, or reports that no snapshot was available. As root, keep the writers
stopped while recovering the listed data from that directory. Check service
state and health before removing the snapshot. Stale-run pruning leaves
these directories alone. Disabling safety-snapshot cleanup also retains
snapshots after a successful restore.

An interrupted run (Ctrl-C, SIGINT) usually emits no failure result. Before the
first data write it starts the units that were running again; after it, it
stops both units and keeps the snapshot. The same applies to an interrupt
during failure handling and rollback: once every attempted component is back
from the snapshot it starts the units that were running, otherwise it stops
both; after any write the snapshot stays. Take the directory from the
earlier `safety_snapshot` step and recover as above.

## Private dashboard

The optional deploys are independent of the stack. They assume the default
local runtime (Grafana on 3300 with SQLite, InfluxDB 2.7 on 8086 with
readable authorization metadata, org `graphyard` and the export bucket).

1. `deploy_graphyard_access` takes `GraphyardAccessConfig(login=...)`,
   `grafana_admin_password`, `grafana_viewer_password` and `influx_token`.
   It reconciles a local Viewer in org 1 through the admin API and stages
   the read-only token at `/etc/graphyard/health-read.env` (root, 0600)
   for secure import into the controller's secret store. It never signs
   in as the Viewer. Disabled, server admin and multi-org accounts fail.
2. `deploy_graphyard_health` takes `GraphyardHealthConfig` with `login`,
   `source_path`, optional git `source_commit`, the HTTPS `host`, a
   `cert_resolver` and nonempty `internal_ip_ranges`. Supply
   `health_login_password`, `health_secret_key`, `health_read_token` and
   `influx_token` (only for the root scope check). Generate long URL-safe
   credentials. The app receives only its own secret key and reader.
   Requires uv and rsync as on the core host. A dedicated user, venv,
   systemd unit and loopback port 8064 serve the site. Its only router
   applies ipAllowList to every path, with no external or Basic Auth route.
3. For the Graphyard Echoport runner set
   `graphyard_echoport_backup_health_db_path` to
   `/var/lib/graphyard-health/db.sqlite3` and allow that directory in
   `graphyard_echoport_backup_allowed_roots`. When set the online copy
   `sqlite/health.sqlite3` is required. Restore this file separately, with
   the dashboard stopped. The stack restore leaves this independent DB alone.
