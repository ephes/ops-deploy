# metrics-httpd switch

`ops_deploy.services._metrics_httpd` selects, for one endpoint unit, the
existing Python HTTP server or the pinned Rust `metrics-httpd` release. It
ports the former `metrics_httpd_switch` role (see sections 7.2 and 7.4,
slice S5e, in `rust/metrics-httpd/PLAN.md`) and is shared by these deploys:

| Deploy | Unit | Role | Mode |
|---|---|---|---|
| [`thermal_monitoring`](thermal_monitoring.md) | `thermal-metrics-endpoint` | `thermal_metrics_endpoint` | `json-file` |
| [`logyard`](logyard.md) (core) | `logyard-health-endpoint` | `logyard_deploy` | `logyard-health` |
| [`static_site`](static_site.md) | `<service_name>` | `static_site_deploy` | `static` |
| [`metrics_endpoint`](metrics_endpoints.md) | `metrics-endpoint` | `metrics_endpoint` | `script` |
| [`torrent_vpn_metrics_endpoint`](metrics_endpoints.md) | `torrent-vpn-metrics-endpoint` | existing torrent endpoint role | `json-file` |
| [`nfs_tls_status`](nfs_tls_status.md) | `nfs-tls-status-endpoint` | none (native) | `json-file` |

Each unit keeps its unit file and Python script exactly as before. Rust is
selected by one systemd drop-in, the role's template rendered byte for byte:

```ini
# /etc/systemd/system/<unit>.service.d/metrics-httpd-impl.conf
# Managed by ops-library metrics_httpd_switch: selects the Rust metrics-httpd.
# Remove this file (daemon-reload, restart) to fall back to Python.
[Service]
ExecStart=
ExecStart=/opt/metrics-httpd/<version>/metrics-httpd <argv>
```

Pyinfra preserves the drop-in format, install directory
(`helpers.rust_release`) and pin files used by the former role. To switch
an endpoint back to Python, select Python in its ops-control configuration,
review `just pyinfra-check <service>`, then run `just deploy-one <service>`.

## Configuration

Each deploy's config gets three fields (`HttpdSwitchFields`; for logyard
they sit on `HealthEndpoint`):

| Field | Default | Meaning |
|---|---|---|
| `httpd_impl` | `python` | `python` or `rust`: the role's `<role>_impl` (`thermal_metrics_endpoint_impl`, `logyard_health_impl`, `static_site_impl`) |
| `httpd_rust_version` | `""` | the fleet pin `metrics_httpd_rust_version`, e.g. `0.1.0`; empty installs nothing |
| `httpd_rust_sha256` | `""` | the fleet pin `metrics_httpd_rust_sha256`: the sha256 of the release archive |

`rust` needs a release version and its 64-hex sha256 (refused before any
connection otherwise). With `python` a malformed pin only warns and installs
nothing, so it never blocks the switch back. The private side maps the
inventory to these fields as the role defaults resolve them
(`<role>_impl`, else `metrics_httpd_impl`, else `python`).

## What the deploy does

