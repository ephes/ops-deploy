# DNS resolver and DDNS

`ops_deploy.services.dns` ports the ordinary Unbound deployment, including its
blocklist updater/timer, RFC2136 DDNS updater/timer and optional authenticated
status endpoint. The private adapter adds the existing conditional Nyxmon check.
This is separate from authoritative BIND, router/DHCP configuration ; removal is a separate confirmed lifecycle operation below. The ordinary private adapter applies to macmini. Native Ubuntu 24.04
qualification covers installation, changes, recovery and no-write convergence;
inventory rollout records belong in the private operator repository.

`DnsConfig` supplies explicit split networks, views, forwarders, local records,
cache settings and DDNS inputs. LAN address, Tailscale address and CPU count come
from the target unless explicitly provided. Packages use present-only convergence;
there is no latest-version resolver or incidental package upgrade. Installed
DNSSEC anchors, generated blocklists, DDNS history and unrelated includes remain
owned by their existing services. The allowlist deliberately follows the actual
role's `dns_whitelist_domains` template behavior, including its static entries;
it does not reinterpret the historically unused `dns_allowlist` default.

A forward zone with `insecure: True` (default `False`) also renders
`domain-insecure: "<name>"` in a `server:` block at the top of
`05-forward-zones.conf`: Unbound then neither validates answers below that name
nor builds a chain of trust to it. Use it for a private zone that sits under a
DNSSEC-signed TLD, such as a router's `fritz.box` under `.box`: there Unbound
needs the TLD's signed proof that the name has no DS record, and when the path to
the public resolvers drops queries for that name (a FRITZ!Box drops outgoing UDP
queries for `fritz.box`), every answer from the router fails as bogus. The root
zone `.` is refused as insecure, since that would switch off validation entirely.
Without insecure zones the file is unchanged.

Configuration comparison runs in memory with request data on stdin. A converged
call stages nothing. A changed candidate copies the complete existing Unbound
configuration tree and generated blocklist tree, rewrites include paths into that
candidate (including nested non-`.conf` and external absolute includes) and runs `unbound-checkconf` before changing owned files. Only five
owned snippets/allowlist files can be replaced. Failed restart or split-view
verification restores their original bytes, modes and owners. Unrelated files
are never rollback targets. A real configuration change restarts Unbound, which
can disrupt in-flight queries and lose cache; a no-op preserves the process and
cache. No cache/query content is exported as proof.

