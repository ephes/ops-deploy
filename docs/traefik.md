# Traefik

`ops_deploy.infra` also ports the base Traefik roles of ops-library:
`traefik_deploy` (full deploy and the health probes), `traefik_backup`,
`traefik_restore` and `traefik_remove`. Like the other infra deploys each is a frozen, strict config
plus a `@deploy` function outside the size-capped helpers/ops/core layer. None
of them takes a secret. Per-service routes stay with
[`traefik_route`](concepts/helpers.md).

```python
from ops_deploy.infra import (
    FileCertificate,
    TraefikDeployConfig,
    TraefikRemoveConfig,
    deploy_traefik,
    deploy_traefik_backup,
    deploy_traefik_remove,
    deploy_traefik_restore,
)

deploy_traefik(
    TraefikDeployConfig(
        version="3.7.14",
        checksum="sha256:d08641f5...",
        letsencrypt_email="ops@example.org",
        file_certificates=(
            FileCertificate(
                cert_file="/etc/letsencrypt/live/x/fullchain.pem", key_file="/etc/letsencrypt/live/x/privkey.pem"
            ),
        ),
    )
)
deploy_traefik_remove(TraefikRemoveConfig(confirm=True))
```

## Traefik 3.8.3 pin

The default release is 3.8.3 (published 2026-12-17; default since
2026-12-18), a patch of the 3.8 line the owner approved on 2026-11-24 (3.8.2
was the default from 2026-12-15, 3.8.1 from 2026-12-10, 3.8.0 from
2026-11-24). The official
[checksum manifest](https://github.com/traefik/traefik/releases/download/v3.8.3/traefik_v3.8.3_checksums.txt)
matches the GitHub asset digests:

| Archive | SHA-256 |
| --- | --- |
| linux_amd64 | `363fd1d499dd6a17b9acab8650a254f9d3581f115c0d46c8f6ad21fc98743cd1` |
| linux_arm64 | `eba6d6d2ba625e757aa1c4eb0556aff69427939defa769199e45792d4b6dea23` |

No signature or attestation asset is advertised; verification is HTTPS plus
the published checksum. 3.8.3 fixes three high advisories that affect 3.8.0
through 3.8.2: GHSA-jh7r-pf92-7jp8 (Compress middleware: unbounded
`Accept-Encoding` parsing exhausts memory; the route templates here use
`compress`), GHSA-7vpc-68c2-vjw4 (TLS handshake of TCP routers with TLS
termination without a timeout) and GHSA-h7j7-gm2j-mq6j (Kubernetes
Ingress-NGINX provider, `X-Original-URL` forges past `auth-url`). Its
[migration notes](https://doc.traefik.io/traefik/v3.8/migrate/v3/#v383)
(TCP `IPAllowList` rejections logged at DEBUG, Gateway API TLS options, the
OpenTelemetry reload metric unit, RFC 9110 quality values only in the
Compress middleware, Ingress-NGINX forward-auth headers) need no edit of the
templates here, which use none of these except `compress` without options.
3.8.2 had bug fixes only (lego 5.9.0, go1.27.5, TLS options on servers
transports); its
[migration notes](https://doc.traefik.io/traefik/v3.8/migrate/v3/#v382)
(servers transport TLS options, `core.strictHTTPServersTransport`, a
post-quantum warning for every TLS option and servers transport) need no edit
of the templates here. 3.8.1 fixes GHSA-h422-c34x-hh7w (entrypoint TLS
options shared across routers), GHSA-mr26-95m4-7g93 (WASM plugin mounts
follow symlinks) and GHSA-wggr-xpvg-397w (Kubernetes
`crossProviderNamespaces: []`), all high. Its
[migration notes](https://doc.traefik.io/traefik/v3.8/migrate/v3/#v381)
(plugin mounts, unreadable `caFiles`/`rootCAs`, post-quantum
`curvePreferences` and a warning when a TLS option sets curves without one)
need no edit of the file-provider/Prometheus templates here, which set none of
these. The release review against the live hosts is in ops-control's
`docs/TRAEFIK_UPDATES.md`.

## Traefik 3.7.19 pin (work item upgrade-traefik-3718, historical)

The default release was 3.7.19 (published 2026-11-13; default from
2026-11-17 until 3.8.0 on 2026-11-24). The work item is named after 3.7.18, which was superseded before
its rollout and never became the default. Linux archives were downloaded on
2026-11-16 and matched the exact filenames in the official
[checksum manifest](https://github.com/traefik/traefik/releases/download/v3.7.19/traefik_v3.7.19_checksums.txt):

| Archive | SHA-256 |
| --- | --- |
| linux_amd64 | `97534a68335a087137d0f2adecefe37c8216ac10114dc7e5b510f2a8a12f89be` |
| linux_arm64 | `6d796c41b8d3c8c31bb2faf1bfff1b5fcf603676ad9a773b29ffa7efa678881a` |

As for 3.7.17, no signature or attestation asset is advertised; verification is
HTTPS plus the published checksum.

Reviewed upstream [3.7.18](https://github.com/traefik/traefik/releases/tag/v3.7.18)
and [3.7.19](https://github.com/traefik/traefik/releases/tag/v3.7.19), plus the
[migration guide](https://doc.traefik.io/traefik/v3.7/migrate/v3/#v3718). The
file-provider/Prometheus templates require no configuration edits:

- 3.7.18 fixes GHSA-x5pf-cqh3-2gv8 (zstd state pinned by the Compress
  middleware), GHSA-rr42-h8r2-f28g (unbounded BasicAuth password length),
  GHSA-cp28-5662-543f (dot-segments with path parameters), GHSA-p956-6gvv-mxqp
  (ForwardAuth NTLM) and GHSA-ccgh-9g52-6vwg (ingress-nginx). BasicAuth now
  rejects passwords over 1024 bytes; `Host` matcher values must be valid
  hostnames or IP addresses; `.`/`..` segments with path parameters are
  resolved like plain dot-segments.
- 3.7.19 only bumps dependencies (quic-go, klauspost/compress,
  golang.org/x/crypto).

This is a repository pin change; it supplies no live-host rollout evidence.

### Traefik 3.7.17 pin (upgrade-traefik-3717)

The previous default was 3.7.17. Linux archives were downloaded on 2026-11-08
and matched the exact filenames in the official
[checksum manifest](https://github.com/traefik/traefik/releases/download/v3.7.17/traefik_v3.7.17_checksums.txt):

| Archive | SHA-256 |
| --- | --- |
| linux_amd64 | `a564abd5fc8ee97d838270f188bb94cb3172cc113f4b51aa5e7dd6117eedb393` |
| linux_arm64 | `b06dad2f66ac3481c5695591b7cd3a3eed5e6dbec739889bb01e69cf8e45a0fc` |

The release asset listing advertised no signature or attestation asset. Verification
is HTTPS plus the published checksum, not a signature verification claim. Supply
the digest for the selected version and architecture; a version-only override must
not reuse an older digest.

Reviewed upstream [3.7.14](https://github.com/traefik/traefik/releases/tag/v3.7.14),
[3.7.15](https://github.com/traefik/traefik/releases/tag/v3.7.15),
[3.7.16](https://github.com/traefik/traefik/releases/tag/v3.7.16) and
[3.7.17](https://github.com/traefik/traefik/releases/tag/v3.7.17), plus the
[migration guide](https://doc.traefik.io/traefik/v3.7/migrate/v3/#v3717).
The file-provider/Prometheus templates require no configuration edits:

- 3.7.14 changes Kubernetes naming/route precedence and OTLP histogram output;
  these templates use neither Kubernetes providers nor OTLP metrics.
- 3.7.15 rejects CONNECT for every HTTP version (501 before routing); ordinary
  reverse-proxy HTTP/WebSocket routes remain applicable.
- 3.7.16 changes Kubernetes middleware Secret representations; not used here.
- 3.7.17 uses Go 1.27: requests over 500 header values get 431 before routing
  unless `maxHeaderValueCount` is configured. Keep the secure upstream default.
  Legacy TLS `GODEBUG` switches (`tlsrsakex`, `tls10server`, `tls3des`) no longer
  work; the shipped systemd unit uses none. Keep the existing explicit
  per-entrypoint `aliasHeadersStrategy = "delete"` policy where selected;
  the new global default option does not require a template rewrite.

This is a repository pin change; it supplies no live-host rollout evidence.

## Legacy full deploy and lifecycle guards

Hosts enrolled in the guarded Traefik transaction workflow
(`roles/traefik_deploy/TRANSACTIONS.md` in ops-library) take binary and
static-config changes only through that workflow. The role's `guard.yml`
refuses full deploy, restore and removal there, and so do these deploys:
with `transaction_required` set, or when `/var/lib/traefik-transactions`
exists on the host, `deploy_traefik`, `deploy_traefik_restore` and
`deploy_traefik_remove` stop while planning, before any change. Backup only
reads and is allowed everywhere. The role's transaction engine is ported (next
section) with a transport that runs it detached on the host. The ordinary routine
API below integrates that transport without removing the legacy guards. Its health-probe entries are
ported (see [Health probes](#health-probes)) and are allowed on these hosts.

## Transaction engine

`ops_deploy.infra.traefik_tx.engine` is the host side of that workflow: a port
of ops-library's `roles/traefik_deploy/files/traefik_transaction.py` at
`3110a0f1` for all its actions (`inspect`, `enroll`, `binary`, `alias`,
`metrics_bind`, `acme_storage`, `resume`), plus the `rebaseline`,
`routine` and `acme_key_type` actions of its own. It is one program,
standard library only (under 1,800 lines), that runs as root under
`/usr/bin/python3` 3.11 or newer:

```sh
python3 engine.py --request request.json
```

[Detached transactions](#detached-transactions) below upload it and run it on
the host, out of reach of the session that started it. ops-control's
transaction recipes (`just traefik-status`, `-enroll`, `-update`, `-alias`,
`-metrics-bind`, `-acme-storage`, `-resume`) and its unattended patch runner
drive it through that transport; nothing runs the reference engine any more.

| Action | What it does |
|---|---|
| `inspect` | read-only: the live identity and the host record |
| `binary` | replaces only the executable with a checksum-pinned release, restarts and verifies; any failure puts the original back |
| `resume` | reviewed reconciliation: a new `clear` record for the live identity once the baseline probe passes |
| `rebaseline` | route-only reconciliation without a review: a new `clear` record when only the dynamic tree changed and the baseline probe passes (below); ops-deploy only |
| `enroll` | the first `clear` record for the live identity (with `owner`); refused when the host or the controller has any record |
| `alias` | replaces only the static config with the reviewed candidate that sets `aliasHeadersStrategy = "delete"` on every entrypoint (`policy.alias_policy` must name each, all `delete`; no UDP entrypoint, no legacy `underscoreHeadersStrategy`) and changes nothing else |
| `metrics_bind` | replaces only the static config with the candidate that adds the loopback entrypoint `traefik` (`127.0.0.1:8080`, alias strategy `delete`) and binds `metrics.prometheus.entryPoint` to it; refused when the entrypoint exists, Prometheus is not enabled or already bound, or an existing entrypoint lacks the alias strategy |
| `acme_storage` | replaces only the static config with the candidate that moves the misplaced top-level `[acme]` email/storage into `certificatesResolvers.letsencrypt.acme` (storage `policy.acme_target`, only `/acme.json` to `/etc/traefik/acme/acme.json`), copies the populated store to the target first and requires the same certificate set and every stored name served with the same leaf afterwards |
| `acme_key_type` | sets the letsencrypt resolver's `keyType` to `EC256`, nothing else in the static config, and replaces the stored certificates with renewed ones on the new key type ([below](#acme-key-type)); with `rehearse_only: true` only the renewal rehearsal against Let's Encrypt's staging environment; ops-deploy only |

**Same state, same records.** State directory `/var/lib/traefik-transactions`
(`state.json`, one directory per transaction and, after a `rebaseline`,
`route-inventory.json`), lock
`/run/lock/traefik-transaction.lock` (exclusive, non-blocking `flock`), record
schema 1 with the phases `clear`, `pending`, `recovery` and `degraded`. The current engine reads records and journals from the former engine. Both
used the same host lock. The
full-deploy guard above checks the same directory. The request format is the
one in ops-library's `TRANSACTIONS.md` (`action`, `policy`, `controller_state`,
`evidence`, `baseline_probe`, `acceptance_probe`, `cleanup_probe`,
`compatibility`, `release`, `archive_path`, `recovery_review_reference`);
`release.arch` is not read, the caller fetches the archive.

**Output.** One JSON object on stdout. Exit 0: `inspect` prints `identity` and
`state`; every other action prints `changed` and the new (or, for a no-op,
the unchanged) record as `state`.
Exit 1: the binary or static config transaction failed after its `pending`
record was written; the original was put back and verified (`recovery`), or
that did not verify (`degraded`). Exit 2: refused (always before the binary or
config is touched) or an unexpected error, as `error`.

`binary` checks and acts in the reference engine's order:

1. policy: a canonical host name, `/usr/bin/traefik` or
   `/usr/local/bin/traefik`, `/etc/traefik/traefik.toml`,
   `/etc/traefik/dynamic`;
2. root, a root-owned `0700` state directory, the lock;
3. the host record; the live identity (machine ID, binary hash and version, the
   running executable is the installed one, exactly `--configFile=<config>` as
   startup arguments, no `TRAEFIK_` environment, the static config with only
   the directory file provider and its hash, the hash of the dynamic tree, the
   hash of the unit text); evidence at most an hour old and tied to that
   identity; the controller's copy of the record equal to the host's, and the
   record `clear` at that identity;
4. the baseline probe; the compatibility proof (same baseline, native
   architecture, passed, baseline pair passed, a report reference);
5. a transaction directory with the request; no downgrade; the release
   archive's exact SHA256, one bounded regular `traefik` member and the version
   it reports; the candidate's hash and the unchanged static config hash must be
   the ones the compatibility proof tested;
6. the installed release again is a no-op: acceptance and cleanup probes, no
   restart;
7. `prechange.tar.gz` of the configured backup set, which must cover the
   binary, `/etc/traefik`, the unit, `/etc/letsencrypt` and unit drop-ins when
   present, and the approved ACME stores (with a `rollback_archive` policy it
   goes to the external disk instead, see
   [The rollback set](#the-rollback-set)); a copy of the original binary; the
   identity once more; the `pending` record;
8. atomic replacement, restart, the new identity within 15 tries a second
   apart, acceptance probe, cleanup probe (always), the identity again:
   `clear`;
9. on any failure, an interrupt included: cleanup probe, the original put back,
   restart, baseline and cleanup probes: `recovery` with `review_due`; if any of
   that fails: `degraded`. Both wait for a reviewed `resume`.

`alias`, `metrics_bind` and `acme_storage` take the reference engine's
static-config branch in the same order: steps 1 to 4 (a `rollback_archive`
policy must be mounted, as for `binary`); a transaction directory with the
request; a running and installed Traefik of at least 3.7.12 whose hash is
`approved_binary_sha256`; the `candidate_config_base64` delta checked against
the live file for the action (the table above), written as `candidate.toml`,
its hash and the unchanged binary hash the ones the compatibility proof tested;
an unchanged config is a no-op (acceptance and cleanup probes, no restart). For
`acme_storage` the source must be an approved ACME store in the backup set, a
root-owned `0600` file, with root-owned parent directories of the target, which
must be absent, empty or an exact copy of the source (what a rolled-back attempt
leaves); its certificate set (names and `openssl x509 -enddate`, never keys) and
the SHA256 of the leaf local Traefik serves for every name (SNI on
`127.0.0.1:443`) go to `acme-baseline.json`. Then backup, `original` (the
config), identity, `pending`; for `acme_storage` the source is checked again, an
existing target kept as `acme-target.orig`, the target directory made `0700` and
the store copied (`0600`); the config replaced, restart and acceptance as in
step 8, and for `acme_storage` the source unchanged, the target's certificate
set the same and the served leaves the same (five tries, two seconds apart). A
failure restores the original config, restarts and, for `acme_storage`,
requires the served leaves again; the copied store stays (a retry accepts the
exact copy).

### ACME key type

A new `keyType` alone changes nothing: Traefik keeps serving the stored
certificates and uses the new type only when it renews them, up to 60 days
later. Deleting them from the store would leave the site with Traefik's
self-signed default certificate until the new ones arrive. `acme_key_type`
therefore renews them first and then switches, with the same steps, request
and refusals as `alias` (`candidate_config_base64` with exactly the key type
added or changed, `approved_binary_sha256`, a compatibility proof with
`candidate_action: "acme_key_type"`). The resolver must be the only one, named
`letsencrypt`, with the HTTP challenge and the default ACME directory; its
store must be the policy's only `acme_paths` entry, in `backup_paths`, `0600`.
A `certificatesDuration` is refused, and so is a run (not a rehearsal) within a
week of the last one that began to order real certificates, whatever became of
it: `/var/lib/traefik-transactions/acme-issuance.json` names it, written before
the order. What it got is in its transaction directory (`acme-issued.json` or
`shadow-production/acme.json`); remove the file only after a review of that.

**Shadow renewal.** The installed Traefik runs a second time as
`traefik-acme-shadow.service` on `127.0.0.1:18080` and `127.0.0.1:18443`, with
copies of the store and the routes in the transaction directory and
`certificatesDuration = 8760`, so that it renews every certificate at once with
Traefik's own renewal. Meanwhile `acme-shadow-detour.yml` in the live dynamic
directory, a TCP router for everything on the HTTP entrypoint, hands port 80 to
it: it answers the HTTP challenge and the usual redirects. HTTPS stays with the
live Traefik and the old certificates. The unit's `ExecStopPost` removes the
detour however the unit ends, at the latest after 330 seconds
(`RuntimeMaxSec`). The engine removes it first and waits until the live Traefik answers port 80
itself, restarting it when it missed the removal. If it does not answer even
then, the run fails with `the live Traefik does not answer HTTP` and the shadow
stops all the same: check the live service at once.
Entrypoint redirections and a route set that another run left
a detour in are refused.

1. The renewal runs against the staging directory. Every stored certificate
   must be replaced, be on P-256, match its key and name exactly the stored
   domains. The staging store is deleted. `rehearse_only` ends here, with
   `changed: false` and the report as `rehearsal`; it also accepts the live
   config unchanged once that has `EC256`, as a dry run of the renewal.
2. The same against the production directory: one issuance per stored
   certificate, those without a route included. The shadow must also serve every
   name with a chain the system's CAs verify.
3. Backup, `original`, `acme-original.json` (the old store), `acme-issued.json`,
   `acme-baseline.json`, `pending`; then the new store and the config are put in
   place and Traefik restarts once. The acceptance probe runs with
   `acceptance.json`, the captured baseline with the new leaves. Every name
   must be served with its new leaf and a verified chain.

A failure in 1 or 2 is a refusal (exit 2) with the ACME error types; nothing
live has changed, and the shadow's log and store stay in the transaction
directory. A failure in 3, and the safe-restore after a killed engine, put the
old store and config back and require the old leaves. The old certificates and
keys stay in the transaction directory after success. Runs take about a minute
per environment and three certificates; give the unit 1,200 seconds.

Afterwards the captured probe baseline still names the old leaves: capture and
install the probes again.

### Route-only rebaseline

Every service deploy rewrites files in `/etc/traefik/dynamic`, so the dynamic
tree hash in the live identity soon differs from the host record, and `binary`
refuses with `active recovery or unreviewed baseline drift` until a reviewed
`resume`. `rebaseline` reconciles exactly that drift and nothing else (owner
decision for unattended patch updates). After the common checks (policy, root,
state directory, lock, host record, live identity, evidence at most an hour old
and tied to the live identity, controller copy equal to the host record,
enrollment) it requires, in this order:

1. the record is `clear`; `pending`, `recovery` and `degraded` are refused
   (`rebaseline requires a clear record; anything else needs a reviewed
   resume`);
2. every identity field but `dynamic_sha256` equals the record's: machine ID,
   binary path, hash and version, static config path and hash, unit hash; any
   other difference is refused and named (`rebaseline reconciles route drift
   only; also differs: binary_sha256, version`);
3. `dynamic_sha256` does differ (`no route drift to rebaseline` otherwise);
4. the request's `baseline_probe` passes; capturing a fresh probe set for the
   current routes is the caller's job;
5. the route tree and the whole identity are unchanged after the probe.

Then it writes `route-inventory.json` (relative path and SHA256 of every route
file, `0600`) and the new `clear` record for the live identity, with
`rebaselined_from` (the previous revision), `owner`, and `rebaseline`: the
previous and new `dynamic_sha256`, the evidence's `review_reference`, and
`changed_files` (`added`, `modified`, `removed`: file names only, never
contents). The file names come from the first basis that reproduces the
previous record's `dynamic_sha256` exactly: the inventory of the last
rebaseline (`changed_files_basis: route_inventory`), else the route files in
the `prechange.tar.gz` of the transaction the previous record names
(`prechange_archive`); with neither, `changed_files` is `null` and the basis
`unavailable`. Refusals write nothing and leave Traefik alone; a rebaseline
never restarts Traefik or touches the binary. Exit codes as above (0 or 2).

During migration, the cross-engine test verified that the reference engine
could load the rebaselined record unchanged and run `binary` on it. The
reference engine itself refused `rebaseline` as `unknown action`, and the
Ansible controller (`traefik_control.py`) did not offer it.
`tests/test_traefik_tx_rebaseline.py` covers the refusals and the inventory
and archive bases, and verifies that the pyinfra engine can run `binary`
from a rebaselined record.

Differences from the reference engine, on purpose: the `rebaseline` and
`routine` actions; a `rollback_archive` policy also applies to the static
config actions (the reference engine does not know the key); a
host record that is valid JSON but not an object is refused as `invalid
recovery state` (the reference engine stops with an uncaught `AttributeError`);
`main` takes its arguments for tests.

The compatibility proof and the release resolver are modules of their own, see
[Compatibility proof](#compatibility-proof) and
[Patch-line release resolver](#patch-line-release-resolver). Where the pre-change
archive goes and how long transaction directories stay is
[The rollback set](#the-rollback-set).

### The rollback set

A rollback needs only the transaction directory's small artifact: `original`
(the replaced binary), `request.json` and `backup.json`. The two large files,
`candidate` (the new binary) and the full `prechange.tar.gz` (binary,
`/etc/traefik`, unit, ACME stores, `/etc/letsencrypt`: about 1.3 GB on a
long-lived host), only add up on the system disk. Two optional pieces decide
where they go and how long they stay.

**External archive.** A policy key `rollback_archive` (`{"root": ..., "mount":
...}`, plain absolute paths, `root` strictly below `mount`) makes `binary` write
the full archive to `<root>/<transaction>.tar.gz` on an external disk instead
of the transaction directory; `backup.json` then names it as `archive`. Nothing
falls back to the system disk:

- `binary` is refused before its baseline probe, and so before anything is
  written, unless `mount` is a read-write mount point (`findmnt --mountpoint`);
- at the archive step the mount point is opened (not through a symlink) and
  must be the root of the file system mounted there (the path names the
  opened directory, on another device than its parent), root's and writable by
  nobody else; otherwise the transaction is refused before anything is
  created;
- each directory below it is created `0700` if missing and opened through its
  parent's descriptor without following a symlink; it must be root's, writable
  by nobody else and on the same device, and `root` must be private;
- the archive is created exclusively (`0600`) in the opened `root` and `tar`
  writes into that descriptor; an existing archive of the same name refuses,
  and a failed `tar` removes the partial archive. The open descriptors pin the
  disk: an unmount or a renamed or replaced directory after the checks cannot
  send the archive anywhere else (a mounted disk with an open descriptor is
  busy; a lazily detached one still receives it).

Without the key the engine writes `prechange.tar.gz` exactly as the reference
engine did (the scenario tests run without it). A rebaseline reads the route
files from the external archive the record's transaction names, under the same
checks as a local one; when it is gone, the changed file names are
`unavailable`, as before. ops-library's engine does not know the key: a
transaction the reference engine ran wrote its archive locally.

**Retention.** `ops_deploy.infra.traefik_tx.retention` is a host program next to
the engine (standard library only, as root):

```sh
python3 -I retention.py --request request.json
# {"keep_minimal": 3, "keep_full": 2, "apply": false, "policy": {...}}
```

It orders the transaction directories (named by a UUID, real directories;
nothing else in the state directory is touched) by when their `request.json`
was written, newest first, and plans:

| Transactions | Kept | Removed |
|---|---|---|
| the `keep_full` newest | the artifact and `prechange.tar.gz` | `candidate` |
| the next ones up to `keep_minimal` | the artifact | `candidate`, `prechange.tar.gz` |
| the one the host record names, whatever its age | at least the artifact | as above |
| all older ones | nothing | the directory |

`keep_minimal` is 1 to 20, `keep_full` 0 to `keep_minimal`. Without `apply` it
is a read-only listing: no lock, no writes, exit 0 with the plan
(`transactions` with `keep`, `remove`, `free_bytes` each; `other` entries;
`local_bytes`, `free_bytes`, `available_bytes`; the host record's `phase`) and
the external archives (`external`: `not_configured`, `not_mounted` or
`mounted` with name, size and time of each). With `apply` it takes the engine
lock (refused, exit 2, while it is held), requires a `clear` host record, plans
again under the lock and removes what that plan says, writing `retention.json`
(what was removed) into each directory it trimmed; `applied` lists the
directories it changed. External archives are listed, never removed.

`transport.retention_host(runner, policy, keep_minimal=..., keep_full=...,
apply=False)` runs it in the foreground through the host program
(`runner.py retention <dir>`), like `inspect_host`, and returns the exit code
and the program's JSON. Which host keeps what (and that `apply` on existing
archives needs the owner's approval) is the caller's policy, in ops-control.

`tests/test_traefik_tx_retention.py` covers plan, listing, apply, lock and
phase refusals, the program, runner and transport, and the external archive
(mount checks, directory checks, the transaction refused before any write,
the rebaseline reading it).

`tests/test_traefik_tx_scenarios.py` (`inspect`, `binary`, `resume`) and
`tests/test_traefik_tx_config.py` (`enroll`, `alias`, `metrics_bind`,
`acme_storage`) run the engine through requests on a fake host and check the
results, refusals and the files left behind (records, transaction directory,
binary). Policy, evidence, record, archive, backup-set, probe, command-line,
static-config validation, ACME store and TLS probe behaviour are tested
function by function, their outcomes pinned in `tests/golden/traefik_tx/`
(they were the reference engine's outcomes when the pins were recorded; a
changed outcome is re-recorded with `OPS_DEPLOY_UPDATE_GOLDEN=1`, serially).

## Detached transactions

`ops_deploy.infra.traefik_tx.transport` (controller side) and
`ops_deploy.infra.traefik_tx.runner` (host side, a standard-library program like
the engine) run every engine action but `inspect` in a
transient systemd unit on the host. The former Ansible entry ran the engine inside the SSH
session, so a dropped connection or a killed controller between the
replacement and its acceptance left a new binary or config, a `pending` record and no
rollback. Here nothing outside the host takes part once the unit runs: the
controller polls the result over new connections, and when the unit fails, an
`OnFailure=` unit puts the original binary or static config back. The
controller journal stays with its caller (ops-control's transaction recipes and
patch runner).

```python
from ops_deploy.backups.remote import SshTarget, ssh_runner
from ops_deploy.infra.traefik_tx import transport

runner = ssh_runner(SshTarget(hostname="canary.example", user="root"))
tx = transport.new_transaction_id()
transport.stage_transaction(runner, request, tx)  # before the controller's pending record
# ... the controller writes its pending record ...
transport.start_transaction(runner, tx, runtime_max_sec=900)
status = transport.wait_for_transaction(runner, tx, timeout=1560)
record = status.host_record  # None: the outcome is unknown, keep the pending record
transport.cleanup_transaction(runner, tx)
```

Each step is one bash script over a new connection (a
`ops_deploy.backups.remote.Runner`, as the backups use). It carries the host
program and, for staging, the engine and the request, base64-encoded into a
private `mktemp -d` directory that it removes again; the request (evidence,
probe commands) never appears on a command line. Failures are `TransportError`
with a fixed reason and no host name.

| Call | On the host |
|---|---|
| `stage_transaction(runner, request, id)` | `/var/lib/traefik-transport/<id>/` (root, `0700`) with `engine.py`, `runner.py`, `request.json` (any action but `inspect`); for `binary` the host downloads the release archive from GitHub (`release.version` for `release.arch`, which must be the host's) and refuses it unless it has exactly `release.sha256`, and `archive_path` is set to it; the safe-restore unit template (below), with `systemctl daemon-reload` when it was missing or differed; last `staged.json` with the files' SHA256, which must be the ones sent. A refusal leaves no directory, and nothing ran: it needs no `pending` record |
| `start_transaction(runner, id, runtime_max_sec=900)` | the staged files unchanged and never started, then `systemd-run --unit=traefik-tx-<id>.service --collect` with `Type=exec`, `RuntimeMaxSec=<n>` (60 to 3600), `TimeoutStopSec=30`, `KillMode=control-group` and `OnFailure=traefik-tx-safe-restore@<id>.service`; returns once the unit runs. A failure here does not prove that nothing started: poll |
| the unit | holding the transaction's lock (an exclusive `flock` on its directory) while it runs: `started.json` (written durably before the engine starts), the engine on `request.json`, then `result.json` (`engine_exit`, `response` = the engine's JSON, `host_phase`, `restore_expected`); the archive is deleted afterwards. The unit fails, and so starts the safe-restore unit, when the engine gave no usable result or left the host record `pending`; a timeout, a kill and a stop (its `SIGTERM` exits 143, not as a clean stop) fail it too |
| `poll_transaction(runner, id)` | read-only status, taken only from marker files that did not change while systemd was asked about the two units (otherwise it looks again, and reports `running` if the transaction keeps moving); `wait_for_transaction(runner, id, timeout=..., interval=5)` polls until the status is final or `timeout` has passed, and takes a failed poll as "ask again" |
| `cleanup_transaction(runner, id)` | removes the transport directory, holding the transaction's lock; refused while a unit program holds it (`transaction is busy`) or the status is `running` or `restoring`. A unit program that gets the lock only afterwards finds its directory gone and stops before the engine |
| `inspect_host(runner, policy)` | the engine's read-only `inspect` (identity and host record), in the foreground; it writes nothing but the private directory |
| `retention_host(runner, policy, keep_minimal=..., keep_full=..., apply=False)` | the [rollback-set retention](#the-rollback-set) program, in the foreground: a read-only listing, or with `apply` the removal under the engine lock |

Statuses: `absent` (no transport directory), `incomplete` (staging did not
finish), `staged` (never started: the engine did not run), `running`,
`restoring` (the safe-restore unit runs or is due), `finished` (the engine's
result is final), `interrupted` (the engine gave no result); `unknown` from
`wait_for_transaction` when no poll answered. `absent`, `finished` and
`interrupted` are final. `started` tells whether the engine was started.
`host_record` is the record the host returned: the safe-restore unit's when it
acted, else the engine's `state` once finished. `None` (a refusal, an
interrupted run that was not restored) means the outcome names no record, and
the controller keeps its `pending` one, as ops-library's controller does.

**Safe-restore.** `traefik-tx-safe-restore@.service` is a runtime template in
`/run/systemd/system` (`Type=oneshot`, `TimeoutStartSec=600`) that runs the
transaction's `runner.py safe-restore <id>`, holding the transaction's lock. It
acts only when, under the engine lock:

- the host record is `pending` for a `binary`, `alias`, `metrics_bind`,
  `acme_storage`, `acme_key_type` or `routine` operation (a routine one restores its manifest instead);
- its transaction directory is below `/var/lib/traefik-transactions` and holds
  exactly this transport's request (with this transport's archive path, none
  for a static config action), and
  the record's `previous_revision` is the request's controller record: a
  transaction the reference engine left or of another transport is never touched;
- that directory has the `original` binary (or config);
- for `binary`: the installed or the running binary differs from it (no running
  Traefik counts as different). A static config transaction always counts as
  changed: which config the running Traefik loaded cannot be read from the file.

Then it does what the engine's rollback does: cleanup probe, `original` put
back (if the installed binary differs), restart, the pre-transaction identity
within 15 tries, baseline and cleanup probes, and for `acme_storage` and
`acme_key_type` (whose old store goes back first) the served
leaves of its `acme-baseline.json` again. That gives `recovery` (`reason:
EngineInterrupted`, `safe_restore: <id>`, `review_due` an hour later), or
`degraded` with `recovery_error` when any of it failed, a stop or the unit's
timeout included; never `clear`.
Otherwise it writes nothing: a record left `pending` with the original binary in
place (an engine killed before the replacement) waits for a reviewed `resume`,
as before. `safe-restore.json` says what it did (`acted`, `reason`, `phase`,
`state`). Both engines load its records, refuse a binary update on them and
resume from them.

**Time budget.** The engine allows each probe 120 s and each restart 60 s;
`runtime_max_sec` bounds the whole run, after which systemd stops the unit and
the safe-restore unit (up to 600 s) takes over. Wait at least
`runtime_max_sec` plus 600 s and a poll interval before taking a missing result
as unknown.

Only root can read the transport directory: the request holds the evidence and
the probe commands. The staged archive is deleted once the engine ran;
`cleanup_transaction` removes the rest. The engine's transaction directory and
its pre-change archive stay until [retention](#the-rollback-set) removes them.

`tests/test_traefik_tx_runner.py` runs the host program with the real engine
on the engine tests' fake host (systemd, the download and root faked),
including engines killed before the replacement, before the restart, during
acceptance and inside their own rollback; `tests/test_traefik_tx_transport.py`
covers the controller side with a fake runner and the real scripts in a local
bash.

## Route writers wait for transactions

A Traefik binary transaction takes its identity, including the hash of
`/etc/traefik/dynamic`, before it replaces the binary and again after the
restart; a route written in between rolls the update back. So every ops-deploy
writer of a dynamic file first runs a guard that refuses (the operation fails,
nothing is written) while any process holds or waits for an `flock` on the
transaction lock `/run/lock/traefik-transaction.lock`:

- `traefik_route` (every service route) and the services' other dynamic files
  through `ops_deploy.services._traefik_routes` (`route_put`, `route_swap`, `route_absent`:
  gotosocial, django_site's noindex middleware, unifi, vaultwarden, zellij
  ingress, work_app removal);
- `_lifecycle.remove_path` for paths below `/etc/traefik/dynamic` (the
  removals of compose_app, fastdeploy, nyxmon);
- the work_app restore, just before it writes the route, and the fastdeploy
  restore, once before it changes anything (not on a dry run);
- the Mastodon restore, for a route that differs from the live one: before
  anything stops, before it writes the route and before a rollback puts it
  back.

The guard (`helpers/templates/traefik_route_guard.sh.txt`) only reads: it looks
up the lock file's device and inode in `/proc/locks` and never takes the lock,
which, even for an instant, could make a starting transaction refuse. It runs
only in front of an operation that changes something, so an unchanged deploy
stays at zero changes. Traefik's own deploy, restore and removal refuse
transaction-managed hosts altogether (above).

It is a check, not a lock: a transaction that starts right after the check
still races the write. External writers such as certbot hooks can write
without checking the lock. A raced
transaction rolls back, which is safe but noisy; the deploy lock and the
update windows keep that rare.

## Edge request-header hygiene

Traefik passes any request header a client sends on to the backend, and every
backend sees Traefik as its loopback peer. So every route ops-deploy renders
deletes the headers a client must not choose. The list lives once, in the
macro `request_headers(indent)` of `helpers/templates/_edge.j2`; it emits
`Name: ""` lines for a headers middleware's `customRequestHeaders`, and
Traefik deletes a request header whose configured value is empty:

| Group | Headers | Why |
|---|---|---|
| Identity | `Remote-User`, `Remote-Email`, `Remote-Name`, `Remote-Groups`, `X-Remote-User`, `X-Forwarded-User`, `X-Forwarded-Email`, `X-Forwarded-Groups`, `X-Forwarded-Preferred-Username`, `X-Auth-Request-User`, `X-Auth-Request-Email`, `X-WEBAUTH-USER` | a backend configured for proxy authentication would take the user from them (Navidrome did) |
| Client address | `True-Client-IP`, `CF-Connecting-IP`, `X-Client-IP`, `X-Cluster-Client-IP`, `Fastly-Client-IP`, `X-Original-Forwarded-For`, `Forwarded` | alternatives to `X-Forwarded-For` that an application or library may prefer for logs and rate limits; no CDN sits in front |
| Scheme and prefix | `X-Forwarded-Prefix`, `X-Forwarded-Uri`, `X-Forwarded-Method`, `X-Forwarded-Ssl`, `X-Forwarded-Protocol`, `X-Forwarded-Scheme`, `X-Url-Scheme`, `X-Script-Name` | Traefik does not own them; `X-Forwarded-Ssl` and `X-Forwarded-Protocol` are gunicorn secure-scheme headers |
| WSGI environ | `SCRIPT_NAME`, `PATH_INFO` | gunicorn takes `SCRIPT_NAME` from its loopback peer; the entry points' `aliasHeadersStrategy = "delete"` already drops both on transaction-managed hosts, the macro covers hosts without it |

`X-Forwarded-For`, `X-Real-Ip` and `X-Forwarded-Host/-Port/-Proto/-Server` are
not listed: no entry point trusts forwarded headers, so Traefik replaces what
the client sent with its own values, and deleting them would remove those.

Every route template imports the macro (`{% import "_edge.j2" as edge -%}` in
its first line) and calls it at the end of the `customRequestHeaders` of the
headers middleware its HTTPS routers use. A template without such a middleware
gets a `<name>-edge-headers` middleware (mastodon, opaq_app, openclaw, unifi;
django_site's `<fqdn>-edge-headers`, see below). The middleware runs before any
middleware that rewrites the path (`stripPrefix` sets `X-Forwarded-Prefix`
itself). The environments that render routes load templates through
`ops_deploy.core.templates.template_loader(package)`: the package's own
`templates` directory first, then `ops_deploy.helpers`', where `_edge.j2` lives.

A template that one host renders several times, one file per route
(`traefik_route`, native_app, django_site, static_site), gives the deleting
middleware a per-route name. Traefik's file provider drops a middleware that
two files define differently, and with it every router that uses it: while a
host had old and new route files side by side, a shared name (django_site's
`sslHeaders`, defined identically in every site's file) would take all its
sites offline. That is why django_site adds `<fqdn>-edge-headers` and leaves
`sslHeaders` as it is.

`tests/test_traefik_edge_headers.py` keeps every template on it: each route
template under `src/ops_deploy` has a rendered sample (a golden or a fixture
render), every router that reaches a backend over HTTPS runs a middleware that
deletes the whole list before any path rewrite, no middleware sets a listed
header, and the multi-route templates never share the deleting middleware's
name between two routes. Routers on the plain `web` entry point only, plain
HTTP routers whose first middleware is a `redirectScheme`, and routers to
`noop@internal` are not checked: the static config redirects `web` to
`web-secure`, and those routers answer before any backend. A new route
template fails the first check until the test names a sample for it.

### Second layer: gunicorn ignores forwarder headers

Scope: the seven roles archive, daybook_operations_api, homelab, opaq_app,
paperless, weeknotes_home and work_app always pass `--forwarder-headers=` in
their unit's `ExecStart`. A django_site site passes `--forwarder-headers ''`
only when its config sets `app.accept_forwarder_headers: false` (default
`true`, see [django_site](services/django_site.md)); ops-control decides that
per site. The customers' sites of [cast_tenants](services/cast_tenants.md) pass
`--forwarder-headers=` too; in shared mode, whose parent process has no gunicorn
command line, the cast_hosting release has to set it (`sharedparent/server.py`).

gunicorn passes the `SCRIPT_NAME` and `PATH_INFO` request headers of a peer
in `forwarded_allow_ips` (default loopback, which is Traefik) into the WSGI
environ (`forwarder_headers`). `SCRIPT_NAME` becomes the app's mount prefix:
gunicorn strips it from the request path and derives `PATH_INFO` from the
rest (`GET /x/foo/` with `SCRIPT_NAME: /x` reaches the app as `/foo/`), so a
header that got past the edge would move a request past path-scoped rules.
With the empty list gunicorn trusts no forwarder header and drops a request
header with an underscore (`header_map=drop`).

The option needs gunicorn 23 or newer (22.0 refuses it as an unknown
argument). Before it writes or restarts the unit, each of the seven roles
and django_site with the switch off run the read-only check
`require_gunicorn_forwarder_headers` (`services/_gunicorn`): it reads the
`gunicorn-<version>.dist-info` name in the venv and stops the deploy unless
exactly one gunicorn of major version 23 or newer is installed, so a source
whose lock pins an older gunicorn fails the deploy instead of leaving a unit
that cannot start. The check reads the venv the role's in-place dependency
sync just built: a failed check leaves that venv in place and the running
process and the unit untouched, so redeploy a source whose lock has gunicorn
23 or newer before the service restarts. cast_tenants has no check: its unit's
`--no-control-socket` needs a newer gunicorn than that anyway. homelab's unit runs `uv run
--no-sync gunicorn`, so systemd starts the checked venv rather than resolving
again. paperless installs gunicorn outside a lock: its runtime check counts a
gunicorn older than 23 (or one without a readable version) as missing and
installs `gunicorn>=23` before it writes the unit; a gunicorn with missing
or malformed version metadata first gets a targeted `--reinstall-package
gunicorn`. A gunicorn with a version epoch (`1!22.0.0`)
satisfies `gunicorn>=23` for the installer but not the check, which refuses
every epoch: paperless has no lock to fix, so uninstall that distribution from
the venv by hand before the next deploy.
`tests/test_gunicorn_forwarder_headers.py` sweeps every service template and
fails a gunicorn `ExecStart` or `exec` without the flag, and checks that each
role runs the version check before its unit. The next deploy of each service
rewrites its unit and restarts it once.

The deletion reaches a host with the next deploy of each service that writes a
route there (the file changes; Traefik's file watcher picks it up, no restart).

## Compatibility proof

`binary` requires a `compatibility` block: the exact candidate executable and
the unchanged static config must have loaded every router in an isolated start
on the host's own architecture, and so must the installed pair. Until now that
proof was made by hand. `ops_deploy.infra.traefik_tx.proof` makes it on the
host, as root, standard library only, next to `engine.py`:

```sh
python3 proof.py --request request.json
```

The request is the engine's: `policy` (including `acme_paths`),
`release.version`, `release.sha256` and `archive_path` (the checksum-pinned
upstream archive; the caller fetches it). Nothing in ops-deploy uploads or
starts the program yet.

**What it does.** It takes the transaction lock (exclusive, non-blocking, the
engine's `/run/lock/traefik-transaction.lock`; a held lock is refused) and
reads the live identity as the engine does. Into a work directory below
`/var/lib/traefik-update-proofs` (`0700`) go:

- the static config with one change, `api.insecure = true` (added to the
  `[api]` table or as a new one; the result must parse to the original plus
  that key, otherwise it is refused);
- a copy of the dynamic tree, whose digest must equal the identity's;
- copies of the existing approved ACME stores (`acme_paths`; every store a
  resolver names, relative ones against the unit's working directory, must be
  one of them);
- the candidate from the archive, with its exact SHA256 and version checked.

Both the installed executable and the candidate must report
`OS/Arch: linux/<native>` (`amd64` on `x86_64`, `arm64` on `aarch64`). Each
pair, the installed one first, then starts in its own transient unit
(`systemd-run --wait --collect`) with `PrivateNetwork=yes`,
`ProtectSystem=strict`, `PrivateTmp=yes`, `NoNewPrivileges=yes`,
`RuntimeMaxSec=150` and the live unit's `WorkingDirectory`. The dynamic copy is
bound read-only over `/etc/traefik/dynamic`, the ACME copies and empty log
directories (for `log.filePath` and `accessLog.filePath`) are bound writable
over their live paths, so the unit reads no live routing file and writes
nothing live: Traefik's own ACME attempts fail in the empty network. Inside
the unit the same program starts Traefik with `--configFile=<copy>`, polls
`/api/rawdata` on the `traefik` entrypoint (`:8080` unless defined) until the
router statuses have not changed for 5 seconds, stops it and leaves the answer
for the outer run. The work directory and units are removed afterwards; work
left by a killed run is removed (its units stopped) by the next one.

**Alias candidate.** For an `alias` transaction the request may carry
`candidate_config_base64`, the candidate static config. It must be the live
config plus exactly the engine's alias delta (`validate_alias` against
`policy.alias_policy`, refused otherwise before any unit starts). The baseline
pair starts the live config as before; the candidate pair starts the
candidate (with the same `api.insecure` override) and the release from the
archive, which for an alias proof is the installed release again. The proof
adds `candidate_config_sha256`, and `proof.compatibility()` puts it into the
engine's block, whose alias branch requires it to be the candidate's hash.
Routine files and an alias candidate are separate proofs. With
`candidate_action: "acme_key_type"` the candidate must carry that action's delta
instead.

**Pass criteria.** A pair passes when the API answered, the routers settled
while Traefik kept running, every router (HTTP, TCP, UDP, `@internal`
included) is `enabled`, and the `@file` routers are exactly the ones the
dynamic files define. The proof passes when both pairs pass, they loaded the
same routers and the live identity was unchanged at the end. The defined
routers come from every `.toml`, `.yaml` and `.yml` file in the tree
(subdirectories, dot files and upper-case suffixes included, as Traefik reads
them): TOML is parsed, YAML is scanned for the names under
`http`/`tcp`/`udp` `routers`. The scanner reads block-style YAML as the
deploys write it and refuses anything it cannot read for sure (flow style,
anchors or merge keys at those levels, sequences, tabs, several documents,
templates). A `.yaml`/`.yml` file whose content starts with `{` is a JSON
document (JSON is YAML, so Traefik loads it): it is parsed with the standard
library's `json` and gives the same names as the same data in block style,
the keys below `http`/`tcp`/`udp` `routers`; a file with middlewares only
defines none. Only strict JSON is read: a syntax error (`invalid JSON in
<file>, line <n>`), a duplicate key (`json` keeps the last one where a YAML
parser rejects the file), `NaN`/`Infinity`, a `<<` key, a section that is
neither an object nor `null`, or anything else after the document is
refused. A file that is not UTF-8, or a `.toml` file that is not valid TOML,
is refused by name. A refusal of a dynamic file names the file and a
position, never content (the TOML decoder's own message can quote a key or
a character, so only its line and column are kept). A file Traefik cannot
decode makes it drop every `@file` router, so the proof then fails with all
of them `missing`.

**Read-only route scan.** `python3 proof.py --routes request.json` (the same
request; only `policy` is read) reads the live dynamic files exactly as the
proof reads its copy of them, without the lock, a unit, the proof directory
or any other write. The tree must be what the engine's identity accepts (an
ordinary directory, no symlinks, root's files). It prints
`{"files": <route files>, "routers": {"http": <n>, "tcp": <n>, "udp": <n>}}`
(counts only), exit 0, or refuses like the proof, `{"failed": true, "error":
...}`, exit 2. A controller can run it before a transaction changes anything,
so a route file the proof could not read shows up in a check run.

**Refused before a proof exists** (exit 2, `error`, no file): no root, a held
lock, an unsupported release, a wrong archive checksum or version, a
candidate that does not run natively, an `api.insecure = false` or an `[api]`
layout the override cannot edit with certainty, an entrypoint on an address
other than a wildcard or loopback (an empty network has no other), a log
directory that would hide configuration, an ACME store outside `acme_paths`,
an approved store path with a symlink in it (a dangling one included), an
absent approved store below `/dev`, `/proc` or `/sys` (the only trees
`ProtectSystem=strict` leaves writable, so Traefik could create it there),
an unreadable dynamic file (YAML, JSON, TOML or its encoding), or a failing
transient unit. Other absent stores stay unbound: the read-only file system
keeps Traefik from creating them.

**Output.** The proof is written once, `0600`, as
`/var/lib/traefik-update-proofs/<version>-<YYYYMMDD>-<host>.json` (`-2`,
`-3` ... when taken; an existing file is never replaced), and printed. Exit 0:
passed; 1: the proof ran and failed. The first nine keys are the format of
the 2026-09 proofs, unchanged; the rest are additions:

| Key | Meaning |
|---|---|
| `host`, `version` | canonical host; the candidate's release |
| `architecture` | `uname -m` of the host |
| `candidate_binary_sha256` | the candidate executable that was started |
| `live_config_sha256` | the live static config (the copy differs only by the override) |
| `router_count`, `disabled`, `api_reachable` | the candidate pair: routers loaded, names not `enabled`, API answered |
| `isolation_override` | `api.insecure=true only`, or `null` when the config already sets it |
| `stable`, `ingress_preserved` | candidate: the routers settled while Traefik kept running; the ingress probes passed (`null`: a proof without probes) |
| `missing`, `unexpected` | candidate: defined `@file` routers not loaded, loaded ones not defined |
| `same_routers_as_baseline` | both pairs loaded the same router names |
| `baseline_pair` | the installed pair: `version`, `binary_sha256`, the same counts and flags |
| `routine_pairs` | ordinary deployment only: every pair with its flags, `ingress_deviations` and `backend_answers` ([below](#ordinary-deployment-on-enrolled-hosts)) |
| `passed`, `baseline_pair_passed` | the engine's `compatibility` flags |
| `baseline` | the live identity the proof was made against |
| `isolation`, `started_at`, `finished_at`, `report_reference`, `error` | how, when, this file, why it failed without a pair failing |

Routers are compared by kind and name, so an HTTP router and a TCP router of
the same name stay apart. In the lists HTTP names appear plain, TCP and UDP
ones with a `tcp:` or `udp:` prefix, and an HTTP name that contains `:` with
`http:`.

`proof.compatibility(proof, live)` turns a passed proof into the engine's
`compatibility` block and refuses a failed one or one made for another live
identity. The golden test pins the format; the tests run the whole proof with
a stand-in Traefik and the unit's command line run unisolated.

**VM proof** (disposable Lima VM, Ubuntu 24.04 arm64, systemd 255, real
Traefik 3.7.14 and 3.7.16 archives, a role-shaped static config with an
`[api]` table, file logs, an ACME store inside the dynamic directory and a
relative fallback store; 11 routers over YAML, TOML, a subdirectory and a TCP
router): 3.7.16 against the live 3.7.14 config passed in about 13 seconds;
ACME stores (content and mtime), live logs, the running unit, binary and
config were unchanged and nothing was left behind. A router with a missing
service failed both pairs (`disabled`); a duplicate-key file failed with every
`@file` router `missing`. A held lock, a wrong checksum, an amd64 candidate
and flow-style YAML were refused without a file. SIGTERM during a unit
stopped it and cleaned up; after SIGKILL the next proof removed the stale
work and passed. Its `compatibility` block then let the engine update the
binary to 3.7.16 (`clear`, running = disk). Isolated x86_64 proofs on the
hosts follow with the runner.

## Nothing unchecked goes live

Traefik fronts every service on a host; a static config it cannot read takes
all routes down at the next restart. So:

- the rendered static config is parsed as TOML on the controller, and must
  have `[entryPoints]`, `[providers]` and `[certificatesResolvers]`, before
  any operation is added; a config that fails stops the deploy with nothing
  written and nothing restarted (`tests/test_infra_traefik.py`);
- the config itself refuses entrypoints sharing a port and an unbracketed
  IPv6 metrics address, which Traefik cannot listen on;
- the file-provider certificate list is parsed as YAML the same way, and every
  certificate and key file must exist on the host. Traefik watches the dynamic
  directory and loads the list as soon as it is written;
- a newly installed binary must report the wanted version before the restart;
  if it does not, the deploy fails before restarting;
- Traefik restarts only when the static config, certificate list, unit or
  binary changed, and only if it was running (a stopped Traefik is started
  with the new files). The run ends with read-only checks: port `http_port`
  open, unit active.

## Files carried over from the former roles

`traefik.toml`, `traefik.service` and `dynamic/certificates.yml` are
byte-identical to the role's (`tests/test_infra_traefik.py` renders the
vendored templates); `/etc/logrotate.d/traefik` too, except its `create`
line for the access log (see "Log file modes" below).

The log rotation has two blocks, as in the role (2.39.2): `traefik.log` is
rotated with `copytruncate` (Traefik never reopens its own log; lines written
between the copy and the truncate are lost), `access.log` is renamed and
Traefik is sent `SIGUSR1` in `postrotate` (only if `traefik.service` is
active) so it reopens the file. The unit has no `ExecReload`, so the former
`systemctl reload traefik || true` never worked: Traefik kept writing to the
renamed `access.log.1` and the fresh `access.log` stayed empty.

Log file modes (2026-12-17, no longer the role's): every log file is mode
`0640`, owner `root`, group `log_group` (default `adm`); before, the access
log with client addresses, paths and user agents was readable for every
user. logrotate creates each new `access.log` so (`create 0640 root adm`).
The deploy creates a missing `access.log` and `traefik.log` with that mode
before Traefik starts (Traefik only creates a missing file, then 0644 under
systemd's umask, and opens an existing one as it is), sets it on existing
ones, and fixes every other log file (`*.1`, `*.N.gz`, `dateext` archives
such as `access.log-20261216.gz`) with one `find … -exec chown/chmod` over
`access.log*` and `traefik.log*`. It is planned only when one of them
differs, and then matches the files when it runs, so a rotation between
planning and the run is covered. Not covered: a logrotate run (daily at
midnight) that read the old rule before the deploy wrote the new one and
creates the next `access.log` 0644 after the sweep; the next deploy fixes it. The log group must exist on the
host (refused before any change otherwise); a log reader such as Vector
(Logyard ships the access log) needs to be in it. On transaction-managed
hosts this runs outside the core transaction, like the log rotation, and
restarts nothing. The binary is only replaced when its version differs, as in the role,
and UFW rules match those the former role added with `community.general.ufw`.
During migration, a smoke test checked that the switch preserved those files
and could restore the former role's ACME backup payload. Dynamic-route
recovery is covered under [The rollback set](#the-rollback-set).

## deploy_traefik

`deploy_traefik(cfg)`

| Field | Default | |
|---|---|---|
| `version` | `"3.8.3"` | the deploy's default release |
| `checksum` | required | `sha256:<hex>` of the release archive; the role allows none |
| `arch` | `None` | `None`: from `uname -m` (`x86_64`, `aarch64`, `armv7l`, `armv6l`) |
| `letsencrypt_email` | required | the role refuses its `CHANGEME@` placeholder; here a plain address is required |
| `config_dir`, `log_dir`, `binary_path` | `/etc/traefik`, `/var/log/traefik`, `/usr/local/bin/traefik` | |
| `dynamic_dir`, `acme_dir`, `static_config`, `acme_storage` | `None` | `None`: below `config_dir` as in the role |
| `file_certificates` | `()` | `FileCertificate(cert_file, key_file)`; `certificates.yml` is written only when set |
| `log_level`, `log_format` | `INFO`, `json` | |
| `access_log_user_agent` | `False` | keep each request's `User-Agent` in the access log. Traefik drops all headers there, so without it every line says `-`, whatever the client sent. The others stay out, also `Referer`, which can carry a [secret path](services/django_site.md) |
| `dashboard_enabled`, `dashboard_port`, `dashboard_firewall_open` | `True`, `8090`, `False` | |
| `http_port`, `https_port`, `http_redirect_to_https` | `80`, `443`, `True` | |
| `https_read_timeout_seconds` | `None` | `readTimeout` of the HTTPS entrypoint: how long a request may take to arrive, body included, so the limit for one upload. `None`: Traefik's default, 60 s |
| `metrics_enabled`, `metrics_bind_address`, `metrics_port` | `True`, `127.0.0.1`, `8080` | the bind is used only without the dashboard |
| `force_update` | `False` | reinstall the binary even at the wanted version |
| `configure_firewall` | `True` | UFW rules on Debian-family hosts with `ufw` |
| `logrotate_days` | `7` | |
| `log_group` | `"adm"` | group of the log files (mode 0640, owner root); must exist on the host |
| `mask_conflicting_web_services`, `conflicting_web_services` | `True`, nginx/apache2/caddy/lighttpd | |
| `transaction_required` | `False` | refuse the host (see above) |
| `alias_policy` | `{}` | entrypoint to `delete`; must cover every rendered entrypoint and needs 3.7.12+ (the role's assert) |

Steps: refuse transaction-managed hosts; render and validate; directories
(`acme` `0700`, the others `0755`, root); the release archive downloaded,
checked against `checksum` and the binary renamed into place when the
installed version differs (or `force_update`), then its version checked;
static config, certificate list and unit; `acme.json` created `0600` if
missing (never rewritten); log rotation; UFW `allow <port>/tcp` for HTTP and
HTTPS (and the dashboard when `dashboard_firewall_open`) when missing; installed
distro web servers among `conflicting_web_services` stopped, disabled, masked
and their failed state cleared; `daemon-reload` when the unit changed;
Traefik enabled and running; restart on change; read-only port and unit
checks.

Differences from the role, on purpose:

- A checksum is required, so nothing unverified is installed.
- Only the `traefik` binary is installed, renamed over the old one; the role
  unpacks the whole archive (including `LICENSE.md` and `CHANGELOG.md`) into
  the binary's directory.
- A replaced binary restarts Traefik; the former role kept the old process running
  until something else restarts it.
- Armv7/armv6 hosts get the `armv7`/`armv6` release (the role's `arm` has no
  release archive). Only Linux is supported.
- The static config and certificate list are validated before anything is
  written, and certificate files must exist on the host.

## deploy_traefik_log_files

`deploy_traefik_log_files(cfg)`; `TraefikLogFilesConfig` fields: `log_dir`
(`/var/log/traefik`), `log_group` (`adm`) and `logrotate_days` (`7`), as in
[deploy_traefik](#deploy_traefik).

For a host whose static config and unit are kept by hand, so that
`deploy_traefik` does not fit it. It writes the same
`/etc/logrotate.d/traefik` and gives every log file mode `0640`, owner `root`,
group `log_group`
([log file modes](#files-carried-over-from-the-former-roles)). It creates only
a missing `access.log`, no `traefik.log`. It reads and changes nothing else of
Traefik, signals and restarts nothing, and therefore also runs on
transaction-managed hosts.

## deploy_traefik_backup

`deploy_traefik_backup(cfg)`; `TraefikBackupConfig` fields: `root`
(`/opt/backups/traefik`), `prefix` (`manual`), `dynamic_dir`
(`/etc/traefik/dynamic`), `include_dynamic` (`True`, matching ops-library
2.48.1), `acme_path`, `include_acme` (`False`), `create_archive` (`True`),
`fetch_local` (`True`), `local_dir` (`None`: `~/backups/traefik`), and
`required_mount`, `retain_count`, `retain_days` (`None`, `0`, `0`; see
[Local backups](concepts/local-backups.md)).

The default now captures the **whole dynamic directory**, including nested,
hidden and non-YAML files, into `dynamic/` regardless of the source directory's
basename or trailing slash. Entries below `dynamic/` keep their source
permissions; `dynamic/` itself is reset to `root:root 0700` after the copy (a
plain `cp -a` would give it the source directory's owner and mode), inside the
root-only `<root>/<prefix>-<timestamp>/` container. `metadata.yml` (`0600`) records the
timestamp, both configured sources and both inclusion flags in the role's
format. Optional ACME state is copied into `acme/` as `root:root 0600`.

The payload directory is the only top-level entry in
`<root>/<prefix>-<timestamp>.tar.gz` (mode `0600`). On the host, tar writes a private
temporary file in the backup root. The filesystem must support hard links.
After tar succeeds, a hard link publishes
the archive at its final name. A pack failure leaves the previous archive
selectable by `latest`; a concurrent archive at the final name is preserved.
Either failure stops the run before pruning or fetching. With `fetch_local`, the
controller directory is `0700` and the fetched archive is restricted to `0600`.
During execution the controller downloads into a private temporary directory
inside the cache. Only a successful transfer replaces the final filename
atomically. An interrupted retry leaves any previous archive available for restore.
The controller directory itself must be a real, accessible directory: a symlink
(such as a link to an external volume) deliberately refuses with an explicit
error. Configure the real destination path instead. This fetch-phase refusal
can leave a completed remote backup; it does not mean the backup was fetched.
An existing linked or special archive destination also refuses before download;
the destination check inspects the directory entry without following links. Dynamic configs can
contain authentication hashes or credentials, so these protections apply even
when ACME is disabled. `include_acme` controls only the separate ACME payload;
all regular files within the selected dynamic tree are included.

With `include_dynamic=False` the tree is neither inspected nor copied. With
`create_archive=False`, only the remote payload directory is produced; nothing
is fetched. Missing enabled sources fail before any operation. Source and
backup roots cannot overlap or contain parent traversal, both as configured and
after resolving symlinks on the host (`realpath -m`, so an absent root under an
aliased ancestor is resolved too; this needs GNU coreutils, and an unresolvable
answer refuses). Link checks apply to the path with trailing `/` and `.`
components removed, so `link/` or `link/.` still counts as a link. The backup
root must be a real directory (or absent); an existing payload/archive attempt, including
a dangling link, refuses before writes rather than overwriting history.
Each run claims its payload directory with an exclusive `mkdir` before copying.
Concurrent runs with the same prefix and timestamp cannot mix their payloads. Use a trusted source
tree: unlike the role's recursive copy, this implementation refuses symlinks
and special entries rather than following them outside the chosen tree, and
rechecks the copied tree before allowing an archive. A failed copy never packs
or fetches the partial payload. With `required_mount` the run first checks
that the mount is there and `root` resolves below it, and stops before any
write otherwise; with `retain_count`/`retain_days` it prunes the snapshots it
recorded after packing (also without an archive), never the one just written
and never an unrecorded one ([Local backups](concepts/local-backups.md)).

**Backup and restore cover different payloads.** Dynamic payloads are never
published by `deploy_traefik_restore`: it remains ACME-only and refuses
transaction-managed hosts. Do not copy an archived Native route into a watched
directory; recovery needs the owning service's canonical/quarantine workflow.
Owned restore/removal component tests do not establish inventory qualification.

## deploy_traefik_restore

`TraefikRestoreConfig` accepts `archive` (`latest`, a name below `root`, or an
absolute path), `root` (`/opt/backups/traefik`), `staging_dir`
(`/tmp/traefik-restore`), `staging_mode` (`0700`), `archive_extension` (`tar.gz`),
`acme_path`, optional `acme_dir`, `include_acme` (`False`), `acme_owner` and
`acme_group` (`root`), `acme_dir_mode` (`0700`), `acme_mode` (`0600`), `dry_run`
(`False`), `transaction_required` and optional `required_mount` (`None`).
Apply creates `staging_dir` with `staging_mode` if needed and preserves an
existing base and its contents. Use a real directory owned by root or the
restore user. The base must disallow group and other writes. Its ancestors
must have trusted ownership and may be writable by others only with the
sticky bit (as on `/tmp`). With `required_mount`, put the base below that mount.

`latest` selects the newest regular file with the configured extension. The
reader supports the original archive producer's `tar`, `gz`, `bz2`, `xz` and
`zip` formats. It validates compression, member names/types, one unambiguous
payload, and publication paths/identities before staging. Links, special members,
parent traversal, duplicates and damaged archives refuse before writes.
`dry_run=True` performs this validation without extracting or publishing;
normal restore creates and removes temporary staging even when `include_acme`
is false, so it is managed work. With `include_acme`, only the payload's
`acme/<acme_path basename>` is published using the declared ownership/modes.
Both dry run and apply require that entry to contain a UTF-8 JSON object before
staging. A fresh deployment can back up a zero-byte ACME file before Traefik
first writes its state. An ACME restore refuses that file and preserves the live
store. An empty JSON object (`{}`) and arbitrary resolver names are accepted. Publication
preserves the original bytes. With ACME disabled, the reader still checks archive
integrity and skips JSON validation.
Each apply extracts in a fresh mode-0700 child. It removes that child on
success or exception. A killed process may leave a private child behind;
later runs leave it alone. Remove it manually after confirming the run ended.
A publisher takes a nonblocking exclusive lock on the destination's parent
directory. If another publisher holds it, retry the failed restore after it
finishes. Publication replaces changed bytes atomically and preserves an
already-equal file and its metadata. Traefik keeps running.
No dynamic route or general configuration restore is implied.

Both the Boolean transaction setting and the existence of
`/var/lib/traefik-transactions` refuse restore/removal during preparation. The
guard reads directory metadata, never transaction record bodies.

## deploy_traefik_remove

`TraefikRemoveConfig` keeps the public safe defaults: `confirm=False`,
`preserve_certificates=True`, `preserve_dynamic_configs=True`, and
`force_complete=False` (which overrides both preserve flags). It also accepts
`service_name`, `binary_path`, `config_dir`, optional explicit `static_config`,
`dynamic_dir` and `acme_dir`, `log_dir`, `remove_firewall_rules=True`, the three
HTTP/HTTPS/dashboard ports and `transaction_required`.

Steps preserve the original role: tolerant stop/disable; remove the unit file
and reload systemd when present; remove the binary and static configuration;
remove dynamic/ACME directories unless preserved; remove a configuration root
with only hidden entries (never `/etc`); remove logs/logrotate, the selected UFW
allow rules, and non-hidden `/tmp/traefik*` entries. Custom paths and ports remain
literal. `service_name` follows the role's literal `<service_name>.service`
unit-file path while systemctl normalizes control; use a bare name, as the
original defaults do, to avoid a doubled suffix. Relative archive names cannot
traverse above their root; explicit absolute archive paths remain supported.
Unknown required metadata refuses before mutation. A converged removal
performs no managed commands. The private ordinary wrapper has the original
**different** defaults: force complete and preserve neither; keep flags require
`--standard` to clear force. This distinction does not change the public defaults.

## Patch-line release resolver

`ops_deploy.infra.traefik_release` decides which Traefik release an
unattended binary update of a transaction-managed host may install. It is a
pure function: it neither opens a socket nor reads a file nor the clock, and
its tests (`tests/test_infra_traefik_release.py`) use fixture release lists
only. The caller fetches the release list and the checksums text; nothing
here installs anything, and the guarded transaction workflow above stays the
only path that changes the binary.

```python
from datetime import UTC, datetime

from ops_deploy.infra.traefik_release import PatchPolicy, parse_releases, resolve_patch_release

releases = parse_releases(github_json)  # decoded GET /repos/traefik/traefik/releases
result = resolve_patch_release(
    releases,
    PatchPolicy(line="3.7", cooldown_hours=72),
    installed="3.7.14",
    now=datetime.now(UTC),
    fetch_checksums=fetch_text,  # url -> text of traefik_v<version>_checksums.txt
)
if result.status == "update":
    pin = (result.target.version, result.target.archive_url, result.target.sha256)
```

A release is eligible when:

- its tag is exactly `v<line>.<n>` (no suffix such as `-rc.1`, no leading
  zeros), it is neither a draft nor a prerelease, and it is newer than the
  installed version: never a downgrade, never a reinstall. On the line that
  means a higher patch; for a host still on the directly preceding minor of
  the same major (the owner moved the line, for example from 3.7 to 3.8) every
  release of the new line qualifies, `M.m.0` included, so 3.7.19 may go to
  3.8.0. After each host's successful line-change transaction its registry
  floor (`desired_release` in ops-control's `traefik-releases.yml`) must move
  to the new line before the host's next ordinary deployment: ordinary
  deployment accepts a newer installed patch on the floor's line but refuses a
  major/minor mismatch. After a patch update inside one line the floor move
  is routine registry maintenance, not a precondition;
- its `published_at` (with a UTC offset) is at least `cooldown_hours` before
  `now`; the boundary counts as old enough;
- it has the `traefik_v<version>_linux_<arch>.tar.gz` archive and the
  `traefik_v<version>_checksums.txt` asset, each at its canonical
  `https://github.com/traefik/traefik/releases/download/v<version>/` URL;
- the checksums text has exactly one line naming that archive, and it is a
  well-formed `<sha256>  <name>` line (an optional `*` before the name;
  upper-case hex is lowered); a second line for it, or one in another shape,
  skips the release.

The newest eligible release is chosen, so a host may go from 3.7.14 straight
to 3.7.16. The checksums text is fetched only for a release that passed every
other check, newest first, and no more once one yields a digest; an exception
from `fetch_checksums` propagates unchanged (the caller reports it as
"unavailable"). The digest is pinned in the result; the host verifies the
archive against it again.

`Resolution` fields:

| Field | |
|---|---|
| `status` | `update` (`target` is set), `cooldown` (nothing is eligible yet, but a newer patch of the line waits out its cooldown) or `current` |
| `installed` | the parsed installed `Version` |
| `target` | `Candidate(version, arch, published_at, archive_url, checksums_url, sha256)` or `None` |
| `minor_available` | a stable release of a minor or major newer than `policy.line` exists (for line 3.7: `3.8.0`, `4.0.0`); it is only reported, never a candidate. Changing the line is an owner decision; after the change the new line's releases are candidates and this flag compares against the new line |
| `skipped` | newer patches of the line that were passed over, newest first, each with a closed reason: `draft`, `prerelease`, `invalid_published_at`, `cooldown`, `missing_archive_asset`, `missing_checksums_asset`, `unexpected_asset_url`, `checksum_entry_missing`, `checksum_entry_ambiguous`, `checksum_entry_malformed` |

Releases of an older line (the interleaved `2.11.x`) are ignored. Refusals
raise instead of resolving: `PolicyError` for a patch line that is not
`major.minor`, a `cooldown_hours` that is not an int in `0..8760`, an
installed version that is not plain `major.minor.patch`, or neither on the
line nor on the directly preceding minor of the same major (two minors
behind, another major, or newer than the line),
a naive `now` or an arch other than `amd64`/`arm64`; `ReleaseDataError` for
a release list that is not the API's shape (a non-string tag or asset field,
a non-boolean `draft`/`prerelease`, assets that are not a list of objects)
or that names a version or an asset twice. Entries with any other tag are
dropped before their other fields are read.

## Health probes

The read-only ingress acceptance probes of the transaction workflow: the
role's `health_probe_capture` and `health_probe` task entries, checked against
ops-library `3110a0f1`. The probe program `infra/files/traefik_health_probe.py`
has its own SHA256. Install the updated program and capture a baseline before
the next maintenance transaction.

```python
from ops_deploy.backups import SshTarget, ssh_runner
from ops_deploy.infra import (
    ProbeSpec,
    TraefikHealthProbesConfig,
    capture_traefik_health_probes,
    deploy_traefik_health_probes,
    verify_traefik_health_probes,
)

runner = ssh_runner(SshTarget(hostname="proxy.example.org", user="root"))
spec = ProbeSpec(
    probes=[{"host": "app.example.org", "scheme": "https", "port": 443, "address": "192.0.2.10"}],
    entrypoints=["web", "web-secure"],
    tls_fingerprints=True,
)
baseline = capture_traefik_health_probes(runner, spec)  # read-only
deploy_traefik_health_probes(TraefikHealthProbesConfig(baseline=baseline))  # in a pyinfra deploy
commands = verify_traefik_health_probes(runner)  # read-only; argv + sha256 per probe
```

| Entry | Writes | Returns |
|---|---|---|
| `capture_traefik_health_probes(runner, spec)` | only a private temporary directory, removed afterwards | `ProbeBaseline`: the spec plus `observations` and `dynamic` hashes |
| `deploy_traefik_health_probes(cfg)` (pyinfra) | `/var/lib/traefik-update-probes` (`0700`), `health.py` (`0755`), `checks.json` (`0600`), all `root:root` | nothing; the closing check is read-only |
| `verify_traefik_health_probes(runner)` | nothing | `ProbeCommands`: `baseline_probe`, `acceptance_probe`, `alias_acceptance_probe`, `metrics_bind_acceptance_probe`, `cleanup_probe`, each `argv` and `sha256` (`as_request()`: plain JSON for the request) |

The spec has `probes` (each `host`, `scheme` `http`/`https`, `port`,
`address`, an IP literal, IPv6 without brackets, and optional `path`,
default `/`), the complete `entrypoints` list and optional
`tls_fingerprints` (record the served TLS leaf of each HTTPS probe; health then
refuses any change of it; Traefik generates a new default certificate at each
restart and whenever its TLS configuration changes, so fingerprint only probes
whose certificate is stable). Capture curls each probe at its `address` (TLS
verification on, so a failing route is recorded as a failure, not called
healthy) and hashes every file below `/etc/traefik/dynamic`. `health`
requires the same results (or a 5xx backend recovering to 2xx, never with a
changed TLS leaf) and an unchanged dynamic tree; `alias` and `metrics_bind`
also check the static config; `cleanup` checks the dynamic tree. Capture
before a change, never after a failed one: a fresh baseline must not make a
regression look healthy.

As in the role:

- an empty probe list is refused, by the configs (before anything runs) and by
  the program itself;
- `/usr/bin/python3` must be 3.11 or newer (checked before capture, install
  and verify; the transaction runs the probes with it through the shebang);
- capture copies the program (`0700`) and spec (`0600`) into a fresh
  `mktemp -d` directory named `traefik-probe-capture-*`, runs `capture` there
  and removes only that directory, also on failure;
- `checks.json` is the role's `to_nice_json` output byte for byte, so a
  baseline installed by one tool shows no change when the other installs the
  same baseline; the commands have the role's keys and argv.

Differences, on purpose:

- Capture and verify run from the controller through a
  [`Runner`](backups.md) (ssh, script on stdin) instead of inside a pyinfra
  run: their result decides what the caller does next, and a pyinfra
  operation is planned before it runs and cannot hand a result back. Only the
  install is a pyinfra deploy.
- The spec and baseline are strict: unknown keys (a misspelt
  `tls_fingerprints` would silently turn fingerprints off), a port given as a
  string, an explicit `null` path or flag, an `address` that is a name (curl's
  `--resolve` takes only IP literals and fails before connecting, which
  capture would record as the baseline and health would then accept),
  observations not matching the probes one to one, and a baseline with
  a successful HTTPS request (curl exit zero) missing its SHA256 leaf digest
  while fingerprinting is enabled are refused. An initially unreachable HTTPS
  route can record an explicit null digest and its TLS error. During verification
  a transient fingerprint read error can recover within the five existing attempts.
  Validation errors do not echo the values.
- Failures are reported as fixed reasons (`ingress changed`, `permanent
  routing changed`, `no probes`, a refused path or mode, ...), never with the
  program's own output, which names the probed hosts; run `health.py health
  checks.json` on the host for the details. This also applies to the deploy's
  closing check.
- The baseline is written through `secret_file` (stdin, never a command line
  or a diff), as the former role's `no_log` copy did.
- Verify refuses unless `health.py` is exactly the vendored program, root-owned,
  executable and not writable by group or others below root-owned directories
  nobody else can write (what the transaction engine requires of a probe), and
  `checks.json` is a root-owned `0600` regular file; it then runs `health` the
  way the engine runs a probe, directly through the program's
  `/usr/bin/python3` shebang. The role only checks the installed program's
  SHA256 after copying it and runs it through `/usr/bin/python3` explicitly.


## Ordinary deployment on enrolled hosts

`ops_deploy.infra.traefik_routine.TraefikRoutineConfig` and `deploy_traefik_routine`
combine the existing ordinary resource deployment with the existing transaction
engine. Inventory declares enrollment; missing or mismatched host/controller
records never select an unguarded fallback. Non-enrolled hosts retain the full
ordinary installation path. The ordinary routine uses an explicit release floor,
not the patch updater's latest-release resolver. A newer recorded release within
the selected patch line is preserved; no downgrade occurs.

The routine compares TOML semantics, normalizing only the implicit Prometheus
`entryPoint = "traefik"`. Equivalent bytes are preserved. Binary, static config,
unit and the owned `dynamic/certificates.yml` are changed through one journaled
transaction. Other service-owned routes, external certificates/keys and ACME
accounts/storage are preserved. Config candidates cannot move ACME storage or
change resolver/account settings. A candidate unit must fit the supported role
unit contract; unsupported startup/dependency changes are refused.

Candidate proof runs both binary/config pairs and, for a watched certificate
file change, both mixed dynamic-tree pairs that live reload or rollback can
expose. The candidate's supported hardening runs with isolated copies of writable
configuration, logs and ACME files. Router loading, existing auth/redirect status
and served TLS fingerprints are checked. Backend availability is not fabricated:
the isolated network makes an otherwise healthy backend unreachable.

The ingress probes therefore compare with what the installed pair answers in the same
isolation. It must repeat every 3xx/4xx status observed on live ingress. The only
exception is a gateway error (502, 503, 504): the live executable, config and routes then
only passed the request on, so the live status came from the backend (an application
that redirects `/` or answers 404). Every pair must answer every probe as the installed
pair does, with the live certificate; the three gateway errors count as one. A
candidate that loses an authentication, a redirect or a route is refused. The backend's own
answers are checked after the restart: the acceptance probe requires them on live ingress
and rolls back otherwise. An authentication service behind `forwardAuth` that is
unreachable in isolation gives another error (500) and fails the proof.

The report lists per pair, in `routine_pairs`, the probes that failed (`ingress_deviations`:
probe, reasons, the live, installed and isolated answer) and those only the backend
answers (`backend_answers`). The deploy's error names the pairs, the kind of failure and
the report's path; probe names stay on the host, in the `0600` report. A dry run
(`pyinfra --dry`) does not run the proof, which starts units and writes its report.

The engine and detached `OnFailure` runner share a complete restore manifest,
including original absence, modes, checksums and probe/route metadata. Death or
failed acceptance restores all owned files and leaves `recovery` or `degraded`,
not a false clear record. Existing binary-only transactions retain their protocol.
Automatic ordinary evidence records actual SSH/HTTP/TLS observations and standing
deployment authority, without pretending to be a human observer attestation.

A converged invocation does not upload helpers, create remote temporary files,
refresh probes/journals, prepare archives, or run isolated proof units. Read-only
admission executes Python in memory with bytecode disabled. Route-only drift can
produce one explicit rebaseline and updated paired record. Ancillary operations
(directory/store modes, logrotate, declared web conflicts, UFW rules and enabled
state) remain individually idempotent and run after the accepted core transaction.
Their failure fails the deployment; it does not erase a valid core record.

The existing archive policy applies to actual mutations. An unavailable configured
external archive mount refuses before target writes; the converged path bypasses
archive handling. Local archive growth is retained and no retention APPLY occurs.
See `tests/integration/traefik_routine/README.md` for the isolated qualification
contract. Inventory qualifications belong in the private operator receipt.

Lifecycle custom paths accept ordinary spaces while retaining absolute-path,
parent-traversal and bounded-resource checks. Shell metacharacter/control-character
admission remains unchanged; the shared deploy/backup path policy is unchanged.
