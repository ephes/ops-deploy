# gotosocial

Port of the `gotosocial_deploy` Ansible role (deploy only), checked against
ops-library main `540ede2b` (2.56.0): [GoToSocial](https://docs.gotosocial.org/)
from a pinned upstream release, SQLite and local media storage under
`/var/lib/gotosocial`, the role's hardened systemd unit, a loopback listener,
the `gotosocial-admin` wrapper and a public Traefik route.

In ops-control, `just backup-gotosocial` runs the Echoport backup (runner
`gotosocial-backup`, template `gotosocial_backup.py.j2`). It archives the SQLite snapshot, config and
the media of the local accounts only (`storage/<account id>/` of every account
without a domain; the instance account's directory holds the custom emoji).
The rest of `storage/` is the remote media cache, which GoToSocial prunes after
`media_remote_cache_duration` and fetches again on demand. After restoring
such an archive, run `gotosocial-admin media prune all --dry-run=false` with
the service stopped, so the remote media the database still marks as cached
are marked uncached and re-fetched.

```python
from pydantic import SecretStr
from ops_deploy.services.gotosocial import GotosocialConfig, deploy_gotosocial

cfg = GotosocialConfig(
    host="fedi.example.org",  # the DNS name GoToSocial is served on
    account_domain="example.org",  # handles are @user@example.org
    traefik_cert_resolver="letsencrypt",
)
deploy_gotosocial(cfg)  # or deploy_gotosocial(cfg, SecretStr(smtp_password))
```

The config is a `RoleConfig` (no secrets file of its own). The optional SMTP
password is the deploy's second argument; ops-control reads it from an
optional SOPS file (see its `docs/PYINFRA.md`).

## Configuration (`GotosocialConfig`)

Fields are the role's `gotosocial_*` variables without the prefix, with the
role's defaults.

| Field | Default | Notes |
|---|---|---|
| `host` | required | lower-case DNS name (the role's pattern); the role's `CHANGEME` fails it |
| `account_domain` | `""` | handle domain; empty means `host`. `host` must equal it or be a subdomain of it |
| `allow_domain_layout_change` | `false` | only for a wiped data directory (see below) |
| `version`, `release_checksums` | `0.22.3`, amd64 + arm64 | `X.Y.Z` and `sha256:<64 hex>`; bump together |
| `download_base_url` | Codeberg releases | http(s), no credentials, query or trailing slash; the archive is always checksum-verified |
| `user`, `group`, `service_name` | `gotosocial` | |
| `install_root`, `config_dir`, `data_dir` | `/opt/gotosocial`, `/etc/gotosocial`, `/var/lib/gotosocial` | the role's derived paths (`releases/<version>`, `current`, `config.yaml`, `sqlite.db`, `storage`, `.cache`, `.ops-domain-layout`) follow from them |
| `admin_wrapper_path` | `/usr/local/sbin/gotosocial-admin` | |
| `bind_address`, `port` | `127.0.0.1`, `10070` | loopback only (`127.0.0.1` or `::1`), port 1025-65535 |
| `trusted_proxies` | `127.0.0.1/32`, `::1` | IP addresses or networks |
| instance settings | role defaults | `application_name`, `landing_page_user`, `instance_languages`, `accounts_registration_open`, `instance_expose_public_timeline`, `instance_robots_allow_indexing`, `media_remote_cache_duration`, `cache_memory_target`, `log_level`, `log_client_ip` |
| `smtp_host`, `smtp_port`, `smtp_username`, `smtp_from` | disabled, `587` | `smtp_from` is required when `smtp_host` is set |
| `extra_config` | `{}` | merged over the rendered settings (recursively, as `combine(recursive=True)`); keys containing `password`, `secret` or `key` and the role's guarded keys (`GUARDED_CONFIG_KEYS`: host, account-domain, protocol, listener, trusted proxies, database, storage, Let's Encrypt, web asset paths, registrations) are refused |
| `packages` | `ca-certificates`, `sqlite3`, `tar` | |
| `service_enabled`, `service_state` | `true`, `started` | `stopped` prepares an instance without running it |
| `systemd_memory_max` | `1G` | empty removes the limit |
| `traefik_enabled` | `true` | `false` removes the route file |
| `traefik_host` | `host` | |
| `traefik_entrypoints`, `traefik_http_entrypoint` | `web-secure`, `web` | non-empty plain names |
| `traefik_cert_resolver`, `traefik_middlewares` | `""`, none | empty resolver: `tls: {}` |
| `traefik_unsigned_actor_peers` | none | peer domains (lower-case DNS names, no repeats, not this instance) whose signed actor fetches reach GoToSocial without their signature; see [Signature loops](#signature-loops). None: the route is unchanged |
| `traefik_config_path` | `/etc/traefik/dynamic/gotosocial.yml` | |
| `healthcheck_enabled`, `healthcheck_retries`, `healthcheck_delay` | `true`, `30`, `2` | |

Not configurable, unlike in the role: the derived paths one by one (they
follow the three roots), `gotosocial_guarded_config_keys` and
`gotosocial_download_url`. Values that land unquoted in the unit, the
wrapper (a `sh` script) or the route are restricted to characters those
files carry safely (paths, names, the memory limit); text settings must be
single lines. Every check runs when the config is built, before any
connection; errors never quote the value.

## What the deploy does

The role's task files, in the role's order:

1. Renders `config.yaml`, the unit, the wrapper and the route on the
   controller; requires Linux with systemd and a release checksum for the
   host architecture (`uname -m`: `x86_64` -> `amd64`, `aarch64` -> `arm64`).
2. **Domain layout guard** (`layout.yml`), while planning: reads
   `<data_dir>/.ops-domain-layout` as raw bytes (like `slurp`) and refuses the
   deploy when it records another `"<host> <account-domain>"` pair than the
   one asked for (both sides trimmed, as the role compares them), unless
   `allow_domain_layout_change`. A missing marker passes (first deploy, or an
   instance deployed before the guard). The refusal names both pairs and
   happens before any operation, so nothing changes at all.
3. Packages (`packages.yml`): `apt` install (with the role's cache refresh
   when older than an hour) of the ones `dpkg` does not list as installed.
4. `user.yml`: system group and user (`/usr/sbin/nologin`, home
   `data_dir`, no home created; like `ansible.builtin.user`, an existing
   user's shell, home and primary group are set to these), the install
   root and `releases/` (`root:root 0755`), the config directory
   (`root:<group> 0750`) and the data, storage and cache directories
   (`<user> 0700`).
5. `binary.yml`: when `releases/<version>/gotosocial` does not exist, a
   host-side installer (`files/release_host.py`, `python3 -I`) downloads the
   archive, checks its sha256, unpacks it with `tar --no-same-owner` in a
   private staging directory below `releases/` and renames the tree into
   place (`root:root 0755`). A present release is never downloaded again.
   Then `current` -> `releases/<version>` and the admin wrapper
   (`root:root 0750`).
6. `config.yml`: `config.yaml` (`root:<group> 0640`) through
   [`secret_file`](../concepts/helpers.md), so the SMTP password travels
   only on stdin.
7. `systemd.yml`/`service.yml`: the unit; `daemon-reload` when it changed
   or systemd reports a reload owed; enable (or disable); then started:
   start if not running, restart when the `current` link, `config.yaml` or
   the unit changed (never right after the start), or stopped.
8. `health.yml`: `GET /readyz` on the listener (30 tries, 2 s apart) when
   the service is started and `healthcheck_enabled`: a read-only operation
   that runs `files/ready_host.py` with `python3 -I`, like the role's
   `uri` (the host needs no curl). The listener must return HTTP 200 directly.
   On a redirect the probe writes the attempt number and HTTP status to stderr
   and retries the same listener URL while attempts remain. If all attempts
   fail, the rollout stops and pyinfra displays the probe output. Use pyinfra
   `-vvv` to see that output during successful rollouts as well. Configure the
   listener to serve `/readyz` directly if it currently redirects.
9. `layout_record.yml`: writes `"<host> <account-domain>\n"` to the marker
   (`root:root 0644`); unchanged content is not rewritten.
10. `traefik.yml`: the route (`root:root 0644`) in its directory
    (`root:root 0755`), or removes it when routing is disabled.

A converged host (whether the role or this deploy wrote it) gets read-only
probes and the readiness check only.

## The domain layout guard

GoToSocial cannot change `host`/`account-domain` once it has federated:
remote servers cache the mapping, and the instance actor and its keys are
bound to it. The marker records the pair of the first deploy. The guard is
the role's: same file, same content, same comparison, same override, the
record written after the health check. Two cases refuse here where the role
would not:

- a marker that exists but is not a regular file (a directory, any symlink):
  the former role's `slurp` failed, so its guard passed and the role failed later
  when it records the layout; here the deploy stops before anything changes,
  also with `allow_domain_layout_change`;
- a failing probe (the host cannot answer) stops the deploy instead of
  reading as "no marker".

## Signature loops

Some peers verify the HTTP signature of a fetch from this instance by
fetching the signing actor (`/users/<name>`), signed with their own key.
GoToSocial authenticates that fetch before it answers. If it does not know
the peer yet, it first dereferences the peer's instance (`robots.txt`,
NodeInfo, `api/v1/instance`) with signed requests. The peer verifies each of
them by fetching the actor again, so neither side ever answers. Every fetch
then hangs until the peer gives up (60 s, logged as 499), and the peer keeps
retrying.

`traefik_unsigned_actor_peers` breaks the loop on this side. It adds the
router `gotosocial-unsigned-actor-get` (priority 1000, the secure entry
points and `gotosocial-headers` plus `traefik_middlewares`) for a `GET` of
`^/users/[^/]+# gotosocial

Port of the `gotosocial_deploy` Ansible role (deploy only), checked against
ops-library main `540ede2b` (2.56.0): [GoToSocial](https://docs.gotosocial.org/)
from a pinned upstream release, SQLite and local media storage under
`/var/lib/gotosocial`, the role's hardened systemd unit, a loopback listener,
the `gotosocial-admin` wrapper and a public Traefik route.

In ops-control, `just backup-gotosocial` runs the Echoport backup (runner
`gotosocial-backup`, template `gotosocial_backup.py.j2`). It archives the SQLite snapshot, config and
the media of the local accounts only (`storage/<account id>/` of every account
without a domain; the instance account's directory holds the custom emoji).
The rest of `storage/` is the remote media cache, which GoToSocial prunes after
`media_remote_cache_duration` and fetches again on demand. After restoring
such an archive, run `gotosocial-admin media prune all --dry-run=false` with
the service stopped, so the remote media the database still marks as cached
are marked uncached and re-fetched.

```python
from pydantic import SecretStr
from ops_deploy.services.gotosocial import GotosocialConfig, deploy_gotosocial

cfg = GotosocialConfig(
    host="fedi.example.org",  # the DNS name GoToSocial is served on
    account_domain="example.org",  # handles are @user@example.org
    traefik_cert_resolver="letsencrypt",
)
deploy_gotosocial(cfg)  # or deploy_gotosocial(cfg, SecretStr(smtp_password))
```

The config is a `RoleConfig` (no secrets file of its own). The optional SMTP
password is the deploy's second argument; ops-control reads it from an
optional SOPS file (see its `docs/PYINFRA.md`).

## Configuration (`GotosocialConfig`)

Fields are the role's `gotosocial_*` variables without the prefix, with the
role's defaults.

| Field | Default | Notes |
|---|---|---|
| `host` | required | lower-case DNS name (the role's pattern); the role's `CHANGEME` fails it |
| `account_domain` | `""` | handle domain; empty means `host`. `host` must equal it or be a subdomain of it |
| `allow_domain_layout_change` | `false` | only for a wiped data directory (see below) |
| `version`, `release_checksums` | `0.22.3`, amd64 + arm64 | `X.Y.Z` and `sha256:<64 hex>`; bump together |
| `download_base_url` | Codeberg releases | http(s), no credentials, query or trailing slash; the archive is always checksum-verified |
| `user`, `group`, `service_name` | `gotosocial` | |
| `install_root`, `config_dir`, `data_dir` | `/opt/gotosocial`, `/etc/gotosocial`, `/var/lib/gotosocial` | the role's derived paths (`releases/<version>`, `current`, `config.yaml`, `sqlite.db`, `storage`, `.cache`, `.ops-domain-layout`) follow from them |
| `admin_wrapper_path` | `/usr/local/sbin/gotosocial-admin` | |
| `bind_address`, `port` | `127.0.0.1`, `10070` | loopback only (`127.0.0.1` or `::1`), port 1025-65535 |
| `trusted_proxies` | `127.0.0.1/32`, `::1` | IP addresses or networks |
| instance settings | role defaults | `application_name`, `landing_page_user`, `instance_languages`, `accounts_registration_open`, `instance_expose_public_timeline`, `instance_robots_allow_indexing`, `media_remote_cache_duration`, `cache_memory_target`, `log_level`, `log_client_ip` |
| `smtp_host`, `smtp_port`, `smtp_username`, `smtp_from` | disabled, `587` | `smtp_from` is required when `smtp_host` is set |
| `extra_config` | `{}` | merged over the rendered settings (recursively, as `combine(recursive=True)`); keys containing `password`, `secret` or `key` and the role's guarded keys (`GUARDED_CONFIG_KEYS`: host, account-domain, protocol, listener, trusted proxies, database, storage, Let's Encrypt, web asset paths, registrations) are refused |
| `packages` | `ca-certificates`, `sqlite3`, `tar` | |
| `service_enabled`, `service_state` | `true`, `started` | `stopped` prepares an instance without running it |
| `systemd_memory_max` | `1G` | empty removes the limit |
| `traefik_enabled` | `true` | `false` removes the route file |
| `traefik_host` | `host` | |
| `traefik_entrypoints`, `traefik_http_entrypoint` | `web-secure`, `web` | non-empty plain names |
| `traefik_cert_resolver`, `traefik_middlewares` | `""`, none | empty resolver: `tls: {}` |
| `traefik_unsigned_actor_peers` | none | peer domains (lower-case DNS names, no repeats, not this instance) whose signed actor fetches reach GoToSocial without their signature; see [Signature loops](#signature-loops). None: the route is unchanged |
| `traefik_config_path` | `/etc/traefik/dynamic/gotosocial.yml` | |
| `healthcheck_enabled`, `healthcheck_retries`, `healthcheck_delay` | `true`, `30`, `2` | |

Not configurable, unlike in the role: the derived paths one by one (they
follow the three roots), `gotosocial_guarded_config_keys` and
`gotosocial_download_url`. Values that land unquoted in the unit, the
wrapper (a `sh` script) or the route are restricted to characters those
files carry safely (paths, names, the memory limit); text settings must be
single lines. Every check runs when the config is built, before any
connection; errors never quote the value.

## What the deploy does

The role's task files, in the role's order:

1. Renders `config.yaml`, the unit, the wrapper and the route on the
   controller; requires Linux with systemd and a release checksum for the
   host architecture (`uname -m`: `x86_64` -> `amd64`, `aarch64` -> `arm64`).
2. **Domain layout guard** (`layout.yml`), while planning: reads
   `<data_dir>/.ops-domain-layout` as raw bytes (like `slurp`) and refuses the
   deploy when it records another `"<host> <account-domain>"` pair than the
   one asked for (both sides trimmed, as the role compares them), unless
   `allow_domain_layout_change`. A missing marker passes (first deploy, or an
   instance deployed before the guard). The refusal names both pairs and
   happens before any operation, so nothing changes at all.
3. Packages (`packages.yml`): `apt` install (with the role's cache refresh
   when older than an hour) of the ones `dpkg` does not list as installed.
4. `user.yml`: system group and user (`/usr/sbin/nologin`, home
   `data_dir`, no home created; like `ansible.builtin.user`, an existing
   user's shell, home and primary group are set to these), the install
   root and `releases/` (`root:root 0755`), the config directory
   (`root:<group> 0750`) and the data, storage and cache directories
   (`<user> 0700`).
5. `binary.yml`: when `releases/<version>/gotosocial` does not exist, a
   host-side installer (`files/release_host.py`, `python3 -I`) downloads the
   archive, checks its sha256, unpacks it with `tar --no-same-owner` in a
   private staging directory below `releases/` and renames the tree into
   place (`root:root 0755`). A present release is never downloaded again.
   Then `current` -> `releases/<version>` and the admin wrapper
   (`root:root 0750`).
6. `config.yml`: `config.yaml` (`root:<group> 0640`) through
   [`secret_file`](../concepts/helpers.md), so the SMTP password travels
   only on stdin.
7. `systemd.yml`/`service.yml`: the unit; `daemon-reload` when it changed
   or systemd reports a reload owed; enable (or disable); then started:
   start if not running, restart when the `current` link, `config.yaml` or
   the unit changed (never right after the start), or stopped.
8. `health.yml`: `GET /readyz` on the listener (30 tries, 2 s apart) when
   the service is started and `healthcheck_enabled`: a read-only operation
   that runs `files/ready_host.py` with `python3 -I`, like the role's
   `uri` (the host needs no curl). The listener must return HTTP 200 directly.
   On a redirect the probe writes the attempt number and HTTP status to stderr
   and retries the same listener URL while attempts remain. If all attempts
   fail, the rollout stops and pyinfra displays the probe output. Use pyinfra
   `-vvv` to see that output during successful rollouts as well. Configure the
   listener to serve `/readyz` directly if it currently redirects.
9. `layout_record.yml`: writes `"<host> <account-domain>\n"` to the marker
   (`root:root 0644`); unchanged content is not rewritten.
10. `traefik.yml`: the route (`root:root 0644`) in its directory
    (`root:root 0755`), or removes it when routing is disabled.

A converged host (whether the role or this deploy wrote it) gets read-only
probes and the readiness check only.

## The domain layout guard

GoToSocial cannot change `host`/`account-domain` once it has federated:
remote servers cache the mapping, and the instance actor and its keys are
bound to it. The marker records the pair of the first deploy. The guard is
the role's: same file, same content, same comparison, same override, the
record written after the health check. Two cases refuse here where the role
would not:

- a marker that exists but is not a regular file (a directory, any symlink):
  the former role's `slurp` failed, so its guard passed and the role failed later
  when it records the layout; here the deploy stops before anything changes,
  also with `allow_domain_layout_change`;
- a failing probe (the host cannot answer) stops the deploy instead of
  reading as "no marker".

 whose `Signature` or `Authorization` header has a `keyId`
on one of these hosts (any port). Its middleware deletes both headers, so
GoToSocial answers 401 at once without fetching anything. The peer then
cannot read this instance's actors, which it could not do during the loop
either. Remove the domain again once the peer has this instance's key, for
example after an upgrade on its side. Without peers the route file is the
role's, byte for byte.

## Golden files

`tests/test_gotosocial_golden.py` renders `config.yaml`, the unit, the admin
wrapper and the route for three input sets (`tests/fixtures/gotosocial/`):
the defaults, a full set (SMTP, nested `extra_config`, languages,
middlewares, no memory limit, another route host) and an IPv6 listener with
other users and roots. They must stay byte-identical to
`tests/golden/gotosocial/<case>/`, the files Ansible itself rendered from the
retired role (ansible-core 2.21, ops-library `540ede2b`), so the next deploy
rewrites nothing on hosts the role set up. `config.yaml` is
`to_nice_yaml(indent=2, sort_keys=True)` over the settings merged with
`extra_config`, including the template module's final-newline handling.

Differences from the role, all on the side of changing less:

- Packages are only installed (and the apt cache only refreshed) when one is
  missing; the former role refreshed an hour-old cache on every run.
- The release is unpacked in a staging directory and renamed into place; an
  interrupted run leaves no release directory that looks installed. An
  existing release directory without the binary is refused, not unpacked
  over (review it, then remove it). The role downloads to a fixed name in
  `/tmp`.
- Traefik is never reloaded: its file provider watches the directory. The
  former role's `reload traefik` handler ignored its own failure.
- GoToSocial is also restarted when `config.yaml`, the unit or the `current`
  link is newer than the running process: an earlier run that wrote one of
  them and failed before its restart. The former role lost that restart with its
  handlers. The read-only probe (`files/restart_host.py`) compares the files'
  nanosecond mtimes with the unit's `ActiveEnterTimestamp` in microseconds
  (`systemctl show --timestamp=us+utc`, systemd 248 or newer), so a write in
  the same second as the start still counts; a timestamp it cannot read
  fails the deploy while planning.
- The two stricter layout-guard cases above.

## Tests

- `tests/test_gotosocial.py`: fake-connector scenarios: first run (order,
  commands, uploads), converged host (no mutating operation), drift of each
  file (restart only for config, unit and link), a new version, the
  lost-restart probe (and its sub-second comparison), the Python readiness
  check, stopped/disabled states, every layout-guard case (a failing marker
  read fails the probe),
  disabled routing, the SMTP password only on stdin, the role's assertions,
  and the host-side installer (unpack, bad checksum, missing binary, partial
  or group-writable directories, fixed error messages).
- `tests/test_gotosocial_golden.py`: the host files against their goldens.
- `tests/test_gotosocial_docker.py`: a real install in an owned systemd
  container, skipped unless `GOTOSOCIAL_DOCKER_CONTAINER` holds the full ID
  of a running container named `ops-deploy-gotosocial-20261021`, labelled
  `ops-deploy.fixture=gotosocial-systemd` and
  `ops-deploy.run=gotosocial-20261021`, with `--network none`, not
  privileged, `--cgroupns private`, `SYS_ADMIN` as the only added
  capability, no mounts, ports or devices and systemd as PID 1. Built from
  `debian:trixie` with `systemd systemd-sysv python3 python3-apt
  ca-certificates sqlite3 tar curl iproute2` and the checksum-verified
  release archive copied to `/srv/gts-release/v<version>/` (the test serves
  it on the container's loopback), `--tmpfs /run --tmpfs /run/lock`, an entry
  point that remounts its cgroup2 tree writable before `exec /sbin/init`
  (AppArmor unconfined). It covers the fresh install (file owners and modes,
  `/readyz`, a loopback-only listener, an account created with the wrapper
  and resolved through WebFinger), an actual second run without a mutating
  operation or restart, the refused layout change, and drift and a lost
  restart (one restart each).
