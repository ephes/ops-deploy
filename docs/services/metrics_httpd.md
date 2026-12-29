# metrics-httpd endpoints

`ops_deploy.services._metrics_httpd` runs, for one endpoint unit, the HTTP
server the unit names: it installs the pinned Rust `metrics-httpd` release,
checks the unit's configuration with it, verifies the running unit and
removes the Python script it replaced. It ports the former
`metrics_httpd_switch` role (`rust/metrics-httpd/PLAN.md` 7.2, 7.4 and 10.6).

These endpoints run Rust only; their Python servers were retired on
2026-12-22:

| Deploy | Unit | Mode | Script the deploy removes |
|---|---|---|---|
| [`metrics_endpoint`](metrics_endpoints.md) | `metrics-endpoint` | `script` | `/usr/local/bin/metrics_httpd.py` |
| [`torrent_vpn_metrics_endpoint`](metrics_endpoints.md) | `torrent-vpn-metrics-endpoint` | `json-file` | `/usr/local/bin/torrent_vpn_metrics_httpd.py` |
| [`dns_metrics_endpoint`](metrics_endpoints.md) | `dns-metrics-endpoint` | `json-file` | `/usr/local/bin/dns_metrics_httpd.py` |
| [`dns`](dns.md) | `ddns-status-endpoint` | `json-file` | `/usr/local/bin/ddns_status_httpd.py` |
| [`thermal_monitoring`](thermal_monitoring.md) | `thermal-metrics-endpoint` | `json-file` | `/usr/local/bin/thermal_metrics_httpd.py` |
| [`fractal_monitoring`](fractal_monitoring.md) | `storage-metrics-endpoint`, `backup-metrics-endpoint` | `json-file` | `/usr/local/bin/{storage,backup}_metrics_httpd.py` |
| [`timer_watch`](timer_watch.md) | `timer-watch-endpoint` | `json-file` | none |
| [`cast_tenants`](cast_tenants.md#status-for-the-monitoring) | `cast-tenants-status-endpoint` | `json-file` | none |
| `infra.tailscale` | `tailscale-metrics-endpoint` | `json-file` | `/usr/local/bin/tailscale_metrics_httpd.py` |
| [`openclaw`](openclaw.md) | `openclaw-metrics-endpoint` | `json-file` | `/usr/local/bin/openclaw_metrics_httpd.py` |
| [`os_apt_maintenance`](os_apt_maintenance.md) | `os-apt-maintenance-endpoint` | `apt-state` | `/usr/local/bin/os_apt_maintenance_httpd.py` |
| [`logyard`](logyard.md) (core) | `logyard-health-endpoint` | `logyard-health` | `/usr/local/bin/logyard_health_httpd.py` |

[`django_site`](django_site.md#background-tasks-for-monitoring) with
`tasks_endpoint` adds `<site>-tasks-endpoint` (`script` mode), which never had a
Python server.

Three deploys still have a Python server of their own and choose with
`httpd_impl`:

| Deploy | Unit | Mode |
|---|---|---|
| [`static_site`](static_site.md) | `<service_name>` | `static` |
| [`os_lifecycle`](os_lifecycle.md) | `os-lifecycle-endpoint`, `os-lifecycle-remote-endpoint` | `json-file` |
| [`nfs_tls_status`](nfs_tls_status.md) | `nfs-tls-status-endpoint` | `json-file` |

The unit file itself names the server:

```ini
ExecStart=/opt/metrics-httpd/<version>/metrics-httpd <argv>
```

Until the retirement every unit named its Python script, and a drop-in
`/etc/systemd/system/<unit>.service.d/metrics-httpd-impl.conf` selected Rust.
A deploy removes that drop-in, and its directory when nothing else is in it.
It deletes only the script of the table: one at a former custom `server_path`
stays and is unused.

## Configuration

A Rust-only endpoint's config has two fields (`HttpdReleaseFields`; for
logyard they sit on `HealthEndpoint`, for openclaw on `OpenClawConfig.httpd`):

| Field | Default | Meaning |
|---|---|---|
| `httpd_rust_version` | `""` | the fleet pin `metrics_httpd_rust_version`, e.g. `0.1.3` |
| `httpd_rust_sha256` | `""` | the fleet pin `metrics_httpd_rust_sha256`: the sha256 of the release archive |

A malformed or half-set pin is refused before any connection; a missing one
stops the deploy of an enabled endpoint before its first operation.

The three deploys with a Python server add `httpd_impl` (`python`, the
default, or `rust`; `HttpdSwitchFields`). `rust` needs the release as above.
With `python` a malformed pin only warns and installs nothing, so it never
blocks the switch back.

## What the deploy does

`select`, before the unit file is written, so that a refused release or
configuration leaves the running unit as it was:

1. The unit name must be usable as a pin name (`[a-z0-9][a-z0-9_-]*`).
   Inputs only the Rust path uses (the argv: no `%`, `$`, `"`, `\` or control
   character, a metrics-httpd mode first; the sandbox: `Key=Value` lines
   without `User=`/`Group=`; the unit's user and group) stop `rust` before
   any operation and only warn for `python` (the check of step 4 is then
   skipped). The rules are `rules.py`.
2. `python`: the former drop-in is removed first.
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
5. `rust`: the former drop-in is removed.

The deploy then writes the unit file. A changed unit or a removed drop-in
reloads systemd and restarts the unit once; an unchanged one restarts nothing.

`verify` (after the restart), read-only and on every run:

6. `files/verify_host.py`, sent on stdin to `/usr/bin/python3 -I -` as root:
   up to 15 reads 2 s apart until the unit is active with a main process that
   runs the selected implementation (`rust`: `/proc/<pid>/exe` is the
   versioned binary or its resolved path; `python`: the script is a word of
   `/proc/<pid>/cmdline`), then up to 15 unauthenticated `GET
   http://<bind>:<port><path>` (no proxy, no redirect, no credentials) until
   the answer is right: `401` with `WWW-Authenticate: Basic
   realm="<realm>"`, `200` with a JSON object holding `status` (logyard, with
   a timeout covering Loki and the listed units), `200` for `/` (static). A
   bind address the unit's `IPAddressAllow=` would not let the probe in from,
   or a host name, skips the probe with a message. A failure stops the deploy
   before the Python script goes, any pin moves or anything is pruned.
7. `rust`: the retired Python script is removed.
8. `pin_release`: `rust` pins the version for the unit; `python` removes the
   unit's pin and keeps its version as the rollback pin.
9. `prune_releases` keeps the three newest versions, every pin of every unit,
   the selected binary, the binary the unit named before this run and the
   executable the unit ran while planning; it deletes nothing when that
   executable could not be read, and is skipped after a failed install.

A converged host gets read-only operations only: the validation of an
installed release, its `--check-config`, and the check of step 6.

## Rollback

- To another Rust release: pin its version and sha256 and deploy the unit's
  service. The previous version is still installed (the unit's rollback pin).
- To the Python server of a retired endpoint: pin the last ops-deploy commit
  that had it (`c265e87e`) together with the inventory of that time
  (`metrics_httpd_impl: python`, or `<role>_impl: python` for one endpoint)
  and deploy the service. That version writes the script, the Python unit file
  and removes the unit's pin again.
- For the three deploys that still choose: `httpd_impl: python` and deploy.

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
  `TasksMax=` (which would also cap the Rust release a unit may run instead).
- The listen backlog is set explicitly to `BOUNDED_HTTPD_LISTEN_BACKLOG`
  (128, the Rust release's `LISTEN_BACKLOG`, below Linux's default
  `net.core.somaxconn` of 4096); socketserver's default `request_queue_size`
  (5 on the hosts' Python) overflowed on
  staging's static sites when a crawler burst arrived through Traefik
  (2026-12, kernel "Possible SYN flooding" on 127.0.0.1:10061 and :10071).
- `BoundedRequestMixin` (the first base of every handler class): each read
  waits at most the handler's `timeout` (`BOUNDED_HTTPD_READ_TIMEOUT`, 10 s),
  and the request line and headers must arrive within `BOUNDED_HTTPD_HEADER_DEADLINE` (15 s)
  in total. A client that drips one byte just inside the read timeout is cut
  off too. The deadline is armed again for each request of a keep-alive
  connection; once the headers are in, the response is written with the plain
  read timeout.

The scripts that carry it:

| Deploy | Script |
|---|---|
| `os_lifecycle`, `nfs_tls_status` | `os_lifecycle_httpd.py` (nfs_tls_status installs it as `nfs_tls_status_httpd.py`) |
| `rustfs` | `replication_status.py` |
| `static_site` | `static-site-httpd.py` |
| `cast_tenants` | `busy.py`, `send_package.py` |
| `obs_daily` | `obs_status.py` |
| `voice_session_proxy` | `voice_session_proxy.py` |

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
  of the role's list (the live executable after the check and the previously
  named binary), and an unreadable one blocks the prune.
- A release pin that is not a version with a sha256 is not installed with
  `python` (the former role tried the install and handled the failure as a warning).
- No `local_archive` and no install root other than `/opt/metrics-httpd`.

## Tests

`tests/test_metrics_httpd_switch.py`: the `ExecStart=` value; the release
grammar is the vendored `rust_release` one; the config refusals; the plans of
select and verify on the fake connector (Rust in order, with the former
drop-in and the retired script, refused, not running, converged, a first
deploy without credentials; Python with no, an installed and a new release, an
ignored refusal, a failed soft install, a malformed pin, inputs Rust would
refuse; the switch back; an unreadable live state; probe addresses and skipped
probes); the inputs of thermal, static site and logyard against their units,
and each of the three on a host from before the retirement (the drop-in, the
unit, one restart, the script). `verify_host.py` runs locally against a fake
`systemctl`, a fake `/proc` and a local HTTP server (every probe expectation,
wrong executables, inactive units, no credentials even with a `.netrc`).
