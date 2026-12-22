# metrics-httpd: Rust port of the small Python HTTP endpoint daemons — plan

> **Amendment 2026-11-24.** This plan records how the port was built against
> the ops-library scripts. Ansible was removed from ops-control on 2026-11-16
> and ops-library was archived on 2026-11-18. Three changes to the test and
> runtime contracts are recorded here; the places
> are marked "(2026-11-24: ...)" below, and the crate `README.md` and
> `TESTMAP.md` describe the current state.
>
> 1. The harness reads the endpoint scripts ops-deploy installs today
>    (`src/ops_deploy`), not frozen copies, and the torrent-vpn script comes
>    from ops-deploy: there is no ops-control checkout and no kept case.
> 2. `script` mode, exit ≠ 0: the answer is the fixed 502 "Metrics script
>    failed" on both sides. The script's stderr goes to the log only (Python
>    changed first; the port followed). Releases up to 0.1.1 put it into the
>    502 page as sections 4.4 and 5.2 describe.
> 3. The installed Python endpoints serve each connection in its own thread,
>    so the slow-client case shows no stall and no D-1 difference any more.
>
> **Amendment 2026-12-22 (S10).** The Python servers of all ported endpoints
> are retired; 10.6 says what was built instead of its plan. The harness reads
> their last versions from `rust/oracle/ops_deploy`, and the static-site script,
> which ops-deploy still installs, from `src/ops_deploy`.

Status: S1 implemented (core: command line of all five modes,
`--check-config`, server, auth, Python-compatible JSON, meta, clock,
fixture generator with drift test, `TESTMAP.md`); every mode answers the
501/404/401 gate of 4.1. S2a implemented: the `json-file` mode serves all
eight variants of 4.3 (fixture `json_file.json`, writer audit in 5.3). S2b
implemented (`script` mode, fixture family `script`). S2c implemented
(`apt-state` mode, port of `EndpointRebootStateTests`, fixture family
`apt_state`). S2e implemented (`static` mode, fixture family `static`,
`parity/static_site.py` and the real-site record of D-11). S2d implemented
(`logyard-health` mode, fixture family `logyard_health` with a fake Loki
and the fake `systemctl` of `fixtures/fake-bin/`). S3 implemented: the process-level parity harness
(`parity/run_parity.py`, `just rust-parity-metrics-httpd`, a step of the
`rust` CI job) for every mode and the shadow comparer
`parity/shadow_compare.py` of 10.3. S4 done: release
`metrics-httpd-v0.1.0` (commit `20d566c4`; archive sha256
`7befbd0f4151d6eb11009d7a93a7e7defbd4559cb0c2086915fa598c6d85fc27`,
stripped binary 2,249,216 bytes = 2.14 MiB, highest `GLIBC_2.34`).
S5a implemented: the internal helper role
`metrics_httpd_switch` (7.2) and the switch in the five
`*_metrics_endpoint` roles (7.3), all with `impl: python` by default.
S5b implemented: the switch in `metrics_endpoint`, `os_apt_maintenance`,
`dns_deploy` (DDNS status endpoint) and `openclaw_deploy` (metrics
endpoint), `impl: python` by default.
S5d implemented (ops-control): the fleet pin of 7.1 in
`group_vars/all.yml` (`metrics_httpd_impl: python`, version `0.1.0` with
the S4 sha256), the switch in `torrent_vpn_metrics_endpoint` (7.3), the
runbook `docs/METRICS_HTTPD_RUST.md` and the collection gate of every
endpoint playbook (`playbooks/common/require_metrics_httpd_switch.yml`;
section 11 says why it checks the installed collection instead of a
version number).
S5c implemented: the switch in `logyard_deploy` (health endpoint) and
`static_site_deploy` (7.3), `impl: python` by default.
S5e implemented (ops-deploy + ops-control): the pyinfra ports of the switch
in `thermal_monitoring`, `logyard` (health endpoint) and `static_site`, the
ops-control mapping with its no-silent-ignore test and the ops-deploy pin
bump (7.4, "as built").
Campaign "Rust-Ports Runde 2"
(umbrella item `rust-ports-campaign`), stream `rust-metrics-httpd`. Foundation
(workspace, CI, release, install helpers): `rust/PLAN-foundation.md` (slices
F1–F4).

This document is the contract for replacing the family of small Python HTTP
servers that ops-library roles (and one ops-control role) deploy as
long-running systemd units, with one Rust binary `metrics-httpd`. It is
written for the implementers of the slices in section 11 and for the
reviewers of each slice. Every behavioural statement cites the Python code
that defines it; when this document and the Python code disagree, the Python
code wins and this document must be corrected — except where section 5 lists
an allowed difference.

Python is the oracle for the contract and the decisions, not for bytes: the
contract is status codes, header semantics, JSON documents (parsed), file
paths, permissions, users, units and logs as listed in section 4.

---

## 1. Live facts (read-only, 2026-10-21)

