# Metrics endpoints

`services.metrics_endpoint` deploys an authenticated mail health endpoint.
`services.torrent_vpn_metrics_endpoint` deploys an authenticated cached VPN
health endpoint and its root collector/timer. They preserve the existing
role templates and service identities. These modules do not provision mailboxes,
relay probes, VPN containers or Nyxmon check rows.

```python
from ops_deploy.services.metrics_endpoint import MetricsEndpointConfig, deploy_metrics_endpoint
from ops_deploy.services.torrent_vpn_metrics_endpoint import (
    TorrentVpnMetricsEndpointConfig,
    deploy_torrent_vpn_metrics_endpoint,
)

mail = MetricsEndpointConfig(
    auth_user="monitor",
    secrets="secrets/metrics.yml",  # endpoint_password
    bind="tailscale-interface",
    services=("postfix",),
)
deploy_metrics_endpoint(cfg=mail, secrets=secrets)

vpn = TorrentVpnMetricsEndpointConfig(
    auth_user="monitor",
    secrets="secrets/metrics.yml",
    bind="tailscale",
)
deploy_torrent_vpn_metrics_endpoint(cfg=vpn, secrets=secrets)
```

Both configs use a `metrics` system user/group, preserve an existing account's
home, and store bcrypt credentials as `root:<group> 0640`. An already verifying
hash is reused. Passwords are sent through protected file delivery, and the
Python endpoints verify request passwords through `htpasswd -vi` stdin.
No authentication password enters a command argument. The mail wrapper keeps
legacy bcrypt suffix equivalence only when all selected-user records are
bcrypt, and preserves the 255-byte request bound. APR/SHA and other schemes
reject CR/LF suffixes. Requests with a NUL in the password return 401 instead of an old Python exception.

## Shared configuration

| Field | Meaning |
|---|---|
| `secrets` | file providing `endpoint_password` |
| `auth_user` | Basic Auth username |
| `user`, `group` | endpoint account; default `metrics` and its same-named group |
| `bind` | explicit IPv4; `tailscale` requires one result from `tailscale ip --4`; `tailscale-interface` follows the interface IPv4 with loopback fallback, like Ansible facts |
| `service_name`, `port`, `path` | endpoint unit and URL; defaults below |
| `server_path` | Python wrapper location |
| `htpasswd_dir`, `htpasswd_file` | credentials directory and optional independent file override |
| `packages` | role package list |
| `httpd_impl` | `python` or `rust`; default `python` |
| `httpd_rust_version`, `httpd_rust_sha256` | existing [metrics-httpd switch](metrics_httpd.md) release inputs |

The existing switch installs and validates a selected release even when Python
continues serving. Rust uses the same versioned binary, drop-in, sandbox and
pin/prune behavior as the roles. HTTP probes verify the selected process and the
unauthenticated 401 response. Read-only bind preflight admits the existing
endpoint unit and rejects a conflicting listener before changes.

## Mail endpoint

`MetricsEndpointConfig` defaults to `metrics-endpoint.service`, port **9100**,
`/.well-known/health`, `/usr/local/bin/metrics_httpd.py`, and
`/etc/metrics-endpoint/htpasswd`.

`script_path` defaults to `/usr/local/bin/mail-metrics.sh`, `script_timeout` to
10 seconds, `queue_path` to `/var/spool/postfix`, and `vmail_path` to
`/mnt/cryptdata/vmail`. The default service list is `postfix`, `dovecot`,
`rspamd`; callers can select the service list explicitly. `probe_states` accepts
`{name, path}` entries and preserves relay-probe sections. Built-in section names
cannot be shadowed.

Queue ACLs use the role's recursive `rX` setting and its `setfacl --test` change
detection. New queue entries are new ACL drift and are reconciled recursively.
A zero-mutating repeat assumes no new entries arrive between the plans.
Missing queue directories are left alone. The unit restarts only
when its inputs change; a converged repeat performs no mutating operations.