`ddns_static_records` pins further names of the DDNS zone to fixed addresses, e.g.
`({"name": "s3.home", "a": ["100.64.0.1"]},)` (`aaaa` empty): each entry carries the
complete A and AAAA sets, an empty set means the type must not exist on the name
(NODATA instead of the `*.<subdomain>` wildcard's address), and every updater run
writes and reads them back like the WAN records, independent of the WAN address and
the family switches. They render into `ddns-config.json` as `static_records` (empty
list by default). Names must be unique, not the dynamic `<subdomain>`/`*.<subdomain>`,
no wildcard, and have at least one value. The updater never deletes a name removed
from the list; with `rfc2136` the server's `update-policy` must grant each static
owner to the key. The updater (ops-library `dns_deploy`'s, plus the quieter logging
below) judges every `dig` answer by its header: SERVFAIL, REFUSED, a timeout or a
missing `aa` flag at a named nameserver is a failed query, not an empty record set.

`ddns_local_name` (default `None`) names the host in mDNS, e.g. `"box.local"`.
Every updater run then looks it up on the host (`getent ahostsv4`, needs
`libnss-mdns` and avahi) and expects exactly the target's LAN address. The status
file gets `local_name` (name, wanted address, answer) and
`summary.local_name_ok`, `local_name_mismatch_since_epoch` and
`local_name_mismatch_seconds`; a check on the seconds stays quiet during a
short gap such as an avahi restart. A mismatch is logged but never fails the run,
touches no DNS record and does not count as a failed update. On a host with
Docker bridges avahi may answer with a bridge address; restrict it to the LAN
interface first ([avahi](../avahi.md)).

Automatic public verification walks up to the parent only after a successful NS
lookup finds no delegation. If a lookup fails, affected records report
`public_ok=false` and `public_values=null`. A successful provider update keeps
its `updated` action and the public lookup failure does not increment
`consecutive_failures`. Set `ddns_verify_nameservers` to query specific servers
directly and skip discovery.

Provider and public checks compare sets of IP addresses. An expanded or uppercase
IPv6 address matches its compressed spelling, including on read-back after an
update. A wrong-family answer fails the provider check or marks the public
record as mismatched, even when the desired set is empty.

A run that changes nothing, fails nothing and finds every record at the public
nameservers (and `ddns_local_name`, if set, at the LAN address) logs one line, `DDNS result: run_ok=True updated=0 public_ok=N/N
errors=0 wan=<IPv4>,<IPv6>`. Any update, error, public or local mismatch logs the full
run: the held-back `DDNS run`, `WAN IPv4/6` and `unchanged` lines first, then
everything else as it happens. `status.json` always holds every record, so a short
`ddns_interval` does not flood the journal (and Loki) with unchanged records.
An error that `main()` logs after the run (an unwritable status file, an
unexpected exception) also writes any lines still held back first. A status
file that cannot be written always fails after the run's result line, and the
unit fails. After an otherwise quiet, successful run the journal then shows
`DDNS result: run_ok=True ...`, the held-back lines and `ERROR: cannot write
status file`; after a run that already logged its details (an update, an error
or a public mismatch) only the error follows the result line.

A run that wrote its status file exits 0 even when it failed (`run_ok=False`):
Nyxmon's "DDNS public records match WAN" reads `summary.consecutive_failures`
from the status endpoint and pages after 15 failed runs, so a short nameserver
outage does not page. Only an unexpected exception or an unwritable status file
fails the unit (and with it obs_daily's "Systemd restart loops" check).

The one-hour public mismatch alert uses the first observed mismatch. If its
saved start is missing, malformed or in the future, the current observation
starts the interval at zero. Matching public records clear it. On a failed
updater run, an invalid previous failure count starts a new count at one and
an invalid or future last-success time is reported as null. Each valid field
carries forward independently.

`ddns-update.timer` runs one minute after boot and after every timer (re)start
(`OnBootSec`/`OnActiveSec`), then every `ddns_interval` (`OnUnitActiveSec`), with
an `OnCalendar` backstop `ddns_on_calendar` (default `*:0/5`) and
`Persistent=true`. Without the backstop a timer started after `OnBootSec` whose
last run predates the boot stalls at `NEXT n/a`.

Periodic jobs are not deployment hooks on a converged host. Initial empty
blocklist state is populated once; existing lists are retained. A changed DDNS
updater/configuration is run once, accounting for the timer’s `Requires=` start,
and its normal timer continues. Restarting a changed timer may itself run its
required service; that is counted as part of the changed deployment. The deploy waits up to 180 seconds for the already
queued job. Each read-only `systemctl show` query shares that deadline. An idle,
inactive service with `Result=success` completes the wait immediately. If the
deadline expires, the status cannot be read, or the service finishes with a
failure, the deploy stops and reports the reason without restarting the unit. The TSIG key is
passed through protected secret-file transport, never process arguments; an
existing verifying htpasswd file retains its bytes. The status endpoint runs
the pinned [metrics-httpd](metrics_httpd.md) release (`httpd_rust_version`,
`httpd_rust_sha256`). Native tests use
only a dummy isolated RFC2136 primary; they never update public DNS.

Run `systemctl start unbound-blocklist.service` for a manual refresh. Each URL
in `blocklists` must download successfully and supply at least one supported
hosts or Adblock entry; names longer than 253 characters or with a label over
63 characters are skipped. Remove an intentionally empty feed from the configured
URLs. For local-only filtering, set `blocklists=()` and provide at least one
`custom_blocked_domains` entry. A failed feed or empty combined list fails the
unit before it changes the installed file or restarts Unbound.

After sorting and deduplicating the complete list, the updater skips installation
and restart if the bytes are unchanged and Unbound is active. Otherwise it saves
the previous bytes in the root-only `/var/lib/unbound-blocklist-update`
directory. The updater publishes the candidate as the Unbound user and waits
for the restarted unit to signal readiness. An ordinary reload acknowledges
only delivery of SIGHUP. If startup fails, the updater restores the saved
bytes and restarts the resolver. A first installation uses an empty include
as its recovery point so Unbound can start. The snapshot itself marks a pending
activation until a successful restart renames it to `blocklist.conf.backup`.
The updater syncs the snapshot before publication and the live include before
clearing pending state, including on separate filesystems. A failed
publication rolls back like a failed restart. After an interruption the next
invocation rolls back before fetching any feeds, since DNS may be unavailable. Run the unit again after recovery to
fetch a fresh list. The unit stays
failed even after successful recovery. Check
`journalctl -u unbound-blocklist.service -u unbound.service` for activation
and recovery errors.

The endpoint opts into `_metrics_httpd.select(check_when=...,
transient_check_is_mutation=True)`: a sandbox validation runs after actual input
changes, new/repaired binary installation or a changed command line, and
counts as a mutation. Converged DNS repeats skip transient unit creation. Other
callers retain the helper's historical default behavior; this is not a claim that
all metrics endpoints have adopted this stronger no-write contract.

See `tests/integration/dns/README.md` for the owned native fixture. A successful
fixture does not itself claim inventory deployment. Actual immutable artifact
and standard dispatcher first/repeat receipts are required for that claim.

Legacy firewall cleanup admits both IPv4/IPv6 runtime and persistent rules before
mutation. It selects only the role's six obsolete port53-to5335 DNAT rules; all
other rules/chains remain untouched. Missing tools or an explicitly absent NAT
table are distinguished from unknown read failures, which refuse deployment. A
converged host performs no firewall write or temporary staging.


## Qualification

[Native run40508758685](https://github.com/ephes/ops-deploy/actions/runs/40508758685)
passed20 phases using implementation `77e470f4761b4a22c00fb99af0ae46611e02813e`
and harness `e0376e5631960a6273a84ffdf6e8043f865b9822`. Ten no-write runs
(including role-seeded first deployment) preserved files/PIDs and passed1,256
actual syscall traces. The fixture also verifies selective legacy firewall
cleanup, configuration refusal/rollback, authenticated DDNS
and owned Rust layout repair followed by a no-write repeat. Its explicit upstream
activation is fixture setup, separate from deployment/no-op accounting. Historical
failed runs are retained; an earlier release-host resolution failure has no
claimed root cause. See the fixture README for the evidence boundaries.


## Confirmed removal

`DnsRemoveConfig(confirm=True)` and `deploy_dns_remove` preserve the original
Unbound/DDNS removal route. It stops/disables the six named services/timers,
removes the declared DDNS resources and account/home, purges Unbound including
residual package configuration, deletes its named cache/state leftovers, removes
only the five original UFW allow rules and three named Ansible root cron entries,
and cleans the declared Pi-hole leftovers. Unrelated cron/rules remain intact.
The original stopped/disabled blocklist unit files are retained; their mere
presence does not trigger repeated daemon reloads. Removal creates no backup.

`restore_systemd_resolved=True` retains the original enable/start, tolerated local
listener wait and stub symlink policy; a missing distribution unit uses the fixed
public fallback resolver. False leaves resolver configuration alone. Custom role
paths remain supported, and a DDNS state path is removed only when its basename
contains `ddns` and the original literal nested-absolute-path regex matches.
The raw state-variable spelling is retained: trailing `/` or `/.` and root-level
literal `/ddns` remain original skips. The predicate is spelling-sensitive:
`/./ddns`, `///ddns` and `/.//ddns` match the original raw expression and select
that same root-level directory for removal. No canonical-path equivalence is
assumed by this legacy condition; account/home removal remains independent.
The confirmation and bounded path checks precede mutation.
Account existence uses `pwd.getpwnam` metadata, without a broad user/shadow fact.
Required package/path metadata errors refuse; optional unit/firewall/account/cron
cleanup keeps the source's explicit tolerance and does not label unknown state
absent. A repeat with known absent resources performs no managed changes; the
optional resolved listener wait remains a read-only TCP connection, not a DNS query.
Owned package/account/cron/UFW/systemd tests establish component behavior only;
no destructive inventory removal has been performed or qualified by them.

Lifecycle custom paths accept ordinary spaces while retaining absolute-path,
parent-traversal and bounded-resource checks. Shell metacharacter/control-character
admission remains unchanged; the shared deploy/backup path policy is unchanged.