Gathered with `ssh root@<host>` and read-only commands (`ps`, `ss -ltnp`,
`systemctl show/cat`, `stat`, `/proc/<pid>/status`), plus the ops-library,
ops-control and ops-deploy sources at `origin/main` (ops-library `6b505fa1`,
ops-control `93368405`, ops-deploy `a017f56`). Bind addresses are written as
"TS" (the host's Tailscale IPv4) or "LAN" instead of the literal address.

### 1.1 Processes in scope (20 on 4 hosts)

Memory: `VmRSS` / `RssAnon` from `/proc/<pid>/status`, cgroup `MemoryCurrent`
from `systemctl show`. Every process is `/usr/bin/python3 <script>` with one
task (thread).

| Host | Unit | User | Listen | Path | Python script (source) | Mode (sec. 4) | VmRSS | RssAnon | cgroup |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| macmini | `metrics-endpoint` | metrics | TS:9100 | `/.well-known/health` | `/usr/local/bin/metrics_httpd.py` (`roles/metrics_endpoint/templates/metrics_httpd.py.j2`) | script | 17.1 MiB | 8.6 MiB | 11.6 MiB |
| macmini | `ddns-status-endpoint` | ddns | TS:9112 | `/.well-known/ddns` | `/usr/local/bin/ddns_status_httpd.py` (`roles/dns_deploy/files/ddns_status_httpd.py`) | json-file | 18.7 MiB | 10.1 MiB | 10.5 MiB |
| macmini | `dns-metrics-endpoint` | metrics | TS:9108 | `/.well-known/dns` | `/usr/local/bin/dns_metrics_httpd.py` (`roles/dns_metrics_endpoint/templates/dns_metrics_httpd.py.j2`) | json-file (meta merge) | 18.4 MiB | 10.3 MiB | 10.6 MiB |
| macmini | `tailscale-metrics-endpoint` | metrics | TS:9107 | `/.well-known/tailscale` | `/usr/local/bin/tailscale_metrics_httpd.py` (`roles/tailscale_metrics_endpoint/templates/…`) | json-file (path-only match) | 14.7 MiB | 6.6 MiB | 6.9 MiB |
| macmini | `thermal-metrics-endpoint` | metrics | TS:9104 | `/.well-known/thermal` | `/usr/local/bin/thermal_metrics_httpd.py` (`roles/thermal_metrics_endpoint/templates/…`; on macmini rendered by ops-deploy) | json-file | 16.2 MiB | 8.2 MiB | 8.5 MiB |
| macmini | `openclaw-metrics-endpoint` | metrics | 127.0.0.1:9104 | `/.well-known/openclaw-health` | `/usr/local/bin/openclaw_metrics_httpd.py` (`roles/openclaw_deploy/templates/openclaw-metrics-httpd.py.j2`) | json-file | 18.5 MiB | 10.6 MiB | 11.3 MiB |
| macmini | `os-apt-maintenance-endpoint` | metrics | TS:9106 | `/.well-known/os-apt-maintenance` | `/usr/local/bin/os_apt_maintenance_httpd.py` (`roles/os_apt_maintenance/templates/os_apt_maintenance_httpd.py.j2`) | apt-state | 15.6 MiB | 7.5 MiB | 7.9 MiB |
| macmini | `logyard-health-endpoint` | logyard | 127.0.0.1:9105 | `/.well-known/logyard` | `/usr/local/bin/logyard_health_httpd.py` (`roles/logyard_deploy/templates/logyard_health_httpd.py.j2`; rendered by ops-deploy) | logyard-health | 18.3 MiB | 9.0 MiB | 9.6 MiB |
| macmini | `torrent-vpn-metrics-endpoint` | metrics | TS:9102 | `/.well-known/vpn-egress` | `/usr/local/bin/torrent_vpn_metrics_httpd.py` (**ops-control** `roles/torrent_vpn_metrics_endpoint/templates/torrent_vpn_metrics_httpd.py.j2`) | json-file | 16.7 MiB | 8.5 MiB | 8.8 MiB |
| fractal | `storage-metrics-endpoint` | metrics | TS:9101 | `/.well-known/storage` | `storage_metrics_httpd.py` (`roles/storage_metrics_endpoint`) | json-file | 20.6 MiB | 10.1 MiB | 10.4 MiB |
| fractal | `backup-metrics-endpoint` | metrics | TS:9103 | `/.well-known/backup` | `backup_metrics_httpd.py` (`roles/backup_metrics_endpoint`) | json-file | 20.6 MiB | 10.2 MiB | 10.5 MiB |
| fractal | `thermal-metrics-endpoint` | metrics | TS:9104 | `/.well-known/thermal` | `thermal_metrics_httpd.py` | json-file | 20.6 MiB | 10.1 MiB | 10.4 MiB |
| fractal | `tailscale-metrics-endpoint` | metrics | LAN:9107 | `/.well-known/tailscale` | `tailscale_metrics_httpd.py` | json-file (path-only) | 20.6 MiB | 10.0 MiB | 10.3 MiB |
| fractal | `os-apt-maintenance-endpoint` | metrics | TS:9106 | `/.well-known/os-apt-maintenance` | `os_apt_maintenance_httpd.py` | apt-state | 20.5 MiB | 10.1 MiB | 10.4 MiB |
| staging | `tailscale-metrics-endpoint` | metrics | TS:9107 | `/.well-known/tailscale` | `tailscale_metrics_httpd.py` | json-file (path-only) | 20.2 MiB | 10.5 MiB | 10.8 MiB |
| staging | `os-apt-maintenance-endpoint` | metrics | TS:9106 | `/.well-known/os-apt-maintenance` | `os_apt_maintenance_httpd.py` | apt-state | 19.9 MiB | 10.3 MiB | 10.6 MiB |
| staging | `benchmarks-static` | benchmarks-static | 127.0.0.1:10061 (behind Traefik) | site root `/srv/benchmarks-static/site` | `/usr/local/libexec/benchmarks-static-httpd.py` (`roles/static_site_deploy/templates/static-site-httpd.py.j2`; rendered by ops-deploy) | static | 19.6 MiB | 9.8 MiB | 10.2 MiB |
| production | `metrics-endpoint` | metrics | TS:9100 | `/.well-known/health` | `metrics_httpd.py` | script | 20.1 MiB | 9.9 MiB | 11.0 MiB |
| production | `os-apt-maintenance-endpoint` | metrics | TS:9106 | `/.well-known/os-apt-maintenance` | `os_apt_maintenance_httpd.py` | apt-state | 20.6 MiB | 10.3 MiB | 11.0 MiB |
| production | `tailscale-metrics-endpoint` | metrics | TS:9107 | `/.well-known/tailscale` | `tailscale_metrics_httpd.py` | json-file (path-only) | 20.3 MiB | 10.0 MiB | 10.4 MiB |

Totals: macmini 9 processes, 154.0 MiB VmRSS / 85.7 MiB cgroup; fractal 5,
102.8 / 52.0 MiB; staging 3, 59.7 / 31.6 MiB; production 3, 61.1 / 32.4 MiB.
**Fleet: 20 processes, 377.6 MiB VmRSS, 201.7 MiB cgroup memory.** heis and
marina run none of them. About half of each VmRSS is file-backed (the
interpreter and its libraries); the anonymous part is ~6.5–10.5 MiB per
process.

Other facts:

- Hosts: macmini, fractal, production — Ubuntu 24.04.5, glibc 2.39, Python
  3.12.3; staging — Debian 13, glibc 2.41, Python 3.13.5; all `x86_64`.
- Every htpasswd file in scope has exactly one line and a bcrypt `$2y$` hash
  (scheme prefix checked only), mode `0640`, owner `root:<service group>`
  (`root:ddns` for DDNS, `root:metrics` otherwise).
- Every JSON file in scope is `0640 root:metrics` (DDNS: `0644 ddns:ddns`),
  ≤ 24 KB, and none contains a `NaN`/`Infinity` token.
- No unit in scope has a drop-in today.
- The JSON files are written by root (or `ddns`) **oneshot** timer services
  (`*-collector.service`, `ddns-update.service`, `os-apt-maintenance*.service`)
  as `… > f.tmp && mv f.tmp f` (atomic rename); the servers only read them.
  This privilege separation (root writer, unprivileged reader) stays.

### 1.2 Searched and out of scope

Searched: `grep -E 'http.server|BaseHTTPRequestHandler|ThreadingHTTPServer|serve_forever'`
over ops-library `roles/`, ops-control (`roles/`, `playbooks/`, `files/`,
`templates/`), ops-deploy `src/ops_deploy/services/`, and `ss -ltnp` for
every `python3` listener on all six Linux hosts. Besides the 20 above:

- `software-live-endpoint` (`roles/software_live/files/software_live.py
  serve`, port 9110, on macmini, fractal, staging, production): owned by the
  parallel stream `rust/software-live/PLAN.md`.
- `metube` (`/opt/metube/app/main.py`, 127.0.0.1:8083): an application, not
  an endpoint daemon.
- Molecule/test-only servers (`fastdeploy_restore`, `unifi_restore`,
  `mail_monitoring`, `ssh_restricted_forwarding_account` molecule files).
- `ops-control/scripts/experiments/vector_inventory_probe.py`,
  `smoke/nyxmon_coexistence.py`: tools, not deployed daemons.

### 1.3 Consumers of the endpoints

- Nyxmon json-metrics checks (JSONPath rules on the payload, e.g.
  `$.meta.age_seconds`; basic auth from the checks' data), upserted by the
  same playbooks/pyinfra modules that deploy the endpoints (e.g.
  `ops-control/pyinfra_support/macmini_monitoring.py` `CHECK_DATA`).
- Nyxmon maintenance suppression reads `os-apt-maintenance` (`suppression_url`
  in `ops-control/pyinfra_support/services.py` logyard config, `deploy-openclaw.yml`,
  `deploy-logyard-core.yml`); it reads `Content-Length` and
  `Content-Encoding` (`nyxmon/src/nyxmon/service_layer/notification_suppression.py`).
- Graphyard `http_json_metric` specs on macmini read fractal storage and
  thermal endpoints (`ops-control/inventories/prod/host_vars/macmini.yml`,
  `fractal_storage_metrics_url`, `fractal_thermal_metrics_url`) and macmini
  thermal (`macmini_thermal_metrics_url`).
- Traefik routes the static site (`static-site.traefik.yml.j2`).

All consumers are HTTP clients that parse JSON; none depends on the `Server`
header, the reason phrase or the byte layout of the JSON.

---

## 2. Deploy mechanism when this plan was written (per unit)

All production deploys run from the controller under the shared deploy lock
(section 10.1). Engine per `ops-control/services-metadata.yml` at
`origin/main`:

| Unit(s) | Hosts | Engine | Entry point | Renders the unit |
| --- | --- | --- | --- | --- |
| `metrics-endpoint` | macmini, production (group `mail_monitoring`) | Ansible | `just deploy-one metrics_endpoint` → `playbooks/deploy-metrics-endpoint.yml` (also in `deploy-mail-monitoring.yml`) | ops-library `metrics_endpoint` |
| `ddns-status-endpoint` | macmini | Ansible | `playbooks/deploy-dns.yml --tags ddns` (`dns` service; the playbook's own `ddns` tag) | ops-library `dns_deploy` (`tasks/ddns.yml`) |
| `dns-metrics-endpoint` | macmini | Ansible | `ansible-playbook -i inventories/prod/hosts.yml playbooks/deploy-dns-monitoring.yml` (`docs/DNS_MONITORING_NYXMON_CHECKS.md`) | ops-library `dns_metrics_endpoint` |
| `tailscale-metrics-endpoint` | macmini, fractal, staging, production | Ansible | `just deploy-one tailscale [host]` → `playbooks/tailscale/deploy.yml` | ops-library `tailscale_metrics_endpoint` |
| `thermal-metrics-endpoint` | macmini | **pyinfra** (since 2026-10-20) | `just deploy-one macmini_monitoring` → `ops_deploy.services.thermal_monitoring` via `pyinfra_support/macmini_monitoring.py`; Ansible rollback `-e macmini_monitoring_ansible_rollback=true` | ops-deploy (renders the ops-library role templates byte-identically) |
| `thermal-metrics-endpoint`, `storage-metrics-endpoint`, `backup-metrics-endpoint` | fractal | Ansible | `just deploy-one fractal_monitoring` → `playbooks/deploy-fractal-monitoring.yml` | ops-library roles |
| `openclaw-metrics-endpoint` | macmini | Ansible | `playbooks/deploy-openclaw.yml` (entry point per `docs/OPENCLAW_RUNBOOK.md`) | ops-library `openclaw_deploy` (`tasks/metrics.yml`) |
| `os-apt-maintenance-endpoint` | fractal, macmini, staging, production (one play) | Ansible | `just deploy-one os_apt_maintenance` → `playbooks/deploy-os-apt-maintenance.yml` (all four hosts, no `-l`) | ops-library `os_apt_maintenance` |
| `logyard-health-endpoint` | macmini | **pyinfra** (`logyard_core`, `logyard`) | `just deploy-one logyard_core` → `ops_deploy.services.logyard` | ops-deploy (vendored `logyard_health_httpd.py`) |
| `torrent-vpn-metrics-endpoint` | macmini | Ansible | `just deploy-one torrent_vpn_metrics_endpoint` → `playbooks/torrent/deploy-vpn-metrics.yml` | **ops-control** `roles/torrent_vpn_metrics_endpoint` |
| `benchmarks-static` | staging | **pyinfra** (`benchmarks_static`) | `just deploy-one benchmarks_static` | ops-deploy `services/static_site` |

Deploys of role changes need the collection version that contains them:
ops-control installs ops-library from a local checkout and refuses mismatched
versions (`scripts/check-collection-version.py`), and `~/projects` is
read-only for agents, so deploy slices use a fresh ops-library worktree at
`origin/main` with `OPS_LIBRARY_PATH=<worktree> just install-local-library`.
pyinfra deploys use the ops-deploy commit pinned in ops-control
`requirements-ops-deploy.txt`.

The pyinfra migration is in progress (45/112 roles). Every switch and cutover
slice re-reads `services-metadata.yml` at its start; if a unit's engine changed
since this plan, the slice deploys through the new engine (and, if that means
an ops-deploy port that does not exist yet, stops and reports to the
coordinator instead of inventing a path).

---

## 3. Architecture decision: one binary, one process per endpoint unit

**Decision:** one binary `metrics-httpd` with one subcommand per endpoint
family (`json-file`, `script`, `apt-state`, `logyard-health`, `static`). Every
existing unit keeps its name, user, group, sandbox, IP filter, restart policy
and ordering; only its `ExecStart` changes, through a drop-in
(`metrics-httpd-impl.conf`) that is present iff the role selects Rust.

Rejected: one process per host serving all endpoints of the host.

| Criterion | Per-unit (chosen) | One process per host |
| --- | --- | --- |
| Privilege separation | kept: `ddns` reads only DDNS state, `logyard` only calls Loki/systemctl, `benchmarks-static` only reads its site, `metrics` the rest; per-unit `ReadOnlyPaths`, `IPAddressAllow`, `RestrictAddressFamilies`, `MemoryDenyWriteExecute` stay as they are | one user must read every JSON file and htpasswd file of every role (group juggling across `ddns`, `metrics`, `logyard`, `benchmarks-static`) and the sandbox is the union of all units' needs |
| Role independence | each role owns its unit and adds only a drop-in; roles deploy independently, through different engines (Ansible and pyinfra on the same host) | a host-level config must be assembled from 4–9 roles on two engines; every role deploy rewrites a shared config and restarts all endpoints of the host |
| Failure isolation | one endpoint's crash/restart loop does not affect others (today's behaviour) | one bug or one bad config takes all endpoints of the host down |
| Rollback | per endpoint (drop-in) | all or nothing per host |
| Memory | Rust ~1.5–3 MiB cgroup per process (goal, section 9) → ≤ 60 MiB fleet-wide; the binary's text pages are shared page cache across all processes of the same binary | ~5 MiB per host → ~20 MiB fleet-wide |
| Saving vs Python (201.7 MiB cgroup) | ≥ 140 MiB | ≥ 180 MiB |

The extra ~40 MiB fleet-wide of the per-unit design does not justify giving
up privilege separation, role independence and failure isolation.

One binary instead of one binary per family: the families share the server
core, auth, JSON and file handling (≥ 70 % of the code); one release, one pin
and one install directory per host. Per-endpoint parameters (bind, port,
path, htpasswd file, realm, error texts) are command-line flags in the
drop-in, as they are today in the Python units; no new config files.

---

## 4. Contract to preserve

### 4.1 Common HTTP behaviour (all modes except `logyard-health` and `static`)

Source: the eight json-file scripts, `metrics_httpd.py.j2`,
`os_apt_maintenance_httpd.py.j2` (citations below are for
`backup_metrics_httpd.py.j2` unless stated; the others are line-for-line the
same apart from the differences in the variant table 4.3).

1. Only `GET` is handled (`do_GET`, l.33). Any other method, including
   `HEAD`, gets **501** (BaseHTTPRequestHandler's "Unsupported method").
2. Path check first, before auth (l.35): the raw request-target must equal
   `--path` exactly (`self.path != cfg["path"]`), so a query string or an
   absolute-form target gives 404. Exception: the tailscale variant compares
   `urlsplit(self.path).path` (`tailscale_metrics_httpd.py.j2` l.24), i.e. it
   ignores query and fragment. Wrong path → **404** with the JSON error body
   of 4.2 (`not_found`, "Endpoint not found"); `metrics_endpoint` instead
   uses `send_error(404, "Not found")` (HTML body, `metrics_httpd.py.j2` l.18).
3. Auth second (l.38–47): `Authorization` must start with `Basic` and a space
   (case sensitive); the token is `header.split()[1]`, base64-decoded, UTF-8
   decoded, split at the first `:`; the password is verified against the
   htpasswd file for that user (`htpasswd -vi <file> <user>` with the
   password on stdin; `metrics_endpoint` also uses stdin, with the historical
   argv password semantics enforced before verification: 255 bytes maximum,
   NUL denied, and CR/LF denied except for suffix bytes beyond bcrypt's byte-72
   boundary when every record of the selected user is bcrypt). Any failure (missing header, malformed,
   unknown user, wrong password, unreadable htpasswd file) → **401**, headers
   `WWW-Authenticate: Basic realm="<realm>"` and `Content-Length: 0`, empty
   body. The htpasswd file is consulted on every request (rotation without a
   restart works).
4. Responses carry `Content-Type: application/json` and a correct
   `Content-Length` (l.97–100); `Server` and `Date` headers exist.
5. HTTP/1.1 with keep-alive (`protocol_version = "HTTP/1.1"`, l.31).
6. Access log on stderr, one line per request: `<client ip> - - [<dd/Mon/YYYY
   HH:MM:SS local>] "<request line>" <status> -` (`log_message`, l.116–120,
   `log_date_time_string`). No credentials in any log line.
7. Bind: `--bind`/`--port`, `SO_REUSEADDR` (`allow_reuse_address`, l.168);
   IPv4 only except the dns variant (IPv6 if `:` in bind,
   `dns_metrics_httpd.py.j2` l.186–190). A bind failure exits non-zero
   (traceback) and systemd restarts after `RestartSec`.

### 4.2 Mode `json-file` (backup, storage, thermal, tailscale, dns, openclaw, ddns, torrent-vpn)

Request flow after 4.1 (`backup_metrics_httpd.py.j2` l.49–101):

1. `os.path.isfile(json_path)` false (missing, directory, broken symlink,
   `stat` denied) → **503** `{"error": true, "error_type":
   "metrics_file_missing", "message": <variant text>}`.
2. `generated_at_epoch = int(st_mtime)` (truncation), `served_at_epoch =
   int(now)`, `age_seconds = served − generated` (may be negative).
3. Read and parse as UTF-8 JSON. Parse error → **502** `error_type
   "invalid_json"`, message `"Invalid JSON in metrics file: <detail>"`;
   `OSError` → **503** `"read_error"`, `"Cannot read metrics file: <detail>"`.
4. `meta` (replace mode, all variants but dns): `data["meta"] =
   {"generated_at": <UTC ISO-8601 with "+00:00", seconds precision, e.g.
   "2026-10-21T10:00:00+00:00">, "generated_at_epoch", "served_at_epoch",
   "age_seconds"}` replacing any `meta` in the file. Merge mode (dns,
   `dns_metrics_httpd.py.j2` l.90–103): if the file's `meta` is an object, the
   four keys are set into it (other keys such as `collector_ipv6_capable`
   stay); otherwise it is replaced by an object with the four keys.
5. **200**, body `json.dumps(data, sort_keys=True)`: keys sorted at every
   level, separators `", "`/`": "`, non-ASCII escaped as `\uXXXX`.

Error bodies are `json.dumps({"error": true, "error_type": …, "message":
…})` (not sorted; key order error, error_type, message), `Content-Type:
application/json`.

### 4.3 Variant table (json-file and the others)

| Variant (unit) | realm | server_version | path match | meta | missing-file `error_type` / message | Python concurrency / timeout |
| --- | --- | --- | --- | --- | --- | --- |
| backup | `backup-metrics` | `backup-metrics-httpd/0.1` | exact | replace | `metrics_file_missing` / "Metrics file not found - timer may not have run yet" | single-threaded, none |
| storage | `storage-metrics` | `storage-metrics-httpd/0.1` | exact | replace | same | single, none |
| thermal | `thermal-metrics` | `thermal-metrics-httpd/0.1` | exact | replace | same | single, none |
| tailscale | `tailscale-metrics` | `tailscale-metrics-httpd/0.1` | **path-only** | replace | same | single, none |
| dns | `dns-metrics` | `dns-metrics-httpd/0.1` | exact | **merge** | same | threaded, 15 s (`dns_metrics_endpoint_request_timeout`), IPv6 |
| openclaw | `openclaw-metrics` | `openclaw-metrics-httpd/0.1` | exact | replace | `metrics_file_missing` / "Metrics file not found - collector timer may not have run yet" | single, none; htpasswd timeout 5 s |
| ddns | `ddns-status` | `ddns-status-httpd/0.1` | exact | replace | `metrics_file_missing` / "Status file not found - updater may not have run yet" | threaded, 10 s |
| torrent-vpn | `torrent-vpn-metrics` | `torrent-vpn-metrics-httpd/0.1` | exact | replace | `metrics_file_missing` / "Metrics file not found - timer may not have run yet" | threaded, 10 s |
| metrics_endpoint (script) | `metrics` | `metrics-httpd/0.1` | exact | — | — | single, none |
| os_apt (apt-state) | `os-apt-maintenance` | `os-apt-maintenance-httpd/0.1` | exact | replace + computed | `state_file_missing` / "Apt maintenance state file not found" | single, none; htpasswd timeout 5 s |

### 4.4 Mode `script` (`metrics_endpoint`, `metrics_httpd.py.j2` l.30–52)

After 4.1: run `--script` (no shell, no arguments, inherited environment,
working directory from the unit, `/usr/local/bin`; stdin is the unit's,
i.e. `/dev/null`, which Rust passes explicitly) with `--script-timeout`
seconds (`subprocess.run(..., capture_output=True, text=True)`). Timeout →
**504** (`send_error(504, "Metrics script timeout")`). Exit ≠ 0, including
death by a signal → **502** (`send_error(502, stderr.strip() or "Metrics
script failed")`; `str.strip()` also strips U+001C–U+001F; 2026-11-24:
always `send_error(502, "Metrics script failed")`, the stripped stderr is
logged instead). Exit 0 →
**200**, body = the script's stdout as text mode reads it: UTF-8 with
universal newlines (`\r\n` and a lone `\r` become `\n`), otherwise
unchanged (no JSON validation), `Content-Type: application/json`; stderr is
ignored. 502 and 504 are `send_error` pages with `Connection: close`. The
script itself (`mail-metrics.sh.j2`) is unchanged and out of scope.

### 4.5 Mode `apt-state` (`os_apt_maintenance_httpd.py.j2`)

After 4.1 and the file steps of 4.2 (with `state_file_missing`, and the
messages "Invalid JSON in state file: …", "Cannot read state file: …"),
l.95–133, with `served`, `age_seconds` as in 4.2 and the two constants
`FRESHNESS_MAX_AGE_SECONDS` and `STATE_MAX_AGE_SECONDS` (template-baked,
l.17–18; flags `--freshness-max-age`, `--state-max-age` in Rust):

- `last_success_age_seconds = max(0, served − v)` iff `v =
  data.get("last_success_epoch")` is a Python `int` — **booleans count**
  (`isinstance(True, int)`), floats and strings do not; else `None`.
- `state_reboot_required = bool(data.get("reboot_required"))` (Python
  truthiness on any JSON value).
- `reboot_state(data, flag_present=os.path.exists("/var/run/reboot-required"),
  running_release=os.uname().release)` (l.22–53): `details =
  {"flag_present"}`; reason `reboot_required_flag` if the flag exists;
  reason `stale_kernel` iff `reboot_required_details` is an object, `"stale_kernel"
  in (persisted.get("reasons") or [])` (Python `in`: list element equality,
  substring for a string, key for an object; a truthy number or `true`
  raises `TypeError`, evaluated before the kernel comparison, D-2) and
  `persisted.get("running_kernel") == running_release` (only an equal
  string matches); then the keys `running_kernel`,
  `running_kernel_version`, `newest_installed_kernel` are copied when present;
  the weekly observation fields `kernel_check` and `kernel_check_error` are
  passed through whenever present, independently of the stale-kernel signal;
  `required = bool(reasons)`, `reasons` list. The flag and `uname` are read
  per request.
- `state_file_fresh = age_seconds <= STATE_MAX`, `last_success_fresh =
  age is not None and age <= FRESHNESS_MAX`, `currently_running = last_status
  == "running"`, `last_run_ok = last_status == "success" or (running and
  fresh)`.
- Output: `data["meta"]` = the four keys of 4.2 plus `state_file_fresh`,
  `state_max_age_seconds`, `state_reboot_required`; `data["reboot_required"]
  = details["required"]`; `data["reboot_required_details"] = details`;
  `data["summary"] = {last_run_ok, currently_running, last_success_fresh,
  last_success_age_seconds, freshness_max_age_seconds, reboot_required,
  overall_ok = last_run_ok and last_success_fresh and state_file_fresh and kernel_check != "error"}`.
- Existing tests that pin this: `tests/test_monitoring_pipeline_repair.py`
  `EndpointRebootStateTests` (6 tests). S2c ported them to
  `modes::apt_state::tests` and replays the script's `reboot_state()` and
  handler answers from `fixtures/apt_state.json` (`tests/apt_state.rs`).

### 4.6 Mode `logyard-health` (`logyard_health_httpd.py.j2`)

Configuration from the environment the unit already sets
(`logyard-health-endpoint.service.j2`): `LOGYARD_HEALTH_BIND` (default
127.0.0.1), `_PORT` (9105), `_PATH` (`/.well-known/logyard`),
`LOGYARD_LOKI_URL` (`http://127.0.0.1:3101`, trailing `/` stripped),
`LOGYARD_HEALTH_SELECTOR`, `LOGYARD_WARNING_WINDOW_SECONDS` (900),
`LOGYARD_CRITICAL_WINDOW_SECONDS` (3600), `LOGYARD_REQUEST_TIMEOUT_SECONDS`
(10, float), `LOGYARD_HEALTH_SYSTEMCTL_TIMEOUT_SECONDS` (5, float),
`LOGYARD_HEALTH_UNITS_B64` (base64 of a JSON list of `{"id","unit"}`) —
l.19–28. Invalid integers abort startup (module-level `int()`).

- Units list (l.33–83, parsed once at startup): strict base64 → else
  rejected `invalid_base64`; JSON → else `invalid_json`; must be a list →
  `not_a_list`; per entry: object (`not_an_object`), `unit` non-empty string
  (`missing_unit`), `id` non-empty string (`missing_id`), no `.` in id
  (`id_contains_dot`), unique (`duplicate_id`). Rejected entries carry the
  fields shown in the source.
- No auth. Path ≠ `PATH` → **404**, `Content-Type: application/json`, body
  `{"error":"not_found"}` (l.236–242). Path = `PATH` → always **200** with
  the payload (l.244–250), HTTP/1.0 semantics (no `protocol_version`).
- Payload per request (l.163–229): `generated_at` (UTC now, seconds,
  `+00:00`), `selector`, `status`; `loki = {ready, ready_status,
  ready_body}` from `GET {LOKI}/ready` (ready iff status 200 and
  `body.strip().lower() == "ready"`; on `HTTPError`/`URLError`/`TimeoutError`
  ready false, status `None`, body = error text); `ingest` with the two
  windows, `*_window_entries` = `float` of `data.result[0].value[1]` of
  `GET {LOKI}/loki/api/v1/query?query=sum(count_over_time(<selector>[<n>s]))`
  (0.0 when the result is empty or malformed), `*_fresh = entries > 0`,
  `error` only on a query exception (warning query first; an exception skips
  the critical query); `units = {id: {unit, exists, load_state,
  active_state, sub_state, result, error}}` from `systemctl show -p LoadState
  -p ActiveState -p SubState -p Result -- <unit>` per unit with the systemctl
  timeout (unknown-shape entry with `exists: null` and `error` on failure or
  non-zero exit; `exists = load_state not in ("", "not-found")`);
  `units_rejected` only when non-empty. `status = critical` if not ready or
  ingest error or critical entries ≤ 0, else `warning` if warning entries ≤ 0,
  else `ok`. Floats serialise as floats (`12.0`; `NaN`, `Infinity`,
  `-Infinity` as `json.dumps` writes them; `NaN` compares false both
  ways, so a `NaN` count is not ≤ 0 and not > 0).
- Details the port keeps (S2d, pinned by `fixtures/logyard_health.json`):
  `ready_status` is set only for a 2xx answer; any other status is
  `urlopen`'s `HTTPError`, `ready_body` = `HTTP Error <code>: <reason>`
  with the reason phrase Loki sent (a 3xx without a followable `Location`
  too). The count is Python's `float()` of `result[0]["value"][1]` with
  Python's indexing: a `str` value gives its second character (`"12"` →
  2.0), a JSON int goes through `float(int)` (`-0` → 0.0), `true`/`false`
  → 1.0/0.0, a string accepts surrounding white space, a sign, `_` between
  digits, `nan`/`inf`/`infinity` in any case and overflows to `inf`; any
  other shape counts 0.0. `systemctl` is looked up on `PATH` with the
  inherited environment; its output is read as `text=True` does (strict
  UTF-8, universal newlines), parsed with `str.splitlines()` and
  `split("=", 1)` (a later duplicate key wins); a non-zero exit gives
  `error` = stripped stderr, else stripped stdout, else `systemctl show
  failed (<returncode>)` (a signal is a negative return code); the
  timeout gives `Command '[…]' timed out after <seconds> seconds`, a spawn
  failure the `OSError` text. Units are queried one after the other, after
  the Loki requests, as in Python.
- **No access log** (`log_message` returns, l.252) — important because Logyard
  ingests this host's journal.
- Threaded server (`ThreadingHTTPServer`).

### 4.7 Mode `static` (`static-site-httpd.py.j2`)

`SimpleHTTPRequestHandler` with `directory=<site root>`, bind/port baked into
the template (127.0.0.1:10061 for `benchmarks-static`), threaded, `timeout =
10`, HTTP/1.0. GET and HEAD; other methods 501. Files served with a guessed
`Content-Type`, `Content-Length`, `Last-Modified`, conditional
`If-Modified-Since` → 304; a directory without trailing `/` → 301 redirect;
a directory with `index.html`/`index.htm` → that file; a directory without
index → 404 (`list_directory` overridden: "Directory listing is disabled");
`..` cannot escape the root. Every response, including errors and redirects,
carries `Cache-Control: no-cache`, `Referrer-Policy: no-referrer`,
`X-Content-Type-Options: nosniff`, `X-Frame-Options: SAMEORIGIN`
(`end_headers` override). Access log to **stdout**: `<client> - <message>`.
Python evaluates only `If-Modified-Since` (and not when `If-None-Match` is
present), ignores `If-Match`, `If-Unmodified-Since` and `Range`, sends no
`ETag`, and its 301 and 304 carry no `Last-Modified`; the 301 has
`Content-Length: 0` and `Location` = the path + `/` and the query
(`urlunsplit`). The deployed site (`benchmarks-static`, staging) has
exactly three files at the root (`static_site_restrict_to_required_files`:
`index.html`, `report.md`, `snapshot.json`, 0.4–0.7 MB each).
Pinned by `tests/test_static_site_deploy.py`
(`test_rendered_server_serves_files_without_listing_or_writes`,
`test_server_binds_loopback_and_disables_directory_listing`).

### 4.8 Process, systemd, files

- Units, users, groups, `Type`, `Restart`/`RestartSec`, hardening,
  `IPAddressDeny/Allow`, `ReadOnlyPaths`, `Environment=` lines, `TasksMax`,
  `MemoryMax` are unchanged; the Rust binary must run under each of them
  (notably `MemoryDenyWriteExecute=true` and `RestrictAddressFamilies=AF_UNIX
  AF_INET` of the static unit, `ProtectSystem=strict` in every unit except
  `logyard-health-endpoint`, whose unit sets no hardening at all — only its
  user, group and `Environment=` lines; corrected in S5c from the code).
- Files read: JSON file, htpasswd file, `/var/run/reboot-required`, `uname`
  (apt-state), the site root (static). Nothing is written, no temp files.
- Exit codes: 0 after SIGTERM/SIGINT (graceful: stop accepting, finish
  in-flight requests for up to 5 s); 2 for usage/configuration errors
  (Python argparse: 2); 1 for runtime errors such as a failed bind (Python:
  1 with a traceback). systemd's restart behaviour is therefore unchanged.
- JSON files, htpasswd files, permissions, writers, timers: unchanged.

### 4.9 Command line (Rust)

```text
metrics-httpd --version                       # "metrics-httpd <version> (<commit>)"
metrics-httpd json-file --bind A --port N --path P --json-path F --htpasswd-file H
    --realm R --server-name S [--meta replace|merge] [--path-match exact|path-only]
    [--missing-message TEXT] [--request-timeout SECS] [--check-config]
metrics-httpd script    --bind A --port N --path P --script X --script-timeout SECS
    --htpasswd-file H --realm R --server-name S [--request-timeout SECS] [--check-config]
metrics-httpd apt-state --bind A --port N --path P --json-path F --htpasswd-file H
    --freshness-max-age SECS --state-max-age SECS [--reboot-flag PATH]
    --realm R --server-name S [--request-timeout SECS] [--check-config]
metrics-httpd logyard-health [--check-config]  # LOGYARD_* environment as 4.6
metrics-httpd static --bind A --port N --root DIR [--check-config]
```

Defaults: `--meta replace`, `--path-match exact`, `--missing-message` the
backup text, `--request-timeout 10`, `--reboot-flag /var/run/reboot-required`.
`--bind` takes an IP literal (every role binds `tailscale_ip`, a LAN or a
loopback address; a host name is a usage error, exit 2); `--port 0` binds a
free port (tests; the startup line names the address). `--request-timeout`
and `--script-timeout` take seconds with fractions, more than 0 and at most
86400. `--path` starts with `/`; `--realm` and `--server-name` are printable
ASCII without `"` and `\`. logyard-health reads the environment like the
Python module, with Python's `int()`/`float()` spelling rules (white space
as they strip it — ASCII and non-ASCII `str.isspace()`, not U+001C–U+001F,
which they refuse —, sign, `_` between digits); an invalid number, a port outside 0–65535, a
non-IP `LOGYARD_HEALTH_BIND` or a timeout that is not a finite positive
number is a configuration error (exit 2; Python: a traceback at import or a
failure per request).
`--check-config` validates everything the process would need (flags, bind
address syntax, htpasswd file readable and valid as `htpasswd` reads it, at
least one entry and only `$2y$`/`$2a$` bcrypt entries (D-6), JSON file's
directory or script an executable file (`access(X_OK)` as the running
user), site root a directory, Loki URL `http://` and a valid URI whose explicit port, if any, is a
number in 0–65535 (Python's `http.client` refuses `:abc` and `:99999`;
`http::Uri` would read them as no port, i.e. port 80), units
list: every entry Python would put under `units_rejected` is a problem,
one line each, `LOGYARD_HEALTH_UNITS_B64: entry rejected (<reason>) …`)
**without binding**, prints a one-line summary to stdout (never a hash or
password; problems go to stderr, one line each) and exits 0 or 2. At normal startup the binary is as
lenient as Python: an unreadable htpasswd file or missing JSON file is a
per-request 401/503, not a startup failure.

---

## 5. Non-goals and allowed differences

### 5.1 Non-goals

- The JSON writers (exporters/collectors run by timers, `ddns-update`,
  `os-apt-maintenance` itself, `mail-metrics.sh`): short-lived oneshots, not
  long-running processes; they stay Python/shell.
- `software-live-endpoint` (parallel stream).
- Changing ports, paths, realms, users, units, timers, IP allow lists, nyxmon
  checks, graphyard specs or credentials. No change to `graphyard_vector` or
  ingest tokens (the Atlas step is open).
- htpasswd generation in the roles (`htpasswd -niB`/`-viB` from
  `apache2-utils` stays; the roles still need the package).
- Consolidating endpoints into fewer processes (section 3).
- macOS hosts; musl builds.
- Moving `mailgun_relay_deploy`/`nyxmon_deploy` onto the shared install helper.
- New features (Prometheus format, TLS, more auth schemes).

### 5.2 Allowed differences (exhaustive; each needs a fixture or test that pins the Rust side)

- **D-1 Concurrency and timeouts.** Rust serves connections concurrently in
  every mode (Python is single-threaded in seven variants, so one idle
  keep-alive client blocks the endpoint today; 2026-11-24: history, the
  scripts ops-deploy installs serve each connection in its own thread, at
  most 32 at once, with a read timeout and a header deadline). Header-read and keep-alive
  idle timeout = `--request-timeout` (10 s; dns 15 s via the flag; static
  10 s); at most 64 concurrent connections per process (more wait in the
  accept queue). In script mode concurrent requests therefore run the script
  concurrently (Python runs one at a time; 2026-11-24: history as well, the
  installed endpoint runs the script in each connection's thread).
- **D-2 Python crash paths get answers.** Where Python raises inside the
  handler and drops the connection without a response, Rust answers:
  top-level JSON not an object (json-file, apt-state) → 502 `invalid_json`;
  apt-state type errors (e.g. `reasons` a number) and a state file mtime
  outside the years 1–9999 (`datetime.fromtimestamp` raises) → 500
  `{"error": true, "error_type": "internal_error", …}`; script stdout not UTF-8 → passed
  through with 200 (newlines translated as in 4.4); script stderr not UTF-8
  (exit ≠ 0) → 502 with the text decoded lossily; a script stderr text
  outside latin-1 (Python: `UnicodeEncodeError` writing it into the status
  line) → 502 (2026-11-24: the text is logged, not sent; stderr outside
  latin-1 is no difference any more, stderr that is not UTF-8 still crashes
  Python's decoding and stays D-2); a script that cannot be started (missing, not executable;
  Python: `OSError` from `subprocess.run`) → 502 `send_error` "Cannot run
  metrics script"; static: a `%00` in the target (Python: `ValueError`
  from `open()`) → Python's 404 page;
  logyard-health: a Loki answer that is not UTF-8
  (`UnicodeDecodeError`), a query body or `data` that is not an object
  (`AttributeError`), a sample int too large for a float (`OverflowError`)
  or a disconnect before the status line (`RemoteDisconnected`) → the
  caught-error path of the same `try` (ready false with `ready_status`
  null / ingest `error`) with the error text; `systemctl` output that is
  not UTF-8 or a unit name with a NUL (`UnicodeDecodeError`, `ValueError`)
  → the unit's unknown-shape entry with `error`; a units list with an int
  longer than 4300 digits (Python: `ValueError` at import, the unit does
  not start) → rejected `invalid_json`. The fixture's oracle for these is
  the script with its `except` clauses catching every exception;
  openclaw/os_apt htpasswd timeout → not applicable (in-process
  verification).
- **D-3 Texts.** Status codes, `error_type` values and JSON keys are equal;
  `message` texts after the fixed prefixes (parser error details, OS error
  details), HTML bodies of `send_error`, reason phrases and the 501 body may
  differ. `metrics_endpoint` 502: Python puts the script's stderr into the
  status line's reason phrase (a newline in it breaks Python's response);
  Rust uses the standard reason phrase and puts the stderr text (stripped
  as Python strips it, cut to ≤ 1 KiB at a character boundary, control
  characters replaced by spaces) into the page's message, as Python does
  for a short single-line text (2026-11-24: neither side sends the stderr
  text any more; both answer "Metrics script failed", so multi-line and long
  stderr are no differences). logyard-health: exception texts in
  `loki.ready_body` (when `ready_status` is null), `ingest.error`, a unit's
  `error` that comes from an exception (timeout, spawn or decode failure)
  and `units_rejected[].detail` may differ (`fixtures/logyard_health.json`
  names the fields per case); `HTTP Error <code>: <reason>` and the texts
  taken from `systemctl`'s output are equal.
