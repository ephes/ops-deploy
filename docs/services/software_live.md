# software_live

`SoftwareLiveConfig` and `deploy_software_live` deploy the released Rust software
observation program `software-live`, its authenticated HTTP endpoint and collection timer,
with the original operational policy, state format and units. The shared
`nyxmon_checks.py`, filter and six templates are copied from the ops-library S12 change
without modification. No software upgrade, package refresh or reboot job is introduced.

The Python program was retired (ops-library `rust/software-live/PLAN.md` S12, after the
7-day soak of the Rust port on all four hosts): the base units run
`releases/<version>/software-live` directly, `impl` accepts only `"rust"` (kept so
existing inventories stay valid; anything else is refused before any operation) and
`rust_version` is required. `python3-apt` is no longer in the default `packages`; it is
not uninstalled. A deploy on a host that still has the earlier layout removes the two
`impl.conf` drop-ins (and their directories only when empty, so a foreign drop-in stays)
after the candidate validated and before the base units are rewritten, so the units
switch over in one daemon reload and restart. The deployed `software_live.py` and its
`__pycache__` are removed only after the running release is verified, before the pins
move. Going back to Python means reverting the S12 change.

```python
from ops_deploy.services.software_live import SoftwareLiveConfig, deploy_software_live

config = SoftwareLiveConfig(
    secrets="secrets/software-live.yml",
    auth_user="monitor",
    bind="tailscale",
    policy={
        "host": "example",
        "os": {"expected_id": "ubuntu", "desired_cycle": "24.04", "product": "ubuntu"},
        "postgresql": {"expected": False},
        "traefik": {
            "expected": False,
            "unit": "traefik.service",
            "binary_path": "/usr/local/bin/traefik",
            "desired_version": None,
        },
    },
)
# secrets supplies endpoint_password; keep it out of inventory and command arguments.
deploy_software_live(cfg=config, secrets=secrets)
```

## Collection and verification

The accepted convergence change is deliberate: collection runs when a managed program,
unit, drop-in, policy, endpoint configuration or implementation changes, or when
`state.json` is missing or its `generated_at_epoch` is outside the 30-minute freshness
window. A current fresh deploy verifies the selected running implementation and performs
anonymous/authenticated HTTP checks without requesting another collection. When collection
is needed, it waits for an existing collector to finish, starts the real collector and
requires the state mtime to advance. A failed inspection does not guess that state is missing.

For production verification, the authenticated response must report integer schema version 2,
the configured host and JSON true for `summary.fresh`, `os.observed` and `postgresql.observed`.

The former Ansible role requested a collection on every invocation and reported it
as unchanged even when it rewrote observation state.
The existing timers retain their original schedules. Timer activity can naturally update
observations independently of deployment; qualify strict repeats in an idle observation
window and distinguish naturally changing state from deployment actions.

Defaults retain `/etc/software-live`, `/var/lib/software-live`,
`/usr/local/lib/software-live`, user/group `metrics`, port 9110, collection schedule
`*:0/15`. Directory paths must name dedicated software-live
directories. Existing private orchestration forces its host policy, Tailscale bind,
credentials and optional publisher export. The endpoint health contract retains the original
private playbook's literal port 9110 even if the role endpoint port is overridden.

## Rust release, rollback and shadow

