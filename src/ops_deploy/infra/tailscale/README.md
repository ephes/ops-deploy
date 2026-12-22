# Tailscale core, cached endpoint and identity lifecycle

`deploy_tailscale(TailscaleConfig(...), secrets)` keeps the original Debian/Ubuntu
repository, package-present and service policy. `package_version="latest"`
means present, not an upgrade of an existing package. Ordinary deployment
refreshes the configured upstream public key, validates it with native GnuPG
without a temporary home/keyring, and compares before replacement. Fetch or
validation failure preserves the existing key and fails visibly. Native GnuPG
is an explicit install-missing prerequisite alongside the original python3-debian.

Running nodes keep their identity and are never rejoined. Only actual selected
`CorpDNS`/`RouteAll` preference drift invokes `tailscale set`. The target-local
reader uses sanitized LocalAPI preferences and sends just those two booleans,
backend state and native version to the controller. An absent native socket
and genuinely unreachable daemon are an explicit unavailable dependency, never
inferred preference values; service start precedes preference/join decisions,
and final verification requires the daemon to be readable. It never exports raw status,
preferences, peer/user profiles or state files. The native qualification is bound
to Tailscale1.104.2; an unsupported selected schema fails rather than inventing
false defaults. Non-manual joins use the original `tailscale_auth_key` secret
through redacted stdin and a private0600 target-local one-use file. Credential
values never appear in argv, environment or native failure output. Manual-up
keeps the original operator-managed join behavior.

`deploy_tailscale_metrics` retains the original collector and unit templates,
serves the cache with the required metrics-httpd release (`httpd_rust_version`,
`httpd_rust_sha256`), keeps the original service sandbox and IPAddressAllow,
periodic calendar/monotonic backstops and effective ingress/egress BPF validation.
A healthy compatible fresh cache does not trigger collection. Managed input
change, missing/stale/schema-incompatible cache or pending rollout work invokes
the original collector as a managed action. Fresh false/error health results
stay visible; they do not trigger a refresh merely to erase an alert. Dry plans
never collect, query hardware or execute repair. Partial resource/reload/refresh
work uses the existing shared endpoint rollout journal, cleared after convergence;
it is recovery debt, not an adoption or hardware-attestation marker.

NVMe health (`nvme_devices`, `require_nvme_healthy`, `smartctl_bin`,
`systemd_run_bin`): with up to eight controller nodes such as `/dev/nvme0`
configured, the deploy installs `smartmontools` and the root collector reads
every controller's identity and SMART/health log with `smartctl -j -i -H -A -d nvme` in
parallel. Each read runs in its own transient scope (`systemd-run --scope
--collect --unit=tailscale-metrics-nvme-<disk>`), so a reader stuck in
uninterruptible I/O stays out of the collector unit's cgroup and cannot hold
its oneshot start/stop job. The scope name is stable per disk: while a stuck
reader still holds it, systemd refuses the next launch, stuck readers never
pile up, and that disk stays unhealthy with systemd's refusal as its error. All reads
share one 25 s deadline; an answer already there is still collected for at
least 0.5 s per controller (at most 4 s past the deadline for eight). A reader
that misses the deadline is killed once and never waited for, and its disk is
reported unhealthy with the timeout. The values land in
`storage.nvme_devices`/`storage.nvme_by_name`: `critical_warning`,
`temperature_c`, `available_spare`, `available_spare_threshold`,
`percentage_used`, `media_errors`, `num_err_log_entries`, and `serial` when
reported. Use `storage.nvme_by_serial` to follow a physical device across
controller renumbering. Missing or duplicate serials have no entry in that
index. A controller is
healthy when Critical Warning is 0 (it covers spare below threshold,
temperature, reliability, read-only media) and no media error was ever
counted; an unreadable device, a missing reader or a log without these
integers is unhealthy. `summary.nvme_healthy` is `null` without devices.
`require_nvme_healthy` adds it to `overall_ok` and, on the Nyxmon target, a
critical `$.summary.nvme_healthy == true` rule after the mdraid rule. Media
errors never decrease, so the rule stays critical until the disk is replaced
or the requirement is lifted.

mdraid consistency (`require_mdraid_consistent`, `mdraid_mismatch_max`,
`mdraid_sysfs_root`; needs `require_mdraid_healthy`): every array in
`storage.mdraid_arrays` also carries `mismatch_cnt`, `sync_action` and
`last_sync_action` from `/sys/block/<md>/md/`. md resets `mismatch_cnt` when a
check starts, so it holds the sectors the last (or running) scrub found
different between the members. `summary.mdraid_consistent` is false when a
mirror's count exceeds its limit in `mdraid_mismatch_max` (0 for arrays not
listed) or cannot be read; `null` when not required. A limit is a host's
accepted baseline: only a scrub that finds more fails. The Nyxmon target's
`require_mdraid_consistent` adds a **warning** rule
`$.summary.mdraid_consistent == true` after the NVMe rule. It does not enter
`overall_ok`.