- **D-4 JSON input strictness.** Python accepts `NaN`, `Infinity`,
  `-Infinity`, lone surrogates, float literals that overflow to
  infinity (`1e400`, which Python then serves as `Infinity`) and nesting
  deeper than 127 levels (`serde_json`'s recursion limit; Python's is its
  interpreter recursion limit) and an object key spelled
  `$serde_json::private::Number` (`serde_json`'s internal number marker
  under `arbitrary_precision`, which would turn the object into a number);
  Rust rejects all of them → 502 `invalid_json` (`fixtures/pyjson.json`,
  cases `d4-*`). An overflowing float that a later duplicate key replaces
  is accepted, as by Python. A file that is not
  valid UTF-8 crashes the Python handler (`UnicodeDecodeError` is not
  caught); Rust answers 502 `invalid_json` (D-2). No live file contains any
  of them (1.1); 5.3 lists every writer and whether it can emit them
  (`json.dumps(..., allow_nan=True)` default). json-file pins each refusal
  per variant (`fixtures/json_file.json`, cases `nan`, `infinity`,
  `overflow`, `lone-surrogate`, `depth-128`, `reserved-key`). The same
  refusals apply to logyard-health's `LOGYARD_HEALTH_UNITS_B64` (the whole
  list is rejected `invalid_json`; Python, e.g., skips a `NaN` element as
  `not_an_object` and monitors the rest) and to Loki query answers (ingest
  `error`); the units list comes from the role's `to_json`, Loki writes
  sample values as strings.