A failing collector (non-zero exit) answers `502 Metrics script failed`. Its
stderr goes to the unit's journal (`metrics script exited with <code>: ...`),
never into the HTTP status line or body. The Python server is bounded against
idle and slow clients like every Python endpoint (see
[metrics-httpd: Python endpoints](metrics_httpd.md#python-endpoints-bounded-httpd)).

## Torrent VPN endpoint

`TorrentVpnMetricsEndpointConfig` defaults to
`torrent-vpn-metrics-endpoint.service`, port **9102**,
`/.well-known/vpn-egress`, `/usr/local/bin/torrent_vpn_metrics_httpd.py`, and
`/etc/torrent-vpn-metrics-endpoint/htpasswd`.

`site_path` defaults to `/var/lib/torrent-vpn-metrics`; the JSON file is `vpn.json`
below it unless `json_file` overrides it. `collector_path` defaults to
`/usr/local/bin/torrent_vpn_metrics_collect`. The root oneshot and enabled timer
keep `torrent-vpn-metrics-collector` identities and the 300-second interval.
Container names, provider checks, tunnel interface, public-IP URL and its
fallbacks, probe retry delay, collector request timeout and interval remain
configurable with the role defaults.

The timer combines `OnBootSec`/`OnActiveSec` (`timer_on_boot_sec`, default
`30`), `OnUnitActiveSec` (`timer_interval`), an `OnCalendar` wall-clock
backstop (`timer_on_calendar`, default `*:0/5`) and `Persistent=true`, with
`AccuracySec=timer_accuracy_sec` (default `10`). Purely monotonic
`OnBootSec`/`OnUnitActiveSec` timers stall with `NEXT n/a` when the timer
starts after `OnBootSec` has passed and the last collector run predates the
boot, which left the payload 20 hours stale after the 2026-11-09 macmini
reboot; `OnActiveSec` and `OnCalendar` keep it firing after reboots and timer
restarts without a deploy.

Unlike Ansible's unconditional oneshot start marked `changed_when:false`, this
deploy collects initially when the payload is missing, malformed, stale (older
than twice its interval), when collector inputs change, or when the timer has
no next elapse. The latter seeds `OnUnitActiveSec` after a reboot even if a
persisted payload is still fresh. It preserves and
checks the enabled, armed timer. Timer-driven timestamp changes remain normal
live activity; they are not reported as deploy mutations. A converged repeat
neither rewrites the payload nor restarts the endpoint. A collector change
refreshes the payload and timer without restarting an unchanged HTTP wrapper.

### Leak versus failed probe

`vpn.egress_ok` and `vpn.provider_exit` are `0` only on evidence of a leak:
the gluetun namespace's public IPv4 equals the host's, or the provider's API
explicitly says the exit is not one of its own. When a probe gets no usable
answer the value is `null` (unknown), not `0`. The public IPv4 is asked from
`host_ip_url` and then each of `ip_fallback_urls` (default
`https://ipinfo.io/json`; every service must answer `{"ip": "<IPv4>"}`); if all
fail, or the provider probe fails, the collector waits `probe_retry_delay`
seconds (default `5`) and tries once more if the delay leaves time for another request.

Host IP, namespace IP and provider requests share a monotonic deadline of
one quarter of `timer_interval` (75 seconds by default), including fallbacks
and retry delays. With the default 10-second request timeout this leaves room
for both IP sources on both paths and a provider check. The other 225 seconds are the remainder of the default interval.
The independent calendar timer can come due sooner. Local commands have separate timeouts, so
short intervals can still miss the two-interval payload freshness window. At the
deadline the collector keeps completed results, leaves unanswered verdicts
unknown and counts the run once in `probe_failures`.

Each payload adds `vpn.probe_failed` (`1` when `egress_ok` or `provider_exit`
is unknown), `vpn.probe_errors` (for example `["egress_ip_failed",
"provider_failed"]`, or `namespace_unavailable` when gluetun has no PID) and
`vpn.probe_failures`, the number of consecutive runs with a failed probe, kept
in `site_path/probe-state.json` and reset by the first complete run.
`vpn.probe_state_ok` is `0` when that file cannot be written; during a failed
run `probe_failures` is then `null`, so a `probe_failures < N` rule fails
instead of staying green on a count that can no longer climb. A monitor
should alert on `egress_ok != 0` and `provider_exit != 0` (critical, `null`
passes) and on a probe outage only when `probe_failures` keeps climbing: a
leaking namespace still reaches the IP services, so a failed probe means the
tunnel or its DNS is down, not that traffic leaves outside it. Before
2026-11-12 a failed probe reported `0`, so a short tunnel blip paged as a leak.

## DNS metrics endpoint

`services.dns_metrics_endpoint` ports the `dns_metrics_endpoint` role: a root
oneshot collector (`dns-metrics-collector.service`, run every
`timer_interval` seconds by `dns-metrics-collector.timer`) probes every
advertised authoritative endpoint (each nameserver, address family and
transport) for an authoritative SOA with recursion disabled, compares the
serials of `zones` across nameservers and asserts that `foreign_name` is
REFUSED; it writes `site_path/dns.json` (default `/var/lib/dns-metrics`). The
authenticated endpoint `dns-metrics-endpoint.service` serves it on port
**9107** at `/.well-known/dns` (`/usr/local/bin/dns_metrics_httpd.py`,
`/etc/dns-metrics-endpoint/htpasswd`, `IPAddressAllow` localhost and the
tailnet's IPv4 and IPv6 ranges).

In the JSON report, each endpoint lists its per-zone probe errors. Missing
DNS headers produce `no_response`. If a header arrived but `dig` exited
unsuccessfully, `dig_failed` accompanies the exit code in `dig_rc`.
`truncated_response` means the DNS header carried the TC flag;
`malformed_response` means dig warned that it could not parse the whole reply. UDP SOA
probes keep the UDP reply so an automatic TCP retry cannot mask truncation.
`no_soa_serial_in_answer` means the answer lacked exactly one complete
Internet-class SOA record with a decimal serial from 0 through 4294967295. Zero counts as
a reported serial. A failed cell leaves the other endpoints' results visible.

```python
from ops_deploy.services.dns_metrics_endpoint import DnsMetricsEndpointConfig, deploy_dns_metrics_endpoint

dns = DnsMetricsEndpointConfig(
    auth_user="monitor",
    secrets="secrets/metrics.yml",  # endpoint_password
    bind="tailscale",
    port=9108,
    nameservers=[
        {"id": "ns1", "label": "ns1.example.com", "role": "primary", "ipv4": "192.0.2.53", "ipv6": "2001:db8:1::53"},
        {"id": "ns2", "label": "ns2.example.com", "role": "secondary", "ipv4": "198.51.100.53"},
    ],
    zones=["example.com"],
    foreign_name="example.net",
)
deploy_dns_metrics_endpoint(cfg=dns, secrets=secrets)
```

The role's `validate.yml` is the config's validation, so nothing invalid
reaches a host: unique dot-free nameserver ids, at least one literal address
of the declared family per nameserver (no IPv4-mapped IPv6, at least one in its
effective families), per-nameserver `families`/`transports` only narrowing the
global lists, `open_resolver_transport` among the probed transports,
`dig_subprocess_timeout` above `dig_timeout * dig_tries`, every
`vantage_point_limitations` id (`<ns>-<family>-<transport>`) in the matrix
with a reason, and a `foreign_name` outside every monitored zone (compared
case-folded, without the trailing dot, descendants included). The collector
runs once when its JSON file is missing or the collector changed; a timer unit
change restarts the timer, a script, credential, unit or drop-in change the
endpoint. A converged repeat performs no mutating operations.

## Linux fixture verification

Run `METRICS_ENDPOINT_SMOKE=1 just smoke tests/smoke/test_metrics_endpoints_smoke.py` against an isolated worker-owned VM.
It exercises fresh deployment, a normal input update, and zero-mutating repeats
for both services, with real HTTP 401/wrong-password/200 responses, queue ACL
access, reused credentials and the rendered wrapper hash. The fixture deliberately
has no VPN stack: its fresh collector payload reports an error, proving the
endpoint exposes negative state rather than claiming a healthy VPN. The fixture
never uses inventory credentials or production data.