Set `rust_version` and `rust_sha256` keyed by the variants of your hosts:
`ubuntu24.04`, `ubuntu26.04` (from release 0.1.4 on) or `debian13`; for a host that
moves from one to another see [Host release upgrades](#host-release-upgrades). The
released archive contains `software-live`, `software-live-apt`, `LICENSE`
and `LICENSE.GPL-3.0`; it is downloaded from the ops-deploy release
`software-live-v<version>` (`rust_release_url` overrides the URL; the source and
release build are in `rust/`, see [Rust binaries](../rust.md)). A controller-local archive is also supported. Release installation,
validation, pinning and pruning reuse the existing Rust release helper. Production
ownership remains root; the Ansible role's unprivileged owner/group fixture knobs are
not exposed as production configuration.

Invalid release inputs (variant, version, checksum, a missing controller archive) are
refused before any operation. Rollback is Rust to Rust. After a deploy whose
verification failed no pin moved, so redeploy the version in `releases/.pins/software-live`
(the version last verified live). After a successful deploy of a release that later
misbehaves, deploy the version in `releases/.pins/software-live.previous`, which pruning
always keeps (absent on a host whose production version never changed).
No pin moves and no release is pruned before implementation verification. Current and
previous production pins, shadow pins, loaded unit commands, process executables and
cgroup children protect live releases. An unknown live state skips pruning.

`rust_shadow=True` retains the original Rust shadow collector/timer and loopback endpoint
on port 9119 (`*:7/15`). The shadow endpoint serves production state; shadow collection
writes its own state. `compare_software_live_shadow` is a separate final stage so an
optional comparison failure cannot hold back verified production checks. Turning shadow
off removes only its units, configuration and shadow state before unpinning it.

The comparison reads production immediately before and after the shadow request. All three
responses must carry exactly two metadata fields: a finite numeric `age_seconds` and a
positive integer `max_age_seconds`. Only the measured age may differ between the shadow
and the matching production observation.

### Host release upgrades

A release is installed by version alone (`releases/<version>`), and an installed
version is never replaced by another archive. `software-live-apt` links the
distribution's `libapt-pkg`, so the archive of the old system does not work after the
upgrade: `software-live` still runs, but its APT data fails. Therefore:

1. Before the upgrade, pin a version whose archive exists for the new system, with the
   checksums of both variants, and do **not** deploy this version to the host yet. If
   `releases/<version>/.archive-sha256` already exists there, use a newer release.
2. Upgrade the host, then deploy. It installs the new variant's archive beside the old
   release.
3. Roll back only to a version that was installed after the upgrade.
   `releases/.pins/software-live.previous` still names the last one from before it, and
   a deploy of that version is refused because the installed archive is the old
   system's. Until a second release exists for the new system there is no working
   rollback; repair forward.

If only one usable version exists and the host already has it, remove its directory by
hand after the upgrade, with the software-live units stopped, and deploy again.

## Check registration and removal

`SoftwareLiveNyxmonConfig` takes an explicit list of verified host IDs/URLs.
`deploy_software_live_nyxmon` reads only those named rows, then invokes the existing
installed `nyxmon_checks.py` only if their owned fields or disabled state differ.
A new check is idle. An update re-enables it and resets `next_check_time` to zero while
preserving status and processing metadata. A current row is left unchanged. These are
software-live's original semantics, distinct from the OS apt check helper.
SQLite readers can still affect WAL/SHM bookkeeping; read-only SQL is not a global zero-I/O
claim. Actual inventory evidence must stay limited to declared operational rows and database
metadata rather than reading unrelated rows or hashing a real database body.

`remove_software_live(SoftwareLiveRemoveConfig())` stops/removes the six units, any
production drop-ins of earlier deploys, configuration, programs/releases and shadow state. It retains production state
unless `remove_data=True`. Orchestration disables the corresponding Nyxmon check on its
monitoring host before stopping the endpoint. Removal uses the same dedicated path validation.
Daemon reload is conditional on actual unit/resource removal.

## Qualification status

The S12 change replaces the native phases for Python/Rust switching and the Python
rollback with an S12 upgrade phase and a refused invalid release; its native run is
pending. The Ansible coexistence phase (the ops-library role run between two pyinfra
repeats) was removed from the harness on 2026-11-16, when the last Ansible use left
ops-deploy; no host runs the role. The record below is the qualification of the pre-S12
implementation.

Inventory engine selection has not changed. Tests include actual operations, owned SQLite
semantics, source hashes and independently rendered Ansible files from exact `cf3a0c74`.
The [owned native run](https://github.com/ephes/ops-deploy/actions/runs/40609646598) passed
both Ubuntu 24 Python and Debian 13 Rust 0.1.1 legs at implementation `5799bc457d66`.
Each leg exercised 33 phases, including 16 healthy repeats with zero managed operations,
zero uploads and exact protected snapshots. All 640 installed source resources matched
that Git commit, with a noneditable installation. Both legs exercised implementation
switching, authenticated shadow comparison, credential rotation, stale/missing-state
collection, owned Nyxmon create/reenable/disable and data-preserving/explicit-data removal.

The deliberate invalid-shadow fault performed five real Python rollback operations before
rejecting the optional shadow release: two drop-ins were removed, systemd reloaded and the
endpoint/timer restarted. Pins stayed unchanged. This fault is not a zero-change phase.
The original Ansible role succeeded in the same fixture and rewrote observation state as
expected; its collection behavior is distinct from the new freshness gate.

Debian uses an isolated systemd userspace guest and shares the Ubuntu runner kernel.
All fixture data and credentials were synthetic; no inventory data, credentials or sockets
were mounted. No upgrade or reboot job was run. Owned SQLite rows and main-database bytes
were strict, with sidecar bookkeeping observed separately. The [full CI matrix](https://github.com/ephes/ops-deploy/actions/runs/40609646540)
also passed at the same implementation. Inventory qualification subsequently passed with the same software runtime in
the composed immutable `5caf929` controller. Normal default first/repeat each
completed 39 operations with zero managed changes/uploads. The four-host fleet
first completed 156 operations with only a declared policy write and its
observation collector (two managed operations, one upload); the fleet repeat
completed 156 operations with zero managed changes/uploads. The policy update
matched an already installed application version; binaries, application PIDs,
packages and other protected configuration stayed unchanged. Existing warning
baselines were retained.

The policy-triggered collector was a declared managed execution. Separate
background or unattributed observation changes and real monitoring database
metadata were recorded without reading database bodies or unrelated rows. The
real database main-file mtime changed between phases, while each observer's own
before/after metadata matched and sidecars were absent. Causal attribution is
unproven; this qualification does not claim global zero I/O or a fully updated
fleet.