- **D-5 JSON output bytes: none.** Rust reproduces sorted keys, Python
  separators and `\uXXXX` escaping, and Python's number round trip
  (`json.loads` then `json.dumps`): a number lexeme without `.`, `e`, `E`
  is a Python `int` and is written verbatim, at any size (`serde_json`
  `arbitrary_precision` keeps the lexeme), except `-0`, which Python
  writes as `0`; an int lexeme longer than 4300 digits (CPython's
  `int_max_str_digits` default, a `ValueError` in Python, also for a value
  a later duplicate key replaces) → 502 `invalid_json` in Rust; every other
  lexeme is a Python `float`: parsed to the nearest `f64` and written with
  Python's `float.__repr__` rules. Digits: CPython's `repr` (David Gay
  `dtoa` mode 0) takes the shortest digit string that round-trips and,
  among equally short ones, the one closest to the exact binary value
  (exact ties: round half to even). Rust's shortest `{:e}` has the right
  length but may pick the other candidate (`181703637716804.125`: Rust
  `1.8170363771680413e14`, Python `181703637716804.12`). So the formatter
  takes the digit count `n` from Rust's shortest `{:e}`, then formats the
  exact value correctly rounded to `n` significant digits
  (`format!("{:.*e}", n - 1, x)`, exact with round half to even) and uses
  that string if it parses back to the same `f64`, else Rust's shortest.
  S1 pins it with a differential test against CPython 3.12 and 3.13:
  `fixtures/generate.py` writes `repr()` of ≥ 100 000 seeded random finite
  `f64` bit patterns plus the cases of this item, and the Rust test
  requires identical strings. Layout: fixed-point with at least one
  fractional digit when the decimal exponent is in −4 ≤ e < 16, else as
  `<d>[.<ddd>]e<sign><at least two digits>` (`1e2` → `100.0`, `1.00` →
  `1.0`, `9007199254740993.0` → `9007199254740992.0`, `1e16` → `1e+16`,
  `0.0001` → `0.0001`, `0.00001` → `1e-05`, `-0.0` → `-0.0`,
  `181703637716804.125` → `181703637716804.12`). The same
  formatter writes computed floats (logyard counts). The int/float split
  also drives the apt-state type checks (`isinstance(v, int)`: `1e9` and
  `5.0` are floats there, as in Python); integers used in apt-state
  arithmetic are exact (i128; a lexeme outside i128 there, or a
  difference `served − last_success_epoch` outside i128 → 500
  `internal_error`, D-2 style, never a wrong number). S1 has a fixture
  with exactly these cases; the parity harness compares bytes for every
  200 response and parsed JSON plus the D-3 rules for errors.
- **D-6 Auth.** In-process bcrypt verification (no subprocess; fixes the
  historical password-in-argv exposure of `metrics_endpoint`), with the rules
  of the `htpasswd` binary pinned by `fixtures/auth.json` (generated with
  the real binary): file parsing (leading whitespace, comments, blank lines,
  a line without `:` invalidates the file, every entry of the user must
  verify), the password rules of `-vi` (json-file, apt-state: at most 255
  bytes, one trailing `\n`/`\r\n` removed, cut at NUL) and of `-vb`
  (the script mode's retained legacy semantic contract: at most 255 bytes,
  verbatim, NUL refused). The Python script wrapper now uses `-vi` with an
  algorithm-aware input gate: NUL returns 401 instead of raising; CR/LF is
  rejected except beyond byte 72 when all records for that user are `$2y$` or
  `$2a$`. APR/SHA and other schemes get no suffix exception. The `vb` fixture
  key and existing Rust `PasswordSource::Argv` remain; all 68 Rust decisions
  are unchanged and only two Python NUL crash classifications become denied.
  Only `$2y$` and `$2a$` hashes (all live files are `$2y$`; APR's
  `htpasswd` refuses `$2b$`, so Rust does too); a `$2a$` hash with a
  non-ASCII password is refused (APR's `$2a$` safety measure may differ from
  the `bcrypt` crate); other schemes (MD5 `$apr1$`, `{SHA}`, crypt, `$2x$`)
  → 401 and `--check-config` fails, so a role never switches to Rust with
  such a file. Base64 decoding is strict (standard alphabet, canonical
  padding, as `binascii.a2b_base64(..., strict_mode=True)`; Python's default
  silently drops non-alphabet characters and excess padding). Every
  difference is a refusal where Python accepts, never the reverse (checked
  by `tests/test_metrics_httpd_fixtures.py`). The file is re-read per
  request (keeps rotation without restart).
- **D-7 Headers/protocol.** `Server: <server-name> metrics-httpd/<version>`
  instead of `<server-name> Python/3.x`; logyard-health and static answer
  HTTP/1.1 with `Content-Length` and keep-alive (Python: HTTP/1.0, the
  logyard 404 without `Content-Length`).
- **D-8 Script timeout** kills the script's whole process group (Python
  kills only the direct child and can then hang on a grandchild holding the
  pipe). The script runs in its own process group (`setpgid`); the group is
  also killed when the request is abandoned at shutdown (SIGTERM after the
  5 s grace). A script that exits normally is not touched: a background job
  that closed its pipes keeps running, as with Python.
- **D-9 Logs.** The access line format of 4.1.6 is kept; Python's extra
  `code 404, message …` lines of `send_error` are not reproduced; Rust adds
  one line at startup (mode, bind, version) and one error line per 5xx
  answer with its cause (json-file: `metrics-httpd: json-file <json path>:
  <status> <error_type>: <cause>`; never a credential or file content).
  logyard-health stays silent per request; static logs to stdout.
- **D-10 Bind.** IPv6 bind addresses work in every mode (Python: dns only).
- **D-11 Static.** Behaviour comes from `tower-http`'s `ServeDir`; the mode
  keeps Python's answers around it where that is a header or status
  mapping (GET/HEAD only, leading `//` collapsed, non-origin-form target
  404, `If-Match`/`If-Unmodified-Since` ignored, `If-None-Match` disabling
  `If-Modified-Since`, no `ETag`, Python's 301 with its `Location` instead
  of `ServeDir`'s 307, Python's 404 page, no `Last-Modified` on 304). The
  remaining differences, pinned by `fixtures/static.json` (S2e): MIME types
  from `mime_guess` (Python: `mimetypes` + the host's `/etc/mime.types`;
  equal for every extension of the sample tree and of the real site);
  `Range` honoured (one range → 206 with `Content-Range`, an unsatisfiable
  or malformed one → 416; several ranges → the whole file as from Python)
  and `Accept-Ranges: bytes` on 200; a directory with only `index.htm` →
  404 (Python serves it); `..` or `%2e%2e` segments → 404 (Python resolves
  them lexically inside the root); an `If-Modified-Since` that is not an
  HTTP date (e.g. a numeric zone `+0000`) is ignored (200; Python: 304).
  Real site: `parity/static_site.py` against the deployed Python server
  (staging, CPython 3.13.5, 2026-10-21) found identical status, body,
  `Content-Type`, `Content-Length`, `Last-Modified` and `end_headers`
  headers for every published file, `/` and the conditional GETs
  (`fixtures/static_real_site.json` records the files and their types;
  `tests/fixtures.rs` checks the Rust types against it), so S9e stays.
- **D-12 Size limits.** JSON files larger than 64 MiB → 502 `invalid_json`
  (Python: unbounded; live ≤ 24 KB); script stdout capped at 64 MiB → 502
  "Metrics script output too large" and the process group is killed; of the
  script's stderr the first 64 KiB are kept for the 502 message (2026-11-24:
  for the error line of the log), the rest
  is read and discarded; Loki answers larger than 64 MiB → the caught-error
  path of logyard-health (Python: unbounded); request headers capped by
  hyper's defaults.