`select` (after the unit file, before the unit's reload and restart):

1. The unit name must be usable as a pin name (`[a-z0-9][a-z0-9_-]*`).
   Inputs only the Rust path uses (the argv: no `%`, `$`, `"`, `\` or control
   character, a metrics-httpd mode first; the sandbox: `Key=Value` lines
   without `User=`/`Group=`; the unit's user and group) stop `rust` before
   any operation and only warn for `python` (the check of step 4 is then
   skipped). These rules are ops-library's `plugins/filter/metrics_httpd.py`,
   vendored byte for byte as `rules.py`.
2. `python`: the drop-in is removed first.
3. With a release version: `helpers.rust_release.install_release` installs it
   under `/opt/metrics-httpd/<version>/` and runs `metrics-httpd --version` as
   the unit's user. A failure stops `rust`; with `python` it only warns. An
   installed version is only validated (read-only).
4. If the release is (or just got) installed: `systemd-run --wait --pipe
   --collect --quiet --property=User=<user> --property=Group=<group>
   --property=<sandbox line>... <binary> <argv> --check-config`, read-only.
   It binds nothing and prints no hash or password. A refusal stops `rust`
   before anything is switched; with `python` it is an ignored error (the
   unit stays on Python), shown as `Error (ignored)`.
5. `rust`: `/etc/systemd/system/<unit>.service.d` (`root:root 0755`) and the
   drop-in (`root:root 0644`). A drop-in that appears, changes or disappears
   reloads systemd and restarts the unit (through the deploy's own
   `daemon-reload` and restart triggers); an unchanged one restarts nothing.

`verify` (after the restart), read-only and on every run:

6. `files/verify_host.py`, sent on stdin to `/usr/bin/python3 -I -` as root:
   up to 15 reads 2 s apart until the unit is active with a main process that
   runs the selected implementation (`rust`: `/proc/<pid>/exe` is the
   versioned binary or its resolved path; `python`: the role's script is a
   word of `/proc/<pid>/cmdline`), then up to 15 unauthenticated `GET
   http://<bind>:<port><path>` (no proxy, no redirect, no credentials) until
   the answer is right: `401` with `WWW-Authenticate: Basic
   realm="<realm>"` (thermal), `200` with a JSON object holding `status`
   (logyard, with a timeout covering Loki and the listed units), `200` for
   `/` (static). A bind address the unit's `IPAddressAllow=` would not let
   the probe in from, or a host name, skips the probe with a message. A
   failure stops the deploy before any pin moves or anything is pruned.
7. `pin_release`: `rust` pins the version for the unit; `python` removes the
   unit's pin and keeps its version as the rollback pin.
8. `prune_releases` keeps the three newest versions, every pin of every unit,
   the selected binary, the binary the drop-in named before this run and the
   executable the unit ran while planning; it deletes nothing when that
   executable could not be read, and is skipped after a failed install.

A converged host gets read-only operations only: the validation of an
installed release, its `--check-config`, and the check of step 6.

## Rollback

- Normal: `httpd_impl: python` (inventory: `<role>_impl: python` or
  `metrics_httpd_impl: python`) and deploy. The drop-in disappears and the
  unit restarts the Python script every deploy keeps installed.
- Emergency, on the host as root: `rm
  /etc/systemd/system/<unit>.service.d/metrics-httpd-impl.conf && systemctl
  daemon-reload && systemctl restart <unit>`; flip the inventory before the
  next deploy.

## Python endpoints: bounded-httpd

Every Python HTTP endpoint ops-deploy installs carries the same block,
`services/_metrics_httpd/files/bounded_httpd.py`, copied verbatim into the
script (between the `bounded-httpd begin` and `end` markers). It closes
ops-control `docs/SECURITY_AUDIT_OPSLIB_ENDPOINTS_2026_11_12.md` E1: a
single-threaded `socketserver.TCPServer` without a timeout let one idle
tailnet connection stall every Nyxmon check of the endpoint.

- `BoundedThreadingTCPServer`: one daemon thread per connection, at most
  `BOUNDED_HTTPD_MAX_CONNECTIONS` (32) at once. One more connection is closed
  as soon as it is accepted, so threads stay bounded without a unit
  `TasksMax=` (which would also cap the Rust release behind the same unit).
- The listen backlog is set explicitly to `BOUNDED_HTTPD_LISTEN_BACKLOG`
  (128, the Rust release's `LISTEN_BACKLOG`, below Linux's default
  `net.core.somaxconn` of 4096); socketserver's default `request_queue_size`
  (5 on the hosts' Python) overflowed on
  staging's static sites when a crawler burst arrived through Traefik
  (2026-12, kernel "Possible SYN flooding" on 127.0.0.1:10061 and :10071).
- `BoundedRequestMixin` (the first base of every handler class): each read
  waits at most the handler's `timeout` (`BOUNDED_HTTPD_READ_TIMEOUT`, 10 s;
  the DNS metrics endpoint keeps its own `request_timeout`), and the request
  line and headers must arrive within `BOUNDED_HTTPD_HEADER_DEADLINE` (15 s)
  in total. A client that drips one byte just inside the read timeout is cut
  off too. The deadline is armed again for each request of a keep-alive
  connection; once the headers are in, the response is written with the plain
  read timeout.

The scripts that carry it:

| Deploy | Script |
|---|---|
| `metrics_endpoint` | `metrics_httpd.py` |
| `torrent_vpn_metrics_endpoint` | `torrent_vpn_metrics_httpd.py` |
| `thermal_monitoring` | `thermal_metrics_httpd.py` |
| `fractal_monitoring` | `storage_metrics_httpd.py`, `backup_metrics_httpd.py` |
| `infra.tailscale` | `tailscale_metrics_httpd.py` |
| `openclaw` | `openclaw_metrics_httpd.py` |
| `os_apt_maintenance` | `os_apt_maintenance_httpd.py` |
| `os_lifecycle`, `nfs_tls_status` | `os_lifecycle_httpd.py` (nfs_tls_status installs it as `nfs_tls_status_httpd.py`) |
| `dns_metrics_endpoint` | `dns_metrics_httpd.py` |
| `dns` | `ddns_status_httpd.py` |
| `rustfs` | `replication_status.py` |
| `logyard` | `logyard_health_httpd.py` |
| `static_site` | `static-site-httpd.py` |

The block is Python 3.8+ and uses only the standard library. A change to it
goes into the canonical file and every copy at once:
`tests/test_bounded_httpd.py` fails while any copy differs, while an endpoint
script builds another server class or a handler lacks the mixin, and while a
Python server outside this list appears. It also starts each script as on the
host and checks that an idle, a half-sent and a dripping connection never
stall a parallel scrape and are closed after the header deadline, plus the
connection cap, keep-alive and the slow-but-steady case on the canonical
block. Deploying a changed script restarts its unit, as any script change
does.

## Differences from the role

- The check of step 6 is one host script instead of the role's shell task
  and `uri` probe; the expectations and retries are the role's.
- The executable the unit ran while planning is protected from prune on top
  of the role's list (the live executable after the check and the drop-in's
  previous binary), and an unreadable one blocks the prune.
- A release pin that is not a version with a sha256 is not installed with
  `python` (the former role tried the install and handled the failure as a warning).
- No `local_archive` and no install root other than `/opt/metrics-httpd`.

## Tests

`tests/test_metrics_httpd_switch.py`: the drop-in, and each port's drop-in
(thermal, static site, logyard), against golden renders
(`tests/golden/metrics_httpd`); the release grammar is the vendored
`rust_release` one; the config refusals; the plans of select and verify on
the fake connector (Python with no, an installed and a new release, an
ignored refusal, a failed soft install, a malformed pin, inputs Rust would
refuse; Rust in order, refused, not running, converged; the switch back;
an unreadable live state; probe addresses and skipped probes); each
deploy's inputs against its unit (thermal: argv, IP filter; static: the
sandbox is the unit's `[Service]` lines; logyard: its `Environment=` lines,
the probe timeout) and a switch to Rust on a converged host of each deploy
(only the install, the drop-in, `daemon-reload`, the unit's restart, pin and
prune change). `verify_host.py`
runs locally against a fake `systemctl`, a fake `/proc` and a local HTTP
server (every probe expectation, wrong executables, inactive units, no
credentials even with a `.netrc`).