SATA SMART (`ata_devices`, `require_ata_healthy`): up to eight disks, each
`{name, device, max_reallocated, max_reported_uncorrect}` with `device` a
`/dev/sdX` or `/dev/disk/by-id/...` path, are read with
`smartctl -j -H -A -d sat` exactly like the NVMe controllers (own scope
`tailscale-metrics-sat-<name>`, shared 25 s deadline, killed and never waited
for); configuring any installs `smartmontools`. `storage.ata_devices` /
`storage.ata_by_name` carry `smart_passed`, `reallocated` (attribute 5),
`reported_uncorrect` (187), `current_pending` (197), `offline_uncorrectable`
(198), `udma_crc_errors` (199) and `problems`. A disk is healthy when the
overall assessment passed, no sector is pending or offline-uncorrectable, and
reallocated / reported-uncorrectable stay at or below the disk's maxima (its
baseline: any increase fails until the baseline is raised or the disk
replaced). An unreadable disk is unhealthy, and so is one whose report
lacks an integer raw value for any of attributes 5, 187, 197 or 198 (even
with a passing overall assessment), or whose smartctl exit status has any of
bits 0-2 set. The Nyxmon target's
`require_ata_healthy` adds a **warning** rule `$.summary.ata_healthy == true`
after the consistency rule; it does not enter `overall_ok`.

Watched peers (`watched_peers`, `peer_warning_days` 21, `peer_critical_days`
3): node-key expiry of other tailnet devices that run no collector of their
own (macOS clients), read from this host's netmap. Each name is the first
label of a peer's MagicDNS name (`studio` for `studio.<tailnet>.ts.net`). The
report carries `tailscale.peers_by_name.<name>` with `present`, `online`,
`key_expiry`, `days_until_key_expiry`, `key_expiry_disabled`, `expired` and
`key_expiry_warning_ok`/`key_expiry_critical_ok`, plus the all-peer booleans
`summary.peer_key_expiry_warning_ok`/`_critical_ok`. Disabled expiry is fine;
an expired key fails both; a peer missing from the netmap (or matched twice)
fails only the warning. Peers never enter `overall_ok` or the endpoint schema.
A Nyxmon target with the same `watched_peers` gets, after its own key rules,
a critical and a warning rule per peer, so an alert names the device.

`deploy_tailscale_nyxmon` implements the dedicated original SQL upsert, with
credentials bound exactly to prepared endpoint targets. It updates only type,
URL, interval and check data. Existing disabled/status/processing/schedule
columns remain untouched even when configuration changes. It never retires
other checks or re-enables a disabled check. A missing optional database skips;
permission, schema and I/O failures refuse writes. Check uses SQLite read-only
mode and emits no row, credential or verifier contents.

`deploy_tailscale_backup` preserves the original timestamped state/config/dropin
layout, gzip archive, latest links, shallow archive permission repair and optional
controller fetch. Backup is intentionally managed and reads identity material.
The declared operator destination defaults to `~/backups/tailscale`; there is no
workspace restriction. Controller directory0700/archive0600 and a unique remote
0700 directory/0600 login-user handoff avoid pyinfra3.10's sudo download `chmod +r`
copy. Transfer cleanup runs after failure as well as success; uncertain cleanup
must retain the writer slot. The backup preserves the original hot-rsync
consistency limit; it does not claim an application-atomic identity snapshot.

The original ordinary backup default is `prefix="manual"`, while restore
requires an inventory-host filename prefix. Keep that limitation explicit:
`just backup tailscale macmini macmini` creates a host-prefixed archive for
`just restore-tailscale-manual latest macmini`. A differently-prefixed newest
archive makes the original `latest` policy refuse, rather than silently choosing
another snapshot. Explicit wrong-host archives always refuse. Host-bound latest
selection and aligning legacy defaults remain a separate bounded follow-up.

`deploy_tailscale_manual_restore` is explicitly for a manual LAN/out-of-band
connection. Ordinary restore remains excluded from metadata dispatch because
stopping tailscaled over Tailnet would sever the connection. Validate host prefix,
archive integrity, native rsync availability and member/path safety before
stopping the daemon. Staging admission requires trusted root-owned ancestors;
creation walks directory descriptors with no-follow opens and fd metadata
updates, refusing a precreated unprivileged `/tmp` entry before any change. Extract in
private staging, then stop, restore original paths without deleting unrelated
state, and apply the requested original start/restart and optional private-file
up policy. Failure after stop preserves partial state and fails; there is no
automatic repair/replay. Never treat a successful synthetic copy/service-control
test as production identity or physical-network qualification.

`deploy_tailscale_remove` requires the original explicit removal confirmation.
It preserves original stop/disable then best-effort logout ordering and the
separate skip_logout flag. Logout after stop can fail, so online authorization
revocation is not attested. The actual1.104.2 vendor postrm deletes state on dpkg
purge: default `purge_state=False` therefore removes the package without purge;
true explicitly purges. This corrects the source role's unconditional purge,
which contradicted its state-preservation flag. Repository resources are removed;
state/sysconfig/dropins are explicitly removed only on requested purge. Existing
metrics consumers follow the original lifecycle contract and are not silently
redefined as part of package removal.

Owned fixture capability/component proofs, source provenance, installed-artifact
proof and inventory qualification are distinct. These APIs alone do not attest
real inventory, physical interfaces, hardware, all lifecycle routes or owner
acceptance. No backup/restore/removal demonstration on inventory is implied.

At the API level, create the backup with `TailscaleBackupConfig(prefix=<inventory_name>)`
so the strict restore host prefix matches `TailscaleManualRestoreConfig(inventory_name=...)`.
The `just backup` and `just restore-tailscale-manual` examples above are recipes in
the external **ops-control** consumer, not this package’s justfile.