- **D-13 Loki query encoding.** The query string is
  `application/x-www-form-urlencoded` by `form_urlencoded` (Python
  `urlencode`/`quote_plus`): `*` and `~` may be encoded differently; Loki
  decodes both the same. Redirects from Loki are not followed (Python's
  `urlopen` follows them; Loki's endpoints do not redirect). Only `http://`
  Loki URLs (live: `http://127.0.0.1:3101`); `https` fails `--check-config`.
  A redirect answer is `HTTP Error 3xx: <reason>` (fixture case
  `ready-redirect`). The request timeout covers the whole exchange
  (connect, headers, body); Python's applies to each socket operation. No
  proxy is taken from the environment (`urlopen` would honour
  `http_proxy`; the unit sets none). A sample value spelled with non-ASCII
  decimal digits, which Python's `float()` reads, counts 0.0. A Loki URL
  with an invalid explicit port (Python: an uncaught `InvalidURL` or
  `OverflowError` per request) is the caught-error path at runtime and
  fails `--check-config`.
- **D-14 Request parsing.** hyper drops a `#fragment` from the
  request-target before the handler sees it (a fragment is not valid in a
  request, RFC 9112), so `<path>#x` matches in exact mode where Python
  answers 404 (`fixtures/http_common.json`, case `fragment`), and the
  access line shows the target without it. Requests hyper refuses
  (malformed request line or headers, oversized headers, the header-read
  timeout) get hyper's 400/431 or a closed connection without an access
  line (Python: its own 400 with a log line). Clients never send either.

### 5.3 Writer audit for D-4 (S2a)

Who writes the files the json-file and apt-state modes serve, and whether a
writer can produce what Rust refuses (D-4: `NaN`, `Infinity`, `-Infinity`,
overflowing floats, lone surrogates, nesting deeper than 127, the
`$serde_json::private::Number` key; D-5: ints over 4300 digits; D-2: a file
that is not UTF-8). Every writer is Python and serialises with
`json.dumps`/`json.dump` defaults (`allow_nan=True`, `ensure_ascii=True`),
so a non-finite float is written as `NaN`/`Infinity` and a lone surrogate
in a `str` as `\udXXX`; the output is always ASCII (never invalid UTF-8),
no writer nests deeper than six levels, writes ints anywhere near 4300
digits or uses the `$serde_json::…` key. Sources at ops-library and
ops-control `origin/main` of 2026-10-21; thermal on macmini is rendered by
ops-deploy from the same template.

| Endpoint (file) | Writer (unit) | Non-finite floats | Lone surrogates | Verdict |
| --- | --- | --- | --- | --- |
| backup | `backup_metrics_endpoint/templates/backup_metrics_exporter.py.j2` + `files/backup_metrics_usb_health.py` (`backup-metrics-collector`, `print(json.dumps(...))` > tmp, `mv`) | `max_age_hours` of `backup_metrics_endpoint_file_backups` items goes through `float()` (`_parse_max_age_hours`): an inventory value `"nan"`, `"inf"` or YAML `.nan`/`.inf` is written as `NaN`/`Infinity`; other floats are ratios and rounded ages of finite ints | `latest_file` (and `stat_failed`/`glob_failed` errors) are file names from `Path.glob`; a non-UTF-8 name under a file-backup path becomes surrogate escapes | can, only through inventory or file names |
| storage | `nyxmon_storage_exporter/templates/nyxmon-storage-metrics.py.j2` (`storage-metrics-collector`, stdout > tmp, `mv`) | sizes and percents are regex-checked digits; `temp_c` from `nvme smart-log` JSON (`json.loads` accepts `NaN`, nvme-cli prints integers) | Time Machine bundle paths from `os.scandir` (Samba stores UTF-8 names) | in principle only (nvme-cli, non-UTF-8 bundle names) |
| thermal | `thermal_metrics_exporter/templates/thermal-metrics-exporter.py.j2` (`thermal-metrics-collector`, stdout > tmp, `mv`) | yes: `_normalize_numeric` runs `float()` on sysfs text and ipmitool readings and passes `sensors -j` numbers through (`json.loads`), and `float("nan")`/`float("inf")` succeed; `scale` from the inventory likewise. Today hwmon gives integers and ipmitool `na` (mapped to an error entry) | no (sysfs paths from inventory globs) | can, if a sensor reports `nan`/`inf` text |
| tailscale | `tailscale_metrics_endpoint/templates/tailscale_metrics_exporter.py.j2` (`tailscale-metrics-collector`, stdout > tmp, `mv`) | no (`tailscale status --json` from Go's `encoding/json`, which has no `NaN`; computed floats from finite ints) | no (Go replaces invalid UTF-8 with U+FFFD) | cannot |
| dns | `dns_metrics_endpoint/templates/dns_metrics_collector.py.j2` (`dns-metrics-collector`, stdout > tmp, `mv`) | no (int milliseconds, `round(monotonic, 3)`) | no (`dig` output decoded strictly) | cannot |
| openclaw | `openclaw_deploy/templates/openclaw-metrics-collector.py.j2` (`openclaw-metrics-collector`, `json.dump` to tmp, `os.replace`) | no float arithmetic; values copied from `openclaw … --json` (Node's `JSON.stringify` writes non-finite numbers as `null`) and the handlers' state files | yes in principle: Node escapes a lone surrogate in a string as `\udXXX` (ES2019), `json.loads` keeps it and the collector re-emits it | in principle only (strings from OpenClaw) |
| ddns | `dns_deploy/files/ddns_update.py` (`ddns-update`, `json.dump(indent=2)` to tmp, `os.replace`) | no (int epochs and counters) | no (provider and DNS answers are strings from JSON APIs and `dig`-style lookups; the previous status is its own output) | cannot in practice |
| torrent-vpn | ops-control `roles/torrent_vpn_metrics_endpoint/templates/torrent-vpn-metrics-collect.py.j2` (`torrent-vpn-metrics-collector`, stdout > tmp, `mv`) | no (gluetun's HTTP API and `docker inspect` are Go JSON) | no | cannot |
| os_apt (apt-state) | `os_apt_maintenance/templates/os_apt_maintenance.py.j2` (`os-apt-maintenance`, `json.dump(indent=2)` to tmp, rename) | no (`round(monotonic, 3)`, int epochs) | no (`apt-get`/`dpkg` output decoded strictly; the previous state is its own output) | cannot |

Result: no writer emits these values today (consistent with 1.1); backup,
thermal, storage and openclaw can in principle, through inventory values,
sensor text, file names or upstream strings. With Rust such a file is a 502
`invalid_json` (and the D-9 line names the cause) where Python served a 200
whose body is not strict JSON (`NaN`, `Infinity` are not JSON; a lone
surrogate escape is refused by strict parsers). Making those writers
refuse or replace such values (`allow_nan=False`, `math.isfinite`,
`errors="replace"`) is writer work outside this plan (5.1); the shadow run
(S7) reports any 502 the live files cause.

---

## 6. Crate design

```text
rust/metrics-httpd/
  Cargo.toml  build.rs                 # build.rs: commit for --version (as mailgun-relay)
  src/main.rs                          # mode dispatch, --version, --check-config, runtime, exit codes
  src/lib.rs                           # the modules below, shared by the binary and the fixture replay
  src/cli.rs                           # the clap definitions of 4.9 (parsed in process by tests/fixtures.rs)
  src/server.rs                        # hyper http1 server: bind, timeouts, conn limit, SIGTERM, access log, 501/404/401 helpers
  src/auth.rs                          # Basic header parsing, htpasswd parsing, bcrypt verify
  src/pyjson.rs                        # PyCompat serde_json Formatter (sorted keys via BTreeMap, ", "/": ", ensure_ascii), py truthiness, `in`, isinstance-int
  src/meta.rs                          # file stat/read, mtime/served/age, ISO formatting, meta replace/merge
  src/modes/mod.rs                     # shared flags, the 4.1 gate, the Mode trait, --check-config problems
  src/modes/{json_file,script,apt_state,logyard_health,static_site}.rs  # static_site: tower-http ServeDir
  src/clock.rs                         # injectable clock for tests
  tests/fixtures.rs, tests/apt_state.rs, tests/logyard_health.rs, tests/binary.rs   # fixture replay (in process, real sockets; apt_state and logyard_health families in their own files), process e2e
  fixtures/generate.py                 # Python oracle (8.2)
  fixtures/{pyjson,meta,auth,http_common,script,apt_state,json_file,logyard_health}.json, fixtures/float_repr/part-*.txt
  fixtures/{static,static_real_site}.json   # S2e
  fixtures/fake-bin/systemctl          # test-only `systemctl show` with canned answers per unit name
  fixtures/htpasswd, htpasswd-mixed, htpasswd-invalid   # committed test-only files (bcrypt cost 4)
  parity/run_parity.py, parity/shadow_compare.py, parity/test_shadow_compare.py
  parity/static_site.py                # S2e: static mode against a Python server on a site directory
  TESTMAP.md
```

Runtime: tokio `current_thread` runtime; blocking work (bcrypt, file reads
are small and may stay async via `tokio::fs`, subprocesses via
`tokio::process`) on the blocking pool limited to 4 threads.

| Need | Crate | Why |
| --- | --- | --- |
| HTTP server | `hyper` 1 (`server`, `http1`) + `hyper-util` (`tokio`, `server`) + `http-body-util` | one route per process, raw request-target access for the exact path match, `header_read_timeout`; no router needed |
| runtime | `tokio` (`rt`, `net`, `time`, `signal`, `process`, `fs`, `io-util`, `macros`) | |
| HTTP client (Loki) | `hyper` (`client`) + `hyper-util` `client-legacy` (http only, no idle connections kept) | already in the tree; no TLS needed (D-13) |
| static files | `tower-http` (`fs`; `ServeDir::try_call`, so no `tower`) | maintained file serving with conditional requests and path sanitising (D-11); the file is streamed, so the response body of every mode is a boxed body (`server::ResponseBody`) |
| JSON | `serde_json` (`arbitrary_precision`; default `BTreeMap` map = sorted keys) with a custom `Formatter` | D-5 |
| bcrypt | `bcrypt` (verify only) | D-6 |
| base64 | `base64` | |
| URL query encoding | `form_urlencoded` | D-13 |
| CLI | `clap` 4 (derive, minimal features) | as the precedents |
| time | `jiff` (`std`, `tz-system`, `tzdb-zoneinfo`; replaced `chrono`, RUSTSEC-2026-0543) | UTC ISO strings (civil arithmetic, so the years 1–9999 fit), local time for the access log |
| uname, process-group kill, `access(X_OK)` | `rustix` (`fs` from S1; `system` from S2c; `process` in S2b) | `os.uname().release` equivalent; D-8; `--check-config` of the script |
| JSON serialisation trait | `serde` (no derive) | the `Formatter` writes `serde_json::Value`s |
| tests | `tempfile`, `httparse` (reading raw responses in the fixture replay) | |

No hand-rolled HTTP, base64, bcrypt or JSON parsing.

---

## 7. Role and service switch design

### 7.1 Variables

Fleet level (ops-control `inventories/prod/group_vars/all.yml`, so one pin
covers all roles and both engines):

```yaml
metrics_httpd_impl: python            # python | rust; fleet default
metrics_httpd_rust_version: ""        # e.g. "0.1.0"
metrics_httpd_rust_sha256: ""         # sha256 of the release archive
```

Per role, in role defaults (overridable per host for canaries), e.g.
`backup_metrics_endpoint_impl: "{{ metrics_httpd_impl | default('python') }}"`,
likewise `storage_metrics_endpoint_impl`, `thermal_metrics_endpoint_impl`,
`tailscale_metrics_endpoint_impl`, `dns_metrics_endpoint_impl`,
`metrics_endpoint_impl`, `os_apt_maintenance_endpoint_impl`,
`dns_ddns_status_endpoint_impl`, `openclaw_metrics_endpoint_impl`,
`logyard_health_impl`, `static_site_impl`, and in ops-control
`torrent_vpn_metrics_endpoint_impl`.

### 7.2 Internal helper role `metrics_httpd_switch` (ops-library, S5a)

Implemented in S5a: `roles/metrics_httpd_switch/` (its README is the
reference for every input), with the argv, sandbox and probe-coverage checks
as plain functions in `plugins/filter/metrics_httpd.py`. Used by each
consumer role with `include_role` (`tasks_from`); the consumer sets the
inputs once (S5a: as `vars:` of its deploy block; S5b: of the block that
deploys the endpoint — `os_apt_maintenance`'s whole deploy block with
`when: os_apt_maintenance_endpoint_enabled` on both includes, the
`DDNS | Status endpoint` block of `dns_deploy` `tasks/ddns.yml`, which runs
under `--tags ddns`, and the deploy block of `openclaw_deploy`
`tasks/metrics.yml`):

- `select.yml` (after the unit file and the files `--check-config` reads,
  before the role's "enable and start" task; `os_apt_maintenance`: after
  the state file is initialised, because the unit's and the check's
  `ReadOnlyPaths=` name the file itself). Inputs: `impl`,
  `service_name` (= consumer for the pin), `argv` (list after the binary,
  e.g. `["json-file", "--bind", …]`), `validate_user`, `validate_group`
  (the unit's `User=`/`Group=`), `unit_sandbox` (the `systemd-run --property`
  list mirroring the rest of the unit's sandbox: `NoNewPrivileges`,
  `ProtectSystem=strict`, `ProtectHome`, `PrivateTmp`, `ReadOnlyPaths`;
  S5c: `static_site_deploy` passes every `[Service]` line of its unit except
  `Type`, `User`, `Group`, `ExecStart`, `Restart`, `RestartSec` (the full
  hardening, `UMask`, `TasksMax`, `MemoryMax`), `logyard_deploy` exactly the
  `Environment=` lines of its rendered unit, read with a controller-side
  `template` lookup so their quoting is the unit's own), `notify` (the
  caller's `reload systemd` and restart handlers); `version`, `sha256`, `local_archive` default to the
  fleet variables of 7.1. Steps:
  1. assert `impl in ['python', 'rust']`; for `rust` a version with a 64-hex
     sha256 (or a local archive); every `argv` element is a non-empty string
     or integer without `%` (systemd specifier), `$` (environment
     expansion), `"`, `\` or a control character (newline, tab, …),
     `argv[0]` is a mode and `--check-config` is not in it (the role appends
     it); the service name is a pin consumer name. Only `impl`, the
     service name and `notify` are asserted for `python`; a problem with an
     input only the Rust path uses (argv, sandbox, user, group, install
     root, release) stops `rust` but only warns for `python` and skips the
     check of step 4, so a broken input never blocks the switch back;
  2. `impl == python`: remove the drop-in first (as mailgun-relay), so the
     switch back never waits on a Rust download or check;
  3. when a version is set (independent of `impl`, so the binary can be
     installed ahead of the switch): F3 `rust_release_binary` `install`
     (`name: metrics-httpd`, `fail_hard: impl == 'rust'`);
  4. if installed (and the install did not fail): run `<versioned binary>
     <argv> --check-config` through `systemd-run --wait --pipe --collect
     --quiet` as `validate_user`/`validate_group` with `unit_sandbox` (as
     mailgun-relay's `--check-config` task); failure stops the play for
     `rust` (nothing switched), warns (ignored failed task) and continues for
     `python`;
  5. `impl == rust`: template
     `/etc/systemd/system/<service>.service.d/metrics-httpd-impl.conf`
     (root 0644, directory 0755):

     ```ini
     # Managed by ops-library metrics_httpd_switch: selects the Rust metrics-httpd.
     # Remove this file (daemon-reload, restart) to fall back to Python.
     [Service]
     ExecStart=
     ExecStart=/opt/metrics-httpd/<version>/metrics-httpd <argv, systemd-quoted>
     ```

     systemd quoting: a word with a space, `'` or `;` is written in double
     quotes, every other word as it is (with the characters of step 1 refused,
     systemd's word splitting gives back exactly `argv`). The template takes
     two variables, `metrics_httpd_impl_binary` and `metrics_httpd_impl_argv`
     (strings), and uses no Ansible filter, so ops-deploy renders it
     byte-identically with plain Jinja2 (7.4).

     A change (also the removal of step 2) notifies `reload systemd` and the
     unit's restart handler. The role's base unit template and its Python
     script stay untouched, so a deploy with `impl: python` renders exactly
     what it renders today (this keeps ops-deploy's byte-identical parity
     copies valid; `tests/test_metrics_httpd_switch.py` pins the base units
     against goldens).
- `verify.yml` (after `meta: flush_handlers`; skipped in check mode): retry
  up to 30 s: unit active, `MainPID > 0`; `rust`: `readlink /proc/<pid>/exe`
  equals the versioned binary (or its `realpath`); `python`:
  `/proc/<pid>/cmdline` contains the role's Python script path (input
  `python_script`). Then an unauthenticated `GET
  http://<bind>:<port><path>` from the host (inputs `probe_bind`,
  `probe_port`, `probe_path`, `probe_expect`, `probe_realm`, `probe_timeout`
  (5 s; S5c: logyard raises it to its Loki and `systemctl` timeouts); no
  proxy, no redirects; a host-name bind, which only Python accepts, is not
  probed): 401 with `WWW-Authenticate: Basic realm="<realm>"` (json-file,
  script, apt-state), 200 with a JSON object containing `status`
  (logyard-health), 200 for `/` (static) — skipped with a message when the
  unit's `IPAddressAllow` (input `ip_address_allow`; the symbolic names
  `any`, `localhost`, `link-local`, `multicast` are understood) does not
  cover the bind address as a source (an unspecified bind address is probed
  on loopback). No credentials are used anywhere in the role switch. On
  success: F3 `pin` (rust) or pin `state: absent` (python, keeping the last
  version as the rollback pin), then F3 `prune` with `protect` = the live
  executable and the binary the drop-in named before this run. A failed
  check stops the play before a pin moves or anything is pruned.

### 7.3 Consumer roles (argv per role)

| Role (repo) | argv after the binary |
| --- | --- |
| `backup_metrics_endpoint`, `storage_metrics_endpoint`, `thermal_metrics_endpoint` | `json-file --bind <bind> --port <port> --path <path> --json-path <json> --htpasswd-file <htpasswd> --realm <x>-metrics --server-name <x>-metrics-httpd/0.1` |
| `tailscale_metrics_endpoint` | the same + `--path-match path-only` |
| `dns_metrics_endpoint` | the same + `--meta merge --request-timeout <dns_metrics_endpoint_request_timeout>` |
| `openclaw_deploy` (`tasks/metrics.yml`) | json-file … `--realm openclaw-metrics --server-name openclaw-metrics-httpd/0.1 --missing-message "Metrics file not found - collector timer may not have run yet"` |
| `dns_deploy` (`tasks/ddns.yml`) | json-file … `--realm ddns-status --server-name ddns-status-httpd/0.1 --missing-message "Status file not found - updater may not have run yet" --request-timeout 10` |
| `torrent_vpn_metrics_endpoint` (ops-control) | json-file … `--realm torrent-vpn-metrics --server-name torrent-vpn-metrics-httpd/0.1 --request-timeout 10` |
| `metrics_endpoint` | `script --bind … --path … --script <script> --script-timeout <n> --htpasswd-file … --realm metrics --server-name metrics-httpd/0.1` |
| `os_apt_maintenance` | `apt-state --bind … --path … --json-path <state file> --htpasswd-file … --freshness-max-age <os_apt_maintenance_freshness_max_age_seconds> --state-max-age <os_apt_maintenance_endpoint_state_max_age_seconds> --realm os-apt-maintenance --server-name os-apt-maintenance-httpd/0.1` |
| `logyard_deploy` | `logyard-health` (environment from the unit) |
| `static_site_deploy` | `static --bind <static_site_bind_host> --port <static_site_port> --root <static_site_path>` |

`--missing-message` values with spaces are passed as one systemd-quoted
argument. Each role's README documents `<role>_impl` and the fleet variables;
CHANGELOG under "Unreleased"; role tests render the drop-in for both impls.

### 7.4 pyinfra services (ops-deploy + ops-control, S5e)

`thermal_monitoring` (macmini), `logyard` (macmini) and `static_site`
(staging) get config fields `httpd_impl`, `httpd_rust_version`,
`httpd_rust_sha256` and call F4 `helpers/rust_release` plus a byte-identical
rendering of the role's `metrics-httpd-impl.conf.j2` (vendored under
`tests/parity/ansible/metrics_httpd_switch__metrics-httpd-impl.conf.j2`, checked
like the other vendored copies; variables `metrics_httpd_impl_binary` and
`metrics_httpd_impl_argv`, argv checked by the rules of 7.2 step 1), with the
same verify steps. ops-control maps
the variables in `pyinfra_support/macmini_monitoring.py` (its
`ROLE_PREFIXES` check refuses unmapped `thermal_metrics_endpoint_*` vars, so
`thermal_metrics_endpoint_impl` must be mapped, not refused) and in
`pyinfra_support/services.py` (logyard, benchmarks_static), resolving
`<role>_impl` → `metrics_httpd_impl` → `python` exactly as the role
defaults do. A test in ops-control fails if a pyinfra-registered service that
renders a metrics-httpd role ignores `metrics_httpd_*` (no silent ignore).
ops-control bumps its ops-deploy pin (`requirements-ops-deploy.txt`) in the
same slice, announced to the pyinfra session through the coordinator.

As built (S5e): ops-deploy's shared module `services/_metrics_httpd` (outside
the size-capped shared layer) holds the fields (`HttpdSwitchFields`; on
logyard's `HealthEndpoint`), the drop-in template and
`plugins/filter/metrics_httpd.py` vendored byte for byte as `rules.py`
(both in the drift checks), select (drop-in removal for `python`, F4
`install_release` with `fail_hard` only for `rust`, `--check-config` through
`systemd-run` with the unit's user, group and sandbox, read-only, an ignored
error for `python`, the drop-in for `rust`) and verify (a stdlib host script
on stdin: the live process and the unauthenticated probe with the role's
expectations and retries; then F4 `pin_release` and `prune_releases` with
the install in `after`). Beyond the role, prune also protects the executable
the unit ran while planning (an unreadable one blocks the prune), and a
`python` deploy with a pin that is not a version plus sha256 installs
nothing (warning). F4's `Install` gained `validated`: a read-only validation
of an installed version still gates the prune but no longer reruns it, so a
converged pinned deploy plans no mutating operation. ops-control's
`pyinfra_support/metrics_httpd.py` maps the inventory for
`macmini_monitoring`, `logyard`, `logyard_core` and `benchmarks_static`
(refusing other `metrics_httpd_*` variables and templated values);
`tests/test_pyinfra_metrics_httpd.py` finds every registered pyinfra service
whose playbook reaches `metrics_httpd_switch` and requires it to be mapped.
`logyard_core`/`logyard` have no Ansible fallback while the incident trust
bindings require pyinfra (`services-metadata.yml`): S9d switches and rolls
the health endpoint back through pyinfra only.

### 7.5 Rollback

The steps below record the original rollout procedure. For current rollback
via pyinfra, see the [metrics-httpd switch instructions](../../docs/services/metrics_httpd.md).

- Normal: set `<role>_impl: python` (or `metrics_httpd_impl: python`) and
  deploy the unit through its engine (section 2). The drop-in disappears,
  systemd restarts the Python script that every deploy keeps installed.
- Emergency, on the host as root: `rm /etc/systemd/system/<unit>.service.d/metrics-httpd-impl.conf
  && systemctl daemon-reload && systemctl restart <unit>`; then flip the
  inventory before the next deploy.
- Rust to Rust: pin the previous version and sha256; the versioned directory
  is still installed (pins + `keep_versions`), the drop-in changes, the unit
  restarts.

---

## 8. Test strategy

### 8.1 Python tests → Rust tests (TESTMAP, created in S1, extended per slice)

| Python behaviour / test | Rust counterpart | Slice |
| --- | --- | --- |
| `tests/test_monitoring_pipeline_repair.py::EndpointRebootStateTests` (persisted kernel signal served; reboot into new kernel clears it; live marker alone; both reasons; old state files; handler serves merged state) | `apt_state` unit tests + `fixtures/apt_state.json` cases with the same inputs | S2c |
| `tests/test_static_site_deploy.py::test_rendered_server_serves_files_without_listing_or_writes`, `::test_server_binds_loopback_and_disables_directory_listing` | `static` fixture cases + e2e test (GET file, dir listing 404, PUT/POST 501, headers on errors) | S2e |
| `tests/test_logyard_deploy.yml` (template list rendering) | stays (role test); S5c adds the drop-in template | S5c |
| Molecule verify scenarios that curl endpoints (`metrics_endpoint`, `tailscale_metrics_endpoint`, `mail_monitoring`) | unchanged with `impl: python` (the `tailscale_metrics_endpoint` scenario now also runs select/verify of the switch against real systemd); S5a/S5b add drop-in render tests for `impl: rust` (`tests/test_metrics_httpd_switch.py`; the `metrics_endpoint` and `os_apt_maintenance` scenarios run select/verify with `impl: python` against real systemd since S5b; `mail_monitoring` does not deploy an endpoint of this plan) | S5a, S5b |
| No Python tests exist for the json-file and script handlers | fixtures generated from the eight json-file scripts and `metrics_httpd.py.j2` (8.2) | S2a, S2b |

`TESTMAP.md` lists every fixture family with its Python source and the Rust
test that replays it; reviewers check coverage per slice.

### 8.2 Fixtures (Python as the oracle)

`rust/metrics-httpd/fixtures/generate.py` (run with the ops-library venv,
which has jinja2): renders every Python template with its role defaults (as
`test_monitoring_pipeline_repair.py` does), imports it, starts its server
class on an ephemeral loopback port in a thread, and drives a case matrix
with raw requests over a socket (exact methods and targets), reading the
answers with `http.client`: right/wrong/query/absolute path, no/malformed/wrong/right auth
(a committed test-only htpasswd file with a bcrypt entry, cost 4, verified by
the real `htpasswd` binary that the scripts call), missing file, directory,
unreadable file, invalid JSON, non-object JSON, `meta` present/absent/non-object,
unicode and big numbers, every apt-state branch, script stdout/exit/stderr/
timeout (fixture scripts), logyard against a fake Loki (a `socketserver`
thread writing canned answer bytes that the Rust replay writes too) and the
fake `systemctl` of `fixtures/fake-bin/` (first on `PATH` for Python, the
configured program for Rust: canned output, non-zero exit, a signal, sleep
past the timeout), static against a small site tree. The clock is frozen by patching
the module's `datetime`; file mtimes are set with `os.utime`. Each case
records the request, the input state, status, `Content-Type`,
`Content-Length`, `WWW-Authenticate`, body, and a `compare` mode (`bytes`,
`json`, `error_type_only` for D-3, `status_only` for D-2 crash paths with the
Rust expectation written next to it). `tests/test_metrics_httpd_fixtures.py`
(`just test-metrics-httpd-fixtures`, in `just test`) regenerates and fails on
drift, so a change to a Python script without regenerated fixtures is
caught; it also requires every Rust/Python difference to name a D item of
5.2 and no auth difference to widen access. Rust `tests/fixtures.rs`
replays every case against the Rust service in-process (real loopback
sockets, raw requests) with the same clock.

Families and commands (S1): `float_repr`, `pyjson`, `meta` (stdlib only)
and `auth`, `http_common` (rendered templates and the real `htpasswd`).
`generate.py write` regenerates in place, `check` compares in memory;
`--stdlib-only` limits both to the stdlib families. `just
metrics-httpd-fixtures` writes everything in the venv and then requires
identical stdlib families under CPython 3.12 and 3.13 (the hosts'
versions); the drift test repeats that 3.12/3.13 check when `uv` has those
interpreters. The float fixture is split into `float_repr/part-*.txt` below
the repository's 1000 KB large-file hook. S2a–S2e extend `http_common`
(or add a family per mode) with the cases past the gate. S2b added the
family `script` (`script.json`: one fixture script per case behind the
rendered `metrics_httpd.py.j2` handler; cases where Python drops the
connection or the plan allows a difference carry the D item and the Rust
status, message or body).
S2c added the family `apt_state` (`fixtures/apt_state.json`, rendered
template and the real `htpasswd`): `reboot_state()` results and the
handler's answers with a frozen `datetime`, a fixed `uname().release` and a
temporary reboot flag (the Rust side sets them with `--reboot-flag` and
`AptState::kernel_release`); compare modes `bytes`, `error_type_only`
(D-3, with the message prefix) and `rust_only` (Python crashes or accepts
what Rust refuses; the case names the D item and the Rust status and
`error_type`).

`json_file` (S2a, templates and `htpasswd`): the eight json-file scripts,
each with the argv of 7.3 (path and dns timeout from the role defaults,
`--server-name` from the handler's `server_version`), driven through the
same 39 file states at `--json-path` (documents, `meta` forms, numbers,
Unicode, mtimes incl. the `st_mtime` rounding, symlinks, missing/directory/
unreadable/invalid files, the D-2/D-5 crash paths and the D-4 refusals)
plus five gate cases (realm, path match); the replay also checks the
`Server` header (D-7). The torrent-vpn script lives in ops-control: the
generator reads it from `$METRICS_HTTPD_OPS_CONTROL`, a sibling
`ops-control` or `~/projects/ops-control` and otherwise keeps the
committed torrent-vpn cases (the drift test reports that as a skip).
(2026-11-24: all eight scripts are read from `src/ops_deploy`; no checkout,
no kept cases.)

S2e added the family `static` (`static.json`: the rendered
`static-site-httpd.py.j2` serving a sample tree that the fixture describes
and the replay rebuilds, with `mimetypes`' built-in table so the host's
`mime.types` files do not leak in; same D-item convention as `script`) and
`static_real_site.json` (not generated: the record of the real-site run of
D-11).

### 8.3 Parity harness (process level)

`rust/metrics-httpd/parity/run_parity.py` starts the rendered Python
script and the Rust binary side by side on loopback with identical inputs and
runs the matrix over real sockets, plus: keep-alive reuse, a slow client
holding a connection while another request arrives (expected D-1
difference; 2026-11-24: no stall on either side, the installed Python
endpoints are threaded), concurrent requests, SIGTERM exit code. The static mode's part exists
since S2e as `parity/static_site.py` (stdlib; `--site DIR --binary BIN`,
optionally `--reference-url` for a deployed Python server, `--record`):
S3 runs it in CI on a sample tree. Time fields
(`served_at_epoch`, `age_seconds`, logyard `generated_at`) are compared with
±1 s tolerance; everything else per the case's `compare` mode. `just
rust-parity-metrics-httpd`; the `rust` CI job runs it (installs
`apache2-utils`).

As built (S3): the harness itself uses only the stdlib, but it renders the
templates through `fixtures/generate.py` (jinja2, PyYAML), so it runs in the
repository venv; the endpoint scripts run as their own processes under
`--python` (CPython 3.12, the production hosts' version, in CI and in the
just recipe) as the units start them (`python <script> --bind … --port …`
plus the flags the script takes), the Rust binary with the argv of the
fixture (`--port 0`, the port read from its startup line). The matrix is the
fixture files' cases: `http_common.json` (family `gate`, including the
logyard 404/501 cases), `json_file.json` (the eight variants; torrent-vpn
only with an ops-control checkout as in 8.2, otherwise reported as skipped;
2026-11-24: always run, the script is read from `src/ops_deploy`),
`script.json` (one `--script` path whose content changes per case,
`--script-timeout 2` on both sides because Python's flag is an `int`) and
`apt_state.json` `http` (the os_apt script copy reads a temporary reboot
flag instead of `/var/run/reboot-required`, as Rust does with
`--reboot-flag`; the real `uname().release` replaces the case's release in
the state text). A case without a D item compares the two live answers:
status, `Content-Type`, `WWW-Authenticate`, `Connection`, and per `compare`
mode the body bytes and `Content-Length` (`bytes`), the `send_error` page
without CPython 3.14's `<style>` block (`html`), `error_type` and the
message prefix (`error_type`, `error_type_only`, D-3) or the logyard 404
(`logyard-404`, D-7); json-file answers also carry `Server: <server_version>
metrics-httpd/<version>` (D-7). A case with a D item requires Python's live
status (or dropped connection) to be the recorded one and Rust's answer to
be the case's `rust_*` expectation. The clock is real: mtimes and the epochs
inside the apt-state documents that the fixtures place relative to the
generator's clock are moved to the same distance from now (the epoch-0
mtime stays; when Python serves in the second the inputs were moved to, its
`age_seconds` and the apt-state freshness, run and reboot fields must equal
the fixture's recorded answer, so the move keeps every case's branch), and
each request pair is repeated up to three times until both documents carry
the same `served_at_epoch`; then the bytes must be
identical, otherwise the time fields may differ by 1 s and Rust's bytes must
still be Python's `json.dumps(..., sort_keys=True)` of its document.
Process checks: three requests on one keep-alive connection; four
concurrent requests (within the scripts' listen backlog of 5, beyond which
Linux drops and macOS resets connections); a slow client that sends half a
request while a second client asks: the single-threaded backup script
answers the second client only after the slow client got its answer and
closed its keep-alive connection, Rust answers at once (D-1), and the
threaded dns script shows no difference (2026-11-24: the backup script is
threaded as installed, so neither pair shows a stall and the harness expects
none); SIGTERM with an idle keep-alive
connection open (Rust exits 0 within the grace period). Every pair is
stopped with SIGTERM: Rust must exit 0, Python dies by the signal (status
−15; systemd counts both as a clean stop), and neither log may contain the
test credential. The family `shadow` runs `shadow_compare.py` (10.3) against
a live backup pair: equal documents, a D-4 and a D-2 file state (allowed,
counted), a wrong password (counted as a 401 difference) and `preflight`.
Family `logyard_health`: one pair per `http` case of
`logyard_health.json` with the case's environment, the fixture's fake Loki
(reset before each side's request; both sides must ask it the same decoded
requests, Rust those of the fixture) and `fixtures/fake-bin/systemctl`
first on `PATH` (an empty `PATH` for the missing-`systemctl` case); the two
payloads must be equal after `generated_at` (each within 2 s of the
clock) and the case's D-3 `texts` (compared by presence) are neutralised;
where the script's handler crashes (`python: crash`, D-2) Python must drop
the connection and Rust answer the fixture's payload; for the redirect
(D-13) Python must answer the followed redirect's payload. Family `static`:
the rendered `static-site-httpd.py.j2` (port baked in at each start) and
`metrics-httpd static` on the `static.json` sample tree, every case
compared by status, `Content-Length`, `Last-Modified`, `Location`, the four
`end_headers` headers and the body (error pages: `Content-Type` and the
page without the `<style>` block; no `ETag` from Rust); a `Content-Type`
that differs is reported as D-11 and not as a failure, because the Python
side reads the host's `mime.types` (the fixture pins Rust's types against
the built-in table and `static_real_site.json`); PUT and POST write
nothing. The family `shadow` also runs the comparer's logyard-health and
static rules against live pairs (a steady fake Loki, the sample tree). The
`rust` CI job also runs on changes to `roles/**/*httpd*` (the
endpoint scripts), so a template change runs the harness.

### 8.4 Process e2e (Rust only)

Exit codes (2 for bad flags, 1 for a taken port, 0 after SIGTERM),
`--check-config` cases (missing/unsupported htpasswd hash, https Loki URL,
bad units list), access log line format, no credential in any output.

---

## 9. Lean goals (measured as nyxmon PLAN.md 4.4)

- Stripped release binary ≤ 4 MiB (all five modes).
- Per process, steady state: cgroup `MemoryCurrent` ≤ 3 MiB, `RssAnon` ≤ 2
  MiB; `MemoryPeak` ≤ 6 MiB after the shadow matrix. Python today: 6.9–11.6
  MiB cgroup, 6.6–10.6 MiB `RssAnon` (1.1). `ps` RSS also counts the
  file-backed binary mapping, which is shared page cache across all
  `metrics-httpd` processes on a host; it is reported separately.
- Threads: one runtime thread plus at most 4 blocking-pool threads, spawned
  on demand (Python: 1, but serialised).
- Startup to listening ≤ 100 ms; a json-file request ≤ 5 ms on macmini
  (excluding bcrypt cost of the existing hashes).
- Fleet target: ≤ 60 MiB cgroup memory for the 20 processes (Python: 201.7
  MiB).
- Measured: binary size in the release job summary (S4: 0.1.0 is
  2,249,216 bytes = 2.14 MiB stripped, archive 955,475 bytes; `NEEDED`
  `libc.so.6`, `libgcc_s.so.1`, `ld-linux-x86-64.so.2`, highest symbol
  version `GLIBC_2.34`); per-process
  `MemoryCurrent`/`MemoryPeak`/`RssAnon`/`RssFile`/threads during the shadow
  run (S7) and 24 h after each cutover (S9a–S9e), recorded in the reports.

---

## 10. Rollout

### 10.1 Deploy lock (every production step)

On the controller, before any production deploy, shadow setup/teardown or
emergency rollback: `mkdir /tmp/ops-control-deploy.lock` (fails if held →
wait and retry; never remove a lock you did not create), then write
`/tmp/ops-control-deploy.lock/owner` (`rust-metrics-httpd <slice> <host>
<ISO time>`); release with `rm owner && rmdir` after the step's verification.
One lock per step, not per slice.

The rollout required a preview before each deploy. The expected diff was
limited to the metrics-httpd install, the drop-in and the restart of the
switched units. Today, review `just pyinfra-check <service> <host>` before
`just deploy-one <service> <host>` in ops-control.

### 10.2 Install without switching (S6)

Fleet pin `metrics_httpd_rust_version`/`_sha256` set, `metrics_httpd_impl:
python`. One deploy installs the binary on all four hosts:
`just deploy-one os_apt_maintenance` (its play covers fractal, macmini,
staging, production). Expected: `/opt/metrics-httpd/<v>/` on each host,
`--check-config` passed as `metrics` in the os_apt unit's sandbox, no unit
restarted, no drop-in.

### 10.3 Shadow (S7, 24 h, no production change)

Per host (macmini, fractal, staging, production), under the lock for setup
and teardown: for every endpoint in 1.1, two transient units via
`systemd-run` with the production unit's `User`/`Group` and sandbox
properties plus `IPAddressAllow=localhost`: the deployed Python script
(with flags or, for scripts with baked settings, a copy with the port and
the htpasswd path substituted) and the installed Rust binary with the argv
of 7.3 (bind, port and htpasswd path replaced). Ports: on each host the
endpoints are numbered in the order of table 1.1 (i = 0, 1, …); the Python
shadow binds `127.0.0.1:<39000 + 2i>`, the Rust shadow `127.0.0.1:<39001 +
2i>`, so no two shadows share a socket even where production ports repeat
on different addresses (macmini thermal TS:9104 and OpenClaw
127.0.0.1:9104). Setup refuses to start if any of these ports is already
listening (`ss -ltn`). Both read the **production** JSON/state files and a
shadow htpasswd file with a random throwaway credential generated on the
host, so no production secret is used: `/run/metrics-httpd-shadow/` is
`0711 root:root`; the plaintext throwaway password lives in
`/run/metrics-httpd-shadow/secret/` (`0700 root:root`, read only by the
root-run comparer); each service group gets
`/run/metrics-httpd-shadow/<group>/` (`0750 root:<group>`) holding
`htpasswd` (`0640 root:<group>`), and the shadow units get that directory
in `ReadOnlyPaths`. Before the first comparison, setup asserts that an
authenticated request to every authenticated shadow (Python and Rust)
returns 200 or the expected file-state status, never 401; the comparer
counts any 401 on an authenticated probe as a difference.
logyard-health shadow uses the unit's environment with the port changed. `parity/shadow_compare.py`
(stdlib, copied to the host) runs every 5 min from a transient timer and
writes a JSONL report (counts and differing keys only, no payloads) to
`/var/lib/metrics-httpd-shadow/`. Teardown removes units, timer, files.

`shadow_compare.py` as built (S3; usage in its docstring, tests in
`parity/test_shadow_compare.py`): a root-only JSON config names the host,
the shadow user, the throwaway password file, the report file and per
endpoint `name`, `mode`, `path` (static: `paths`), `realm`, the `python`
and `rust` addresses and optionally the two shadow units. `run` sends each
pair the probes of its mode (authenticated modes: an authenticated `GET`,
an unauthenticated `GET` that must be 401 with the realm, a wrong path,
`HEAD`; logyard-health: `GET` and a wrong path; static: `GET` of each
listed path), compares by the rules of section 4 with the allowed
differences D-2, D-3, D-4, D-7, D-11 and the 1 s time tolerance (logyard's
Loki window counts by type only, its error texts by presence), repeats a
differing probe once after a second (a collector may have replaced the
file in between; a difference that goes away counts as `transient`), counts
a 401 on the authenticated probe and an unreachable side as differences,
records `MemoryCurrent`/`MemoryPeak` and the main process's
`VmRSS`/`RssAnon`/`RssFile`/`Threads` of the units for section 9, appends
one line to the report (mode 0600) and exits 1 on a difference.
`preflight` is the setup assertion above (exit 1 on a 401 or an
unreachable side); `summary` totals report files for the S7 report (exit 0
iff there was at least one run and no difference).
Pass: zero differences outside section 5.2 over 24 h, and the lean numbers
of section 9 recorded per host. Report in ops-control
`docs/deployments/<date>-metrics-httpd-shadow.md`.

### 10.4 Canary (S8, staging)

`tailscale_metrics_endpoint_impl: rust` and
`os_apt_maintenance_endpoint_impl: rust` in `host_vars/staging.yml`; deploy
`just deploy-one tailscale staging` and `just deploy-one os_apt_maintenance`
(the other hosts get no change). Verify: role verify tasks; the staging
Nyxmon checks for both endpoints stay OK for ≥ 3 check intervals; access log
lines in the journal; memory per section 9. The planned rollback drill was to switch tailscale staging back to `python`,
verify the Python process and the check, then switch forward again. Emergency drill on `os-apt-maintenance-endpoint`
(staging): the manual drop-in removal of 7.5, verify Python, then redeploy to
restore Rust. 24 h soak before S9.

### 10.5 Cutover (S9a–S9e, per host)

Per host: set `metrics_httpd_impl: rust` in that host's `host_vars` (or the
per-role variables), preview, deploy each entry point of section 2 for the
host under the lock, verify (role verify, Nyxmon checks OK ≥ 3 intervals,
graphyard metrics for fractal storage/thermal and macmini thermal keep
arriving, os-apt-maintenance suppression still evaluates), record memory.

- S9a fractal (5): `fractal_monitoring`, `tailscale fractal`,
  `os_apt_maintenance`. Check with the coordinator first (planned fractal
  MinIO TLS/replication work).
- S9b production (3): `metrics_endpoint production`, `tailscale production`,
  `os_apt_maintenance`. Check with the coordinator first (Traefik ACME move,
  window until 2026-10-30).
- S9c macmini Ansible (7): `metrics_endpoint`, `dns --tags ddns`,
  `deploy-dns-monitoring.yml`, `tailscale`, openclaw, `os_apt_maintenance`,
  `torrent_vpn_metrics_endpoint`.
- S9d macmini pyinfra (2): `macmini_monitoring`, `logyard_core`; pyinfra
  rollback drill on `thermal-metrics-endpoint` (flip, deploy, verify Python,
  flip forward).
- S9e staging static: `benchmarks_static`, the **last** cutover (owner
  decision Q3, section 13), after S9a–S9d. It is dropped together with
  S2e only if the parity run on the real site content (D-11) shows a
  status or body difference that `ServeDir` cannot avoid. The S2e worker
  reports that to the coordinator before S4; then S4 releases without the
  `static` mode, the `static_site` parts of S5c/S5e and S9e fall away, the
  static unit stays Python and outside S10, and the coordinator records it
  as a separate item.

Two entry points always cover several hosts: `just deploy-one tailscale
macmini` targets the whole `tailscale` group, and `os_apt_maintenance` always
runs on all four hosts. That is safe because the selection is per host in the
inventory: hosts not yet flipped get no change (drop-in stays absent), which
the preview of 10.1 must confirm.

When all hosts run Rust, `metrics_httpd_impl: rust` moves to
`group_vars/all.yml` and the per-host/per-role overrides are removed (last
step of the last S9 slice, S9e).

No metrics-httpd production or staging step (S6–S10b) runs while an
`echoport-command-guard` production/staging step is in progress: the
owner scheduled that port last in the campaign and never alongside other
production/staging changes; the coordinator sequences the two streams.

### 10.6 Python retirement (S10, ≥ 7 days after the last cutover, Q4)

**As built (2026-12-22, ops-deploy and ops-control only).** One step instead
of S10a to S10c, because ops-library and its collection releases are gone:

- the unit file names the versioned binary, the drop-in is removed, and the
  Python script is deleted once the restarted unit is verified on Rust;
- `metrics_httpd_impl`, the `<role>_impl` variables, `httpd_impl` and
  `server_path` of the ported endpoints are gone, with no transition in which
  they accept only `rust`: ops-control refuses the old variables by name;
- the scripts are frozen under `rust/oracle/ops_deploy` for the harness;
- `static_site`, `os_lifecycle` and `nfs_tls_status` keep `httpd_impl`: one
  site and the endpoints of the latter two still run Python.

Rollback: `docs/services/metrics_httpd.md`. The plan as it was written:

Owner decision Q4 (section 13): S10a starts no earlier than 7 days after
the last cutover (S9e, or the last of S9a–S9d if S9e was dropped). Until S10b deploys the retirement, every role still
has both implementations, so a rollback is one inventory flip away. The
retirement is its own collection release (the coordinator's release commit
right before S10b; never bundled with the release the cutovers ran on).
The `*_impl` variables survive that release: they are still read, accept
only `rust`, and `python` fails with the message below, so inventories
keep working unchanged. S10c removes the variables in the next collection
release.

ops-library: each role's base unit `ExecStart` becomes the Rust binary (the
drop-in disappears), the Python scripts are removed from templates/files and
from hosts (`file: absent` on the old script path), `<role>_impl` accepts
only `rust` (a clear failure message names the last collection version that
had Python), READMEs/CHANGELOG; ops-control torrent role likewise; ops-deploy
updates its vendored copies and services. `python3` and `apache2-utils`
packages stay (writers and htpasswd generation need them). Deploy every entry
point of section 2 under the lock. Split in S10a (code, three repos), S10b
(deploys) and S10c (code only, after the next collection release: remove the
`<role>_impl` variables, `metrics_httpd_impl` and the pyinfra mappings of
7.4 from ops-library, ops-control inventories/`pyinfra_support` and
ops-deploy; renders nothing different, so no deploy beyond the next normal
one).

---

## 11. Slices

Rules: one branch and worktree per slice, codex review loop with
`gpt-6.1-sol` (high) before merge, at most three rounds (round 1 over the
slice, rounds 2 and 3 over the repair delta; if round 3 is not clean, stop
and report to the coordinator — owner rule 2026-10-21), merge to the
default branch and push.
Merging Rust code is always safe (nothing deploys `rust/`). Each slice keeps
`just test`, `just lint` and the `rust` CI job green, updates `TESTMAP.md`
and lists the Python code it ports in its review context.

| Id | Repo | Scope | Depends on | Parallel with | Prod | Est. |
| --- | --- | --- | --- | --- | --- | --- |
| F1–F4 | see `rust/PLAN-foundation.md` | workspace/CI, release, Ansible helper, pyinfra helper | — | — | no | 8–12 h |
| S1 | ops-library | core: CLI skeleton for all modes, `server.rs` (bind v4/v6, timeouts, conn limit, SIGTERM, access log, 501/404/401), `auth.rs`, `pyjson.rs` formatter + truthiness/`in`, `meta.rs`, clock, `--check-config` framework, fixture generator skeleton + drift test, `TESTMAP.md` | F1 | F2, F3, F4 | no | 3–4 h |
| S2a | ops-library | `json-file` mode, all 8 variants; fixtures from the 8 scripts; writer audit for D-4 | S1 | S2b–S2e, S5a | no | 3 h |
| S2b | ops-library | `script` mode; fixtures from `metrics_httpd.py.j2` | S1 | S2a, S2c–S2e | no | 2 h |
| S2c | ops-library | `apt-state` mode; port of `EndpointRebootStateTests`; fixtures | S1 | S2a, S2b, S2d, S2e | no | 3 h |
| S2d | ops-library | `logyard-health` mode; fake Loki/systemctl fixtures | S1 | S2a–S2c, S2e | no | 3–4 h |
| S2e | ops-library | `static` mode (tower-http) + fixtures on a sample tree and the D-11 list | S1 | S2a–S2d | no | 2–3 h |
| S3 | ops-library | parity harness + CI step + `just rust-parity-metrics-httpd`; `shadow_compare.py` | S2a (grows with S2b–S2e) | S2b–S2e | no | 3 h |
| S4 | ops-library | release `metrics-httpd-v0.1.0` (version bump in the crate, tag, verify release + sha256, record size) | F2, S2a–S2e, S3 | S5a–S5c | no | 1 h |
| S5a | ops-library | `roles/metrics_httpd_switch` (select/verify, drop-in template) + the five `*_metrics_endpoint` roles; tests; READMEs | F3, S1 (CLI frozen) | S2*, S3, S5d prep | no | 4 h |
| S5b | ops-library | `metrics_endpoint`, `os_apt_maintenance`, `dns_deploy` (ddns), `openclaw_deploy` | S5a | S5c, S5e | no | 3–4 h |
| S5c | ops-library | `logyard_deploy`, `static_site_deploy` (Ansible path, also the rollback engine of the pyinfra services) | S5a | S5b, S5e | no | 2 h |
| S5d | ops-control | `torrent_vpn_metrics_endpoint` switch; fleet vars in `group_vars/all.yml` (impl python, version/sha from S4); runbook `docs/METRICS_HTTPD_RUST.md`; playbook asserts for the collection (as built: a gate on the installed collection, see below) | S4, S5a | S5b, S5c, S5e | no | 2–3 h |
| S5e | ops-deploy + ops-control | pyinfra ports for `thermal_monitoring`, `logyard`, `static_site` (7.4); ops-control mappings + no-silent-ignore test; ops-deploy pin bump | F4, S5a, S5c | S5b, S5d | no | 3–4 h |
| S6 | ops-control (deploy) | install without switch (10.2) | S4, S5b, S5c, S5d (+ coordinator's collection release, Q2) | — | **yes** | 1 h |
| S7 | hosts (manual, lock) | shadow 24 h (10.3) on macmini, fractal, staging, production | S6, S3 | — | **yes** (read-only to production units) | 2 h + 24 h |
| S8 | ops-control (deploy) | canary on staging + Ansible rollback drill + emergency drill + 24 h soak (10.4) | S7 | — | **yes** | 2 h + 24 h |
| S9a | ops-control (deploy) | cutover fractal | S8, coordinator OK | S9b–S9d (deploy steps serialised by the lock) | **yes** | 1–2 h |
| S9b | ops-control (deploy) | cutover production | S8, coordinator OK | S9a, S9c, S9d | **yes** | 1 h |
| S9c | ops-control (deploy) | cutover macmini Ansible units | S8 | S9a, S9b, S9d | **yes** | 2 h |
| S9d | ops-control (deploy) | cutover macmini pyinfra units + pyinfra rollback drill | S8, S5e | S9a–S9c | **yes** | 1–2 h |
| S9e | ops-control (deploy) | cutover staging static (last cutover, Q3) | S9a–S9d, S5e, S2e | — | **yes** | 1 h |
| S10a | ops-library, ops-control, ops-deploy | Python retirement code (10.6) | S9a–S9e + 7 days | — | no | 3–4 h |
| S10b | ops-control (deploy) | retirement deploys on all hosts | S10a (+ coordinator's collection release) | — | **yes** | 2 h |
| S10c | ops-library, ops-control, ops-deploy | remove the `*_impl` / `metrics_httpd_impl` variables and mappings (10.6) | S10b + the next collection release | — | no | 1–2 h |

S5d's collection gate (as built): the release that carries the switch is
the coordinator's collection release before S6 (Q2), so its number is not
known when S5d lands, and a collection installed from an ops-library
checkout reports the last released version even when it already has the
switch. Instead of `version(…, '>=')`, every ops-control play that runs an
endpoint role imports `playbooks/common/require_metrics_httpd_switch.yml`
(tagged `always`, before anything changes a host): it reads every copy of
the collection Ansible could load (`collections/` next to the playbook, its
parent and grandparent directory, since an imported playbook's
`playbook_dir` is not the command line playbook's, then each
`COLLECTIONS_PATHS` entry) and refuses the deploy unless each has
`roles/metrics_httpd_switch` and every endpoint role of the play defaults
its `<role>_impl` to `metrics_httpd_impl`.
An older role would ignore the fleet pin and the `<role>_impl` overrides
silently. Plays with an S5b/S5c role therefore deploy only from a checkout
in which that slice has merged.

Maximum parallelism: after F1, S1 runs with F2/F3/F4; after S1, S2a–S2e and
S5a run concurrently (six workers), S3 starts with S2a; S5b, S5c, S5e run
concurrently after S5a; S5d after S4. Production slices are sequential up to
S8, then S9a–S9d run in parallel (each deploy step under the lock); S9e
follows as the last cutover.

Acceptance criteria (beyond the green checks):

- **S1**: server answers 404/401/501 per 4.1 for every mode stub;
  `--check-config` exit codes; formatter fixture (sorted keys, separators,
  `\uXXXX` incl. astral characters as surrogate pairs, big ints verbatim,
  the float cases of D-5) matches Python `json.dumps(sort_keys=True)` of
  `json.loads(<input>)` byte for byte.
- **S2a–S2e**: every fixture case of the mode passes; D-items of the mode
  pinned by named tests.
- **S3**: harness green for all modes on Linux CI; slow-client case shows
  the D-1 difference and nothing else.
- **S4**: release exists with archive + sha256; glibc ≤ 2.35; size ≤ 4 MiB.
- **S5a–S5e**: `impl: python` renders byte-identical files to today (test);
  `impl: rust` renders the drop-in; verify tasks covered by tests; no secret
  in `environment:` under `become_user`.
- **S6–S10b**: reports in ops-control `docs/deployments/` with the exact
  commands, lock times, verification output and memory numbers.
- **S10c**: no `metrics_httpd_impl`/`*_impl` reference left in the three
  repos (grep test); rendered units unchanged against S10b.

---

## 12. Risks

| Risk | Mitigation |
| --- | --- |
| pyinfra migration moves a role to a new engine during the campaign | slices re-read `services-metadata.yml`; `impl: python` changes no rendered file, so pyinfra ports stay byte-identical; S5e and later go through the coordinator to the pyinfra session |
| pyinfra silently ignores `metrics_httpd_*` (no prefix check) | explicit mapping + ops-control test (7.4) |
| Shared install root: one role prunes a version another unit runs | `.pins/<unit>` + prune honours pins (foundation 6.1, F3 test) |
| Large playbooks (openclaw, dns) touch more than the endpoint | mandatory preview; `--tags ddns` for DNS; stop on unexpected diff |
| Cutover windows collide with ops coordination plans (fractal MinIO TLS, production Traefik ACME until 2026-10-30) | S9a/S9b require the coordinator's OK first |
| Collection version guard blocks deploys (workers must not bump `galaxy.yml`) | Q2 (decided): coordinator release commit right before S6, S10b and any other production slice whose role change is not yet in a released collection version |
| Rust stricter than Python on odd inputs (D-4, D-6) | live inputs checked; writer audit (S2a); `--check-config` blocks the switch for non-bcrypt htpasswd |
| Tailscale address not yet up at boot → bind fails | same as Python: exit 1, `Restart=` retries |
| `ubuntu-22.04` runner retired | container fallback (foundation 2) |
| ops-control CI red at `test-software-inventory` (unrelated eMudhra work) | not ours to fix; S5d/S5e note it in their reports if it shows up; local `just test` targets of the touched areas must be green |
| Logyard journal volume if access logs were added to logyard-health | contract 4.6: no per-request log; e2e test asserts silence |

## 13. Owner decisions (2026-10-21)

The owner answered the questions of this plan on 2026-10-21 (given in chat
to the coordinator of the campaign) and accepted every recommended answer:

1. **Q1 GitHub Actions in ops-library: yes.** F1/F2 add the repository's
   first workflows: `rust.yml` (CI for `rust/` only) and `rust-release.yml`
   with `contents: write` only in the publish job; binary releases are
   published on the public ops-library repository
   (`rust/PLAN-foundation.md` sections 3, 4, 9).
2. **Q2 Collection releases for deploys: the coordinator releases.** The
   coordinator makes a collection release commit (`galaxy.yml` bump +
   CHANGELOG heading) on ops-library `main` right before the production
   deploys that need it: S6 (the S5a–S5c role changes), S10b (the
   retirement), and any other production slice whose role change is not yet
   in a released version (each such slice checks the installed collection
   version first and asks the coordinator if it is missing). Workers never
   bump `galaxy.yml`. S10c's variable removal ships in the release after
   S10b's.
3. **Q3 Static site in scope: yes, as the last cutover (S9e).** S2e and S9e
   are dropped only if the parity run on the real site shows a status or
   body difference that `ServeDir` cannot avoid (10.5); S4 therefore waits
   for S2e. S2e's run (2026-10-21) found none (D-11): S9e stays.
4. **Q4 Retirement soak: 7 days.** Python is retired 7 days after the last
   cutover (S10a/S10b), keeping the `*_impl` variables for one more
   collection release (S10c removes them; 10.6).

Further owner decisions of the same day that affect this stream:

- **Review rounds:** a slice and a plan may get a third review round over
  the repair delta; if round 3 is not clean, stop and report (section 11).
- **echoport-command-guard** is scheduled last in the campaign and never
  alongside other production/staging changes; metrics-httpd production
  steps do not overlap with it (10.5).
- **software-live** keeps its GPL `rust-apt` code in a separate helper
  binary `software-live-apt`; the foundation's license, CI and release
  rules for that are in `rust/PLAN-foundation.md` section 9. metrics-httpd
  stays MIT and must not depend on `rust-apt` (the foundation's CI check).
