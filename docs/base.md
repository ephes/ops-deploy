# Base deploys

`ops_deploy.base` ports the base/bootstrap roles of ops-library. Each is a
typed config plus a `@deploy` function. Some are run on their own against a
host (hostname, unit masks, headless mode, the Echoport remote command guard, journald, shell basics, authorized keys,
SSH guard, dpkg foreign architectures, stale binary restart, unattended upgrades, IPv4
options drop, remote LUKS unlock, boot-visible i915, external bind storage, NFS client mounts, tlshd, default qdisc, interface name pins), the others
are steps a service deploy calls (uv, Node.js):

```python
from ops_deploy.base import HostnameConfig, deploy_hostname

deploy_hostname(HostnameConfig(hostname="web-1"))
```

They are deploys, not shared helpers, so they live outside the size-capped
helpers/ops/core layer ([development](development.md#size-cap-on-the-shared-layer)).
The configs reject unknown keys and are frozen, like service configs, but they
do not derive from `BaseServiceConfig` and carry no secrets, with one
exception: `TlshdConfig.private_key`, a `SecretStr` that is only ever written
with `secret_file`. Everything they
check (OS, architecture, installed versions, unit states) is read while
planning, so `--dry` shows the real plan and a converged host reports no
change.

| Module | Role | Config | Deploy |
|---|---|---|---|
| `hostname` | `hostname_set` | `HostnameConfig` | `deploy_hostname` |
| `headless_mode` | `headless_mode` | `HeadlessModeConfig` | `deploy_headless_mode` |
| `systemd_unit_masks` | `systemd_unit_masks` | `SystemdUnitMasksConfig`, `UnitMask`, `RootExcludedUserUnit` | `deploy_systemd_unit_masks` |
| `journald_config` | `journald_config` | `JournaldConfig` | `deploy_journald_config` |
| `ssh_authorized_keys` | `ssh_authorized_keys_manage` | `SshAuthorizedKeysConfig`, `AuthorizedKey` | `deploy_ssh_authorized_keys` |
| `ssh_authorized_key_entries` | none (pyinfra only) | `SshAuthorizedKeyEntriesConfig`, `AuthorizedKey` | `deploy_ssh_authorized_key_entries` |
| `echoport_command_guard` | `echoport_remote_command_guard` (impl `python`, `shadow`, `rust`; `confirm_live.yml`) | `EchoportCommandGuardConfig`, `EchoportGuardConfirmConfig` | `deploy_echoport_command_guard`, `deploy_echoport_command_guard_confirm` |
| `uv_install` | `uv_install` | `UvInstallConfig` | `deploy_uv_install` |
| `nodejs_install` | `nodejs_install` | `NodejsInstallConfig` | `deploy_nodejs_install` |
| `shell_basics` | `shell_basics_deploy` | `ShellBasicsConfig` | `deploy_shell_basics` |
| `ssh_guard` | `ssh_guard_deploy` | `SshGuardConfig` | `deploy_ssh_guard` |
| `dpkg_arch_remove` | `dpkg_arch_remove` | `DpkgArchRemoveConfig` | `deploy_dpkg_arch_remove` |
| `stale_exe_restart` | none (pyinfra only) | `StaleExeRestartConfig`, `StaleExeUnit`, `StaleExeHttpProbe` | `deploy_stale_exe_restart` |
| `unattended_upgrades` | none (new) | `UnattendedUpgradesConfig` | `deploy_unattended_upgrades` |
| `ip_options_drop` | none (pyinfra only) | `IpOptionsDropConfig` | `deploy_ip_options_drop` |
| `remote_luks_unlock` | `remote_luks_unlock` | `RemoteLuksUnlockConfig` | `deploy_remote_luks_unlock` |
| `boot_visible_i915` | `boot_visible_i915` | `BootVisibleI915Config` | `deploy_boot_visible_i915` |
| `external_bind_storage` | none (result of `host_storage_migrate`) | `ExternalBindStorageConfig`, `BindSource`, `EngineBinds` | `deploy_external_bind_storage` |
| `timer_schedules` | none (pyinfra only) | `TimerSchedulesConfig`, `TimerSchedule` | `deploy_timer_schedules` |
| `private_paths` | none (pyinfra only) | `PrivatePathsConfig` | `deploy_private_paths` |
| `tlshd` | none (new) | `TlshdConfig` | `deploy_tlshd` (`tlshd_operations` inside another deploy) |
| `nfs_client_mount` | none (new) | `NfsClientConfig`, `NfsClientMount`, `NfsHostsEntry` | `deploy_nfs_client_mount` |
| `default_qdisc` | none (pyinfra only) | `DefaultQdiscConfig` | `deploy_default_qdisc` |
| `interface_name_pins` | none (pyinfra only) | `InterfaceNamePinsConfig`, `InterfaceNamePin` | `deploy_interface_name_pins` |
| `darwin_log_trim` | none (new, macOS) | `DarwinLogTrimConfig` | `deploy_darwin_log_trim` |
| `cpu_tcc_offset` | none (pyinfra only) | `CpuTccOffsetConfig` | `deploy_cpu_tcc_offset` |

Field names follow the role variables without the role prefix
(`headless_mode_apply_now` is `apply_now`). Defaults are the role defaults
unless noted below.

## hostname

`hostname` (required; letters, digits, `.`, `_`, `-`, not starting with a
symbol). On Linux, runs `hostnamectl set-hostname` when `uname -n` differs.
On Darwin, compares `HostName`, `ComputerName` and `LocalHostName` through
`scutil`; if any differs it sets all three like Ansible's Darwin strategy.
The Bonjour name uses that strategy's scrub transformation (dots removed,
underscores replaced with hyphens, repeated hyphen pairs removed).
An unchanged native deployment writes no files and issues no setter command.

The role defaults to the inventory host name; callers must pass the intended
machine name explicitly when an inventory alias differs. Native operations
use the caller's existing privileged connection or standard sudo context;
this API does not provision SSH access or alter login policy.

## headless_mode

| Field | Default | |
|---|---|---|
| `default_target` | `multi-user.target` | must end in `.target` |
| `display_manager_service` | `""` | e.g. `gdm3`; a name without suffix is a `.service` |
| `disable_services` | `()` | more units to disable |
| `apply_now` | `True` | also stop them now |

Fails on a host whose PID 1 is not systemd, and on a unit systemd does not
know (as the role's `systemd_service` does). Unit state is read per requested
name, so an alias such as `gdm3` (for `gdm.service`) is handled. A `static`
unit is stopped but not disabled (there is nothing to disable).

## systemd_unit_masks

| Field | Default | |
|---|---|---|
| `units` | `()` | `UnitMask(unit=..., reason=...)`; the unit needs its type suffix |
| `unmask` | `()` | units to unmask (must not also be in `units`) |
| `stop_now` | `True` | stop a running unit before masking it |
| `reset_failed` | `True` | clear a `failed` state left on a masked unit |

A unit already masked persistently and not failed is left alone (a
`masked-runtime` unit still gets the persistent mask). A unit that is running is
stopped (a failing stop is ignored, as in the role), masked and its failed
state cleared; one that is in the failed state gets `reset-failed`.
`systemctl mask` (and so the deploy, like the role) fails for a unit whose
file lives in `/etc/systemd/system`; masking is for packaged units.

### User units root's user manager must not start

| Field | Default | |
|---|---|---|
| `root_excluded_user_units` | `()` | `RootExcludedUserUnit(unit=..., reason=...)`: a user unit (`systemctl --user`) with its type suffix; `reason` is one line |

The unit name may not start with a dot, and its name before `@` (or before the
type) may not end in `-` (`worker-.service`, `worker-@.service`): systemd would
also apply such a drop-in to other units, such as `worker-api.service` or the
instance `worker-helper@x.service`. A template
(`name@.service`) covers all its instances. Stale drop-ins are found with
`find -H` (a symlinked `/etc/systemd/user` included).

Each entry gets a drop-in `/etc/systemd/user/<unit>.d/ops-deploy-not-root.conf`
(`root:root 0644`, directory `0755`) with `ConditionUser=!root`. Root's user
manager then skips the unit; every other account's user manager starts it as
before. An entry dropped from the list has its drop-in removed (and the
`.d` directory, when empty) on the next deploy: the deploy owns every file of
that name in a `<unit>.d` directory of `/etc/systemd/user` whose unit name it
accepts, and leaves any other file alone. A converged host changes nothing.

The deploy does not reload any user manager. A change takes effect when root's
user manager next starts: it starts with a root login and stops about 10 s
(`UserStopDelaySec=`) after the last root session ends, unless root lingers
([`root_linger`](#root-linger)).
The deploy's own SSH session keeps it running until then. To apply it to a
manager that stays up (lingering, or overlapping logins), reload it:
`systemctl --user -M root@ daemon-reload`. The condition is only checked when a
unit starts, so stop a newly excluded unit that is already running:
`systemctl --user -M root@ stop <unit>`.

Use it for packaged user units that fail under root. Example: on Ubuntu,
`pipewire.service`, `pipewire.socket` and `pipewire-pulse.*` already carry
`ConditionUser=!root`, but `wireplumber.service` and `filter-chain.service`
are bound to `pipewire.service` (`BindsTo=`). With every root SSH login they
log `Dependency failed` and three more lines each. With the drop-in they are
skipped like PipeWire itself (one info line each, no warning).

### Root linger

| Field | Default | |
|---|---|---|
| `root_linger` | `None` | `True`: `loginctl enable-linger root`; `False`: `loginctl disable-linger root`; `None`: not looked at |

systemd starts root's user manager with a root login and stops it about 10 s
after the last session ends. On a host with hundreds of short root SSH logins
a day every one of them costs a manager start (about 100 journal lines and a
slower login). With `root_linger=True` the manager starts at boot and stays
up. Before enabling it, compare what the manager starts by itself
(`systemctl --user -M root@ list-dependencies default.target`, `list-timers`)
with what root should run all day; `root_excluded_user_units` keeps single
units out. A changed drop-in then needs the `daemon-reload` above, and a newly
excluded unit that is running a `stop`: no logout ends it any more.

The deploy applies linger after the drop-ins and changes nothing when
`/var/lib/systemd/linger/root` already matches. To go back, set `False`:
dropping the field leaves the host as it is.

## journald_config

| Field | Default | journald key |
|---|---|---|
| `state` | `present` | `absent` removes the drop-in |
| `dropin_path` | `/etc/systemd/journald.conf.d/60-ops-library.conf` | a `*.conf` file directly in that directory |
| `storage` | `persistent` | `Storage=` (`persistent`, `volatile`, `auto`, `none` or empty) |
| `system_max_use`, `system_keep_free`, `system_max_file_size` | `""` | `SystemMaxUse=` etc.: a byte count with an optional `K`..`E` suffix (`16G`, `1.5G`) |
| `system_max_files` | `""` | `SystemMaxFiles=`: a non-negative integer (`0` turns the limit off) |
| `max_retention_sec`, `max_file_sec` | `""` | `MaxRetentionSec=`, `MaxFileSec=`: a systemd time span (`21day`, `1w 2d12h`) |
| `extra_settings` | `{}` | further `[Journal]` keys in the given order; booleans render as `yes`/`no` |
| `restart_on_change` | `True` | restart journald (and flush) when the drop-in changed |

Writes one drop-in, `root:root 0644` in a `root:root 0755` directory,
byte-identical to the role's template (including its `# Managed by Ansible`
header), so taking a host over from the role rewrites nothing and restarts
nothing. An empty setting writes nothing for its key. Size and age limits are
whatever the caller passes; the deploy never vacuums or deletes journal
files itself (journald does, at the restart or the next rotation, when a
lower limit is applied).

journald has no reload. As with the role's handlers, `systemctl restart
systemd-journald` runs only when the drop-in was written, changed owner or
mode, or was removed, and `journalctl --flush` follows only a written drop-in
with `storage="persistent"` (it moves a journal that lived in `/run` to
`/var/log/journal`). A converged host gets neither: the running journald keeps
its PID. A read-only check then requires `systemctl is-active
systemd-journald` to print `active` (reported separately, see
[read-only checks](concepts/helpers.md)). Hosts whose PID 1 is not systemd are
refused.

A symlink at the drop-in path is replaced by the regular file (present) or
unlinked (absent), never followed, as the role's `template` and `file:
state=absent` do; its target is left alone. Anything else at the path (a
directory, FIFO, socket or device), or a drop-in directory that is not a
directory (a symlink included), is refused before any change, where the role
would write into the directory, delete a directory tree or follow the link.
The file types are read with `stat` in the C locale, so a host with a
non-English locale is handled the same way.

Values are checked when the config is built, before any operation, with the
role's patterns and only for `state="present"`, as in the role: with
`state="absent"` the settings are dropped unchecked (they are not used), while
`dropin_path` is still checked. Numbers from YAML (`system_max_files: 2000`)
are accepted as their text. Two deliberate differences: a value or extra key
ending in a newline (which the role's Python `$` lets through) is refused, and
so is a control character in `dropin_path`. Extra values are written literally
(Ansible would first expand Jinja in them). An extra key that a field already
covers (`SystemMaxUse`) is refused, as in the role.

## ssh_authorized_keys

| Field | Default | |
|---|---|---|
| `user` | `root` | |
| `group` | the user's name | |
| `home` | `/root` or `/home/<user>` | |
| `entries` | required, at least one | `AuthorizedKey(key, comment="", key_options="")`, each on one line |

Owns the **whole** `~/.ssh/authorized_keys` file: keys not in `entries` are
removed. An empty key list (or a blank key) is refused when the config is
built, so the deploy can never write a file without keys. The content is byte-identical to the role's template (including its
`# Managed by Ansible` header), so matching files from the former role are kept. The file
is installed with [`secret_file`](concepts/operations.md) (stdin, temp file,
rename) although keys are public: the rename means an interrupted run never
leaves a truncated file that locks the operator out. The role's
`ssh_authorized_keys_manage_enabled` switch is not ported: do not call the
deploy instead.

## ssh_authorized_key_entries

| Field | Default | |
|---|---|---|
| `user` | required | owner of `.ssh` and the file |
| `group` | required | `staff` or `wheel` on macOS, not derived |
| `home` | required | `/root`, `/var/root`, `/Users/<user>`, ... |
| `present` | at least one | `AuthorizedKey(key, comment="", key_options="")` |
| `absent` | `()` | key lines; options and comment are ignored |
| `allow_empty_present` | `False` | `True` allows an empty `present` |

Changes only the given keys in `<home>/.ssh/authorized_keys` and keeps every
other line, unlike `ssh_authorized_keys`, which owns the whole file. Lines are
matched by key material (key type and base64 blob), never by comment or
options. A `present` key is appended when missing and rewritten in place when
its options or comment differ; further lines with the same key are dropped. Every
line with an `absent` key is removed. All other lines (forced-command keys
other deploys install, comments, the `# Managed by Ansible` header, blank and
unparsable lines, CRLF line ends, a missing final newline) stay byte for byte.
Fields are split on spaces and tabs only and lines on LF only, as sshd reads
them. Removal fails closed: a non-comment line that is not attributed to an
`absent` key but still contains its base64 blob (ignoring non-base64 bytes,
which sshd's decoder skips) refuses the run before anything is written.
A key both present and absent, the same key twice in `present` and an empty
`present` are refused when the config is built. `allow_empty_present=True`
is for an account that is meant to keep no managed key (ops-control
`user_keys`: retired keys removed without a replacement): only the `absent`
keys are removed, other lines stay, the file may end up empty, and a missing
file stays missing (no `.ssh` is created).

The file is read once while planning (base64, so every byte survives), merged
on the controller and installed with [`secret_file`](concepts/operations.md):
atomic, 0600, `user`:`group`, and no change when content, owner and mode
already match. `.ssh` is ensured 0700 with the same owner. A symlink, a
non-regular or an unreadable file is refused. Linux and macOS; nothing
assumes `/root`.

Not done here: proving that the host stays reachable before keys are removed
(log in with a surviving `present` key over a fresh connection first, and never
remove the key of the connection in use) and serialising concurrent runs
(take the shared deploy lock before the file is read). Callers own both; in
ops-control that is the `controller_keys` service (deploy-controllers plan,
slice 4).

## echoport_command_guard

| Field | Default | |
|---|---|---|
| `path` | `/usr/local/sbin/echoport-remote-command-guard` | the Python guard |
| `policy_path` | `/etc/echoport/remote-command-guard.json` | its policy |
| `python` | `/usr/bin/python3` | must exist on the host |
| `impl` | `python` | who decides: `python`, `shadow` or `rust` |
| `rust_version` | `""` | the Rust guard release to install (empty: none) |
| `rust_sha256` | `""` | sha256 of its archive (required unless `rust_local_archive`) |
| `rust_local_archive` | `None` | an archive on the controller (dev and tests) |
| `rust_install_root` | `/usr/local/lib/echoport-command-guard` | `<root>/<version>/echoport-command-guard` |
| `rust_keep_versions` | `3` | newest versions the confirm step's prune keeps |
| `policy` | `{}` | what the Echoport remote runners may do (role README) |

The forced-command guard of the deploy@macmini backup key, as the former role installed
it. `deploy_echoport_command_guard` is the role's main tasks, in their order:

1. The Python guard (a verbatim copy of the role's
   `files/echoport-remote-command-guard.py`, shipped as
   `base/files/echoport_remote_command_guard.py.txt` and checked by the drift
   test) at `path`, root:root 0755, with every `impl`: it is the rollback target
   and what `shadow` execs. Then the policy directory, root:root 0755.
2. With `rust_version` set, the role's `rust.yml`: the release through
   `ops_deploy.helpers.rust_release.install_release` (verified download or the
   local archive, exact members, root:root, `--version` as nobody), then a host
   check (`base/files/echoport_rust_guard_check.py`): every component of the
   binary's path exists, is no symlink, belongs to root and is neither group- nor
   world-writable; the binary, its version directory and the install root are
   root:root 0755; and the Rust guard's `--check-policy` accepts the policy about
   to be installed (a root-only scratch copy, removed afterwards). A set version
   is installed even with `impl: python`, so a switch is quick. No pin moves and
   no version is deleted here.
3. The policy, rendered like Ansible's `to_nice_json` (sorted keys, four
   spaces, ASCII escapes) plus a final newline, root:root 0644. It is checked
   twice before it replaces the live one: while the config is built, by the same
   guard code on the controller (unknown keys, wrong types and anything the
   guard's `Policy.from_dict` refuses fail before any host is touched), and on the
   host, where it is uploaded next to the live file
   (`<policy_path>.ops-deploy-new`) and moved over it only when the installed
   Python guard's `--check-policy` accepts it (the role's `validate:`); a refused
   copy is deleted and the deploy fails. A converged host reports no change.

Rollback independence (`rust/echoport-command-guard/PLAN.md` 6.2):
with `impl: python` every Rust step only warns. Unusable Rust inputs (a version
that is no release version, an install root that is not a plain normalised
path, `rust_keep_versions` below 1) skip the Rust steps with a warning; a
rejected release or a failed check is an ignored error and the deploy goes on.
With `shadow` or `rust` the config refuses those inputs (and a missing version or
checksum), and a rejected release or a failed check stops the deploy before the
policy and, in the caller, the key's line are written.

`EchoportCommandGuardConfig.forced_command()` is the `command="…"` value of the
key's line (the role's `echoport_remote_command_guard_forced_command`):

- `python`: `<python> -I <path> <policy_path>`;
- `shadow`: `<bin> --shadow <policy_path> <python> -I <path> <policy_path>` (the
  Rust guard logs its decision, then execs the Python guard, which decides);
- `rust`: `<bin> <policy_path>`,

with `<bin>` = `<rust_install_root>/<rust_version>/echoport-command-guard`.

`deploy_echoport_command_guard_confirm(EchoportGuardConfirmConfig(guard=…,
public_key=…))` is `confirm_live.yml`. Run it only after the key's line was
written and a probe went through it, for every `impl` (the rollback to `python`
included). It reads root's `authorized_keys` while planning (never printed) with
`live_state`, the role's `echoport_guard_live_state` filter (ops-library
`plugins/filter/echoport_guard.py`, vendored as
`base/files/echoport_guard_live_state.py.txt`):

1. The pinned key must have exactly one line, carrying exactly the forced
   command, and with `shadow` or `rust` the binary it names must report
   `echoport-command-guard <rust_version> (`; otherwise the deploy fails before
   any pin moves.
2. Protected from the prune: every version any line names as
   `<root>/<version>/echoport-command-guard` (the configured and the resolved
   root), plus `rust_version`. Another mention of the root, an unreadable file
   or a root `realpath` cannot resolve make the live state unknown, and the
   prune deletes nothing.
3. The pin of the consumer `echoport_remote_command_guard` moves:
   `shadow`/`rust` pin `rust_version` (the old pin becomes the `.previous` pin);
   `python` removes the current pin and keeps it as the rollback pin.
4. The prune keeps `rust_keep_versions` newest versions, every pinned version and
   the protect list; it never runs after a pin that failed.

With `python` steps 3 and 4 only warn. Without the install root nothing is pinned
or pruned. `forced_commands_for_key(content, public_key)` is the `commands` part
of `live_state` for callers that only check the line.

`EchoportCommandGuardConfig.scratch_forced_command()` is the line of the
optional restore scratch key (`<python> -I <path> --restore-scratch
<policy_path>`, the role's `echoport_remote_command_guard_scratch_forced_command`):
the same guard and policy, allowing only a scratch restore's commands inside
`<root>/.restore-scratch-*` (ops-library role README, "Restore scratch mode").
Only the Python guard has that mode, so the scratch line runs the Python guard
with every `impl` (it is installed with every `impl` until the hosts retire it,
PLAN.md S12): `shadow` and `rust` change only the pinned deploy key's line. The
Rust guard has no scratch mode; retiring the Python guard needs that port first.

Writing the key's line (`ssh_authorized_key_entries`), the tailnet route on
macmini and the probes through the new line belong to the caller (ops-control).

`ops_deploy.helpers.rust_release`: `pin_release` and `prune_releases` take
`soft=True` (a failure is reported, the deploy goes on, no second probe);
`pin_release` returns its planning probe's output and its operation, and a step
in `after` that did not succeed (such as a failed soft pin) skips the prune.

## uv_install

| Field | Default | |
|---|---|---|
| `version` | `0.14.0` | change together with `checksums` |
| `checksums` | the role's sha256 for x86_64 and aarch64 Linux | keyed by release target |
| `install_dir` | `/usr/local/bin` | not `/` |
| `owner`, `group` | `root` | |
| `update_existing` | `True` | replace another installed version |
| `force_reinstall` | `False` | |
| `darwin` | `False` | explicitly select the native Darwin branch |
| `aliases` | `()` | Linux only: approved compatibility paths (`UvAliasConfig`: `path`, `binary` `uv`/`uvx`, optional `replace_sha256`, `replace_owner` default `root`) |

On Linux, `uv` and `uvx` are checked independently. The pair is installed
when either is missing, a symlink, another version (with `update_existing`)
or `force_reinstall` is set, and also when either is owned by someone other
than root/`owner`, writable by group or others, or not executable. Such a
file is never run, not even for `--version`: fresh bytes are renamed over it.
A directory or other non-regular file at `uv`/`uvx` fails the deploy. Nothing
is ever downgraded: a consistent installed pair newer than `version` (a stale
controller pin, or a service such as metube pinning an older uv than the
host's shared one) is kept as it is, and a newer pair that would need a
reinstall (one half missing, untrusted or another version, or
`force_reinstall`) fails the deploy instead. Home Assistant's own
`install_uv` pre-check follows the same trust and no-downgrade rules. One shell step downloads the release archive into a private
temp directory with `curl`, checks the sha256, unpacks it, renames `uv`/`uvx`
into place, and fails unless both report `version`. `curl` is installed with
apt first when missing. A kept pair still gets `owner`/`group` and mode
`0755` back on every run, without a download.

`aliases` turns explicitly named legacy paths into root-owned links to the
canonical `uv`/`uvx`, after the pair is current. It is not a discovery
pattern. The directory holding an alias must exist, be root-owned and not
group/other-writable. A link there that already points to the canonical
binary and is owned by root is left alone; any other link fails the deploy.
A regular file there is replaced only when its owner is `replace_owner` and
its sha256 is `replace_sha256`, and it is moved aside to `<path>.<timestamp>`
(pyinfra's `force_backup`), not deleted. Every other file, and a directory,
fails the deploy before any change. Aliases cannot be combined with `darwin`,
and must differ from each other and from the canonical and staging paths.
The default path and commands remain Linux-only. `darwin=True` explicitly
selects the native Darwin installer; callers must supply the selected native
version, matching `aarch64-apple-darwin`/`x86_64-apple-darwin` checksums, and the
native ownership (normally `root:wheel`); each Mac application caller selects
its own version (the smoke fixtures keep 0.13.5). The Linux default is
`0.14.0`.
The Darwin branch uses the target's `/usr/bin/python3`, verifies the archive
and both staged executables before publication, and retains the installed
binaries when validation fails. An already-current installation creates no
download, staging directory, chmod or home-directory change. It replaces legacy
binary symlinks when installation is selected; it does not convert Homebrew's
separate prefix. The role's deprecated `uv_create_symlinks`/`uv_symlink_dir`
are not ported.
Planning (`pyinfra-check`) only reads, as the former role's `--check` did
from ops-library 2.48.2 onward. A host with the pinned version plans no
change. A pending install or update shows as one install step. The port follows the
`uv_install` role as of ops-library main `540ede2b` (2.56.0).
[homelab](services/homelab.md) and [graphyard](services/graphyard.md) run it
only when their `uv` field is set.

## nodejs_install

| Field | Default | |
|---|---|---|
| `major` | `24` | NodeSource release line |
| `key_url` | NodeSource's key | `https://` only |
| `keyring`, `sources_list`, `preferences` | the role's paths | |

Installs `ca-certificates`, the NodeSource key (downloaded once), a one-line
sources list and the apt pin for `nodejs`, and installs `nodejs=<major>.*`
(after `apt-get update`, downgrades allowed) when the installed package is
not from that line. A read-only check then requires `/usr/bin/node` to be
`v<major>.x` and `npm` to run; it shows as changed on every run and is
reported separately ([read-only checks](concepts/helpers.md)). Debian-family
hosts only.

The `fastdeploy` service (like its role) writes the same sources list with a
different keyring path when Node.js is missing or too old; whichever runs
last owns the file.

## shell_basics

| Field | Default | |
|---|---|---|
| `user` | `root` | must exist |
| `user_home` | from `/etc/passwd` | |
| `shell_path` | `/usr/bin/fish` | |
| `packages` | the role's list | `extra_packages` adds more |
| `switch_shell` | `True` | `usermod -s`, after checking the shell exists on the host |
| `manage_fish_config` | `True` | `fish_extra_config` lines go into the block |
| `manage_chezmoi` | `True` | `chezmoi_version` `2.75.0`, `chezmoi_install_dir` `/usr/local/bin`, `chezmoi_checksums` |
| `apt_cache_valid_time` | `3600` | |
| `fix_resolv_conf` | `True` | `resolv_fallback_nameservers` (IP addresses) |
| `set_default_editor` | `True` | `default_editor_path` `/usr/bin/vim.basic` |

- **resolv.conf**: when `/etc/resolv.conf` lists only loopback nameservers
  (or none), it is replaced by a file with the fallback nameservers, renamed
  into place, which also replaces a symlink such as systemd-resolved's stub
  (the role's `copy` does the same). Hosts with a local resolver (Unbound on
  `127.0.0.1`) are affected exactly as with the role.
- **fish**: `~/.config/fish/config.fish` keeps everything outside the block
  between `# BEGIN ANSIBLE SHELL BASICS` and `# END ANSIBLE SHELL BASICS`
  (the former role's markers, so existing blocks are updated in place); trailing blank lines are
  not preserved.
- **bat/fd**: `~/.local/bin/bat` and `fd` link to Debian's `batcat`/`fdfind`
  when those packages are in the list (or the binaries exist).
- **chezmoi**: same download-verify-rename step as uv (installs `curl` if missing).
- **parents**: a missing `~/.local` or `~/.config` is created owned by the
  user, as the former role's `file` task did for the parents it created.
- **editor**: `update-alternatives --set editor <path>`; the path must be a
  registered alternative (vim registers `vim.basic`).
- **nested in a deploy that creates the user**: `deploy_shell_basics(cfg,
  user_planned=True)` (the `vibe_coding` deploy) plans for a `user` that an
  earlier operation of the same run creates, when `user_home` is set; the
  login shell is then switched unconditionally. Otherwise a missing user
  still fails planning.

## ssh_guard

fail2ban for sshd plus an sshd drop-in with per-source limits: the role's
two files, extended by the fix for fail2ban's CVE-2026-109786, explicit jail
keys, and checks of the running jail and of sshd's effective values.

| Field | Default | |
|---|---|---|
| `fail2ban_enabled` | `True` | `False` skips the package, service, filter override and jail |
| `fail2ban_package`, `fail2ban_service_name` | `fail2ban` | |
| `fail2ban_jail_name` | `sshd` | letters, digits, `_ . @ -` |
| `fail2ban_backend`, `fail2ban_filter`, `fail2ban_port` | `systemd`, `sshd`, `ssh` | |
| `fail2ban_maxretry` | `5` | an int (not a bool, string or float), > 0 while fail2ban is enabled |
| `fail2ban_findtime`, `fail2ban_bantime` | `10m`, `1h` | |
| `fail2ban_ignoreip` | `127.0.0.1/8 ::1 100.64.0.0/10` | empty: no `ignoreip` line |
| `fail2ban_sshd_filter_fix` | `auto` | not in the role: `auto` manages the CVE-2026-109786 filter override (below); `off` never touches `filter.d/sshd.local` |
| `fail2ban_banaction` | `""` | not in the role: `banaction` jail key; only `nftables…`/`iptables…` actions, optionally with `[parameters]`; empty leaves the packaged default |
| `fail2ban_journalmatch` | `""` | not in the role: `journalmatch` jail key, journalctl matches joined by ` + ` |
| `fail2ban_ban_only` | `False` | not in the role: `action = %(action_)s` (ban only, no mail or whois action) |
| `fail2ban_no_recommends` | `False` | not in the role: apt installs without Recommends (no whois or mail tools) |
| `sshd_dropin_enabled` | `True` | `False` skips the drop-in, checks and reload |
| `sshd_dropin_path` | `/etc/ssh/sshd_config.d/99-ssh-guard.conf` | a file below a directory |
| `sshd_service_name` | `ssh` | |
| `per_source_max_startups` | `"5"` | empty: directive left out; `None` is refused while the drop-in is enabled |
| `max_auth_tries`, `login_grace_time` | `""` | empty: directive left out |
| `max_startups` | `""` | not in the role: `start:rate:full` |
| `per_source_net_block_size` | `""` | not in the role: `<ipv4 0-32>:<ipv6 0-128>` (`32:64` groups an IPv6 /64) |
| `per_source_penalties` | `""` | not in the role: `no`, or `key:value` settings OpenSSH knows (`authfail:5m max:600`), each key once |
| `per_source_penalty_exempt_list` | `""` | not in the role: comma-separated addresses/networks |
| `password_authentication` | `None` | not in the role: `None` leaves the directive out; `"yes"` or `"no"` writes `PasswordAuthentication` |
| `kbd_interactive_authentication` | `None` | not in the role: `None` leaves the directive out; `"yes"` or `"no"` writes `KbdInteractiveAuthentication` |
| `permit_root_login` | `None` | not in the role: `None` leaves the directive out; `"yes"`, `"prohibit-password"`, `"forced-commands-only"` or `"no"` writes `PermitRootLogin` (the old spelling `without-password` is refused) |
| `timed_revert_seconds` | `0` | not in the role: `0` off; 60..3600 runs every change under a timed revert (below) |
| `sshd_remove_cloud_init_dropin` | `false` | not in the role: `true` removes cloud-init's `50-cloud-init.conf` from the drop-in's directory in the same transaction (below); needs the drop-in, `password_authentication: "no"` and `timed_revert_seconds` |

Values written into the files must not contain line breaks or other control
characters, so a value cannot add a directive of its own. The role's two
asserts (`maxretry`, `PerSourceMaxStartups`) are checked when the config is
built, each only for the enabled part.

With only the role's fields, `/etc/fail2ban/jail.d/ssh-guard.local` and the
drop-in are byte-identical to the role's templates (including the `# Managed
by ops-library ssh_guard_deploy. Do not edit.` header). The extra jail keys
follow the role's lines in the order `banaction`, `journalmatch`, `action`;
the extra directives follow `PerSourceMaxStartups`, `MaxAuthTries`,
`LoginGraceTime` in the order `MaxStartups`, `PerSourceNetBlockSize`,
`PerSourcePenalties`, `PerSourcePenaltyExemptList`, `PasswordAuthentication`,
`KbdInteractiveAuthentication`, `PermitRootLogin`. All files are `root:root 0644`, their directories
`root:root 0755`.

`password_authentication`, `kbd_interactive_authentication` and
`permit_root_login` default to `None`: no line,
so every existing configuration renders the same drop-in and the same checks
byte for byte. They change who can log in, so set them only with
`timed_revert_seconds` on a host whose only way back is SSH, and check a new
key login (and that a password login is refused) before the confirm. They are
plain directives in the drop-in: `PasswordAuthentication no` does not turn off
`KbdInteractiveAuthentication` (a PAM password prompt; set
`kbd_interactive_authentication="no"` too), and a `Match` block in the main
configuration can still set either for matching connections; neither is
checked here. sshd takes the first value it reads, so an earlier drop-in that
sets a directive wins; the `sshd -T` check fails the deploy (and removes the
drop-in) when the effective value is not the rendered one.

cloud-init writes `/etc/ssh/sshd_config.d/50-cloud-init.conf` with only
`PasswordAuthentication yes` on images built with `ssh_pwauth` (IONOS'
Debian, Ubuntu installs). It sorts before `99-ssh-guard.conf`, so it wins
over `password_authentication: "no"` and the `sshd -T` check fails.
`sshd_remove_cloud_init_dropin: true` removes that file in the same timed-revert
transaction, before the drop-in is written; either change runs the check and
the reload. The file is a managed file of the transaction (snapshotted with
content, owner and mode), so a revert puts it back, and a file that
reappears inside the window makes the transaction `superseded`. The probe
reads the file only when it is a regular file and not a symbolic link (a FIFO
would block), in one read of never more than 4097 bytes and at most 10 s, as
base64 (a failed read appends a marker starting with the byte 0xff); the
deploy refuses before any change when it is anything else, cannot be read, is
larger than 4096 bytes, holds bytes other than printable ASCII (tab, CR, LF
allowed) or any line other than a `PasswordAuthentication` directive
(comments and blank lines aside), so no other setting is dropped with it. The
removal step carries the SHA-256 of the probed bytes (`expect_sha256`, an
optional field of `absent` steps). The host program compares it with the
snapshot before it arms anything (a mismatch ends `aborted`, nothing
changed) and again right before it removes the file (a regular file, not a
link; a mismatch fails the step and the transaction reverts at once). A file the
plan saw that is gone is a deviation too: missing in the snapshot, the
transaction ends `aborted` with nothing changed; gone after the snapshot, the
step fails and the revert restores it. The read-only `plan` reports such a
deviation (a changed, disappeared or appeared file) as one refused step
instead of the steps that would follow. A file deleted by hand without an ssh
reload is not visible to any deploy (sshd may still run on it): reload ssh
after such an edit. Like
every managed file, the transaction assumes no other writer in
`sshd_config.d` from the snapshot until it is `armed` or reverted (normally
until the apply ends: a second or so for the drop-in alone, minutes when
fail2ban packages are installed first), under the controller and host deploy
locks: a revert while it is `applying` or `reverting` restores the snapshot,
so an edit made then is overwritten, as for the drop-in itself. An apply that
died stays `applying` until its timer reverts it, or, when it died before the
timer was started, until a manual `revert` (inspect with `status` first). A
`staged` transaction (no snapshot yet) is only cancelled (`aborted`, nothing
restored). Once the transaction is `armed`, an edit to a managed file makes
the revert end `superseded` and restore nothing (above). When the file is
missing while planning, the bundle still has its removal step, marked
`expect_absent`: it changes nothing while the file stays missing, and the
host refuses the transaction (before arming, or by failing the step) if the
file appeared since, so a converged drop-in cannot hide a new
`PasswordAuthentication yes`. Like any deploy this is a check at one point in
time: a file that appears after the read-only plan of a converged host (or
after the deploy) is found by the next ssh_guard run once the previous
transaction is in any final state (`unchanged`, `aborted`, `confirmed`,
`reverted`, `revert-failed`, or `superseded`, which a revert records when it
finds the file changed while the transaction was armed; an open one makes
every deploy refuse): that run plans its removal under a new transaction if the file
passes the checks above, and refuses otherwise. `sshd -T` on the host shows
the effective value meanwhile.
The option is refused without the drop-in,
without `password_authentication: "no"` and without the timed revert, the
plain deploy never removes it. cloud-init's `set_passwords` module runs once
per instance, so the file does not come back on a reboot; should it, the next
deploy removes it again (the `sshd -T` check fails a deploy only when a
changed drop-in or a removal runs).

### Planning

One read-only probe (`ssh -V`, the packaged `filter.d/sshd.conf`, an
existing `filter.d/sshd.local`, `nftables.service`, `getent services`, what a
running jail has loaded, the ban action lines of fail2ban's other jail files)
decides the plan. The deploy is refused before any change when

- a directive the drop-in renders is newer than the host's OpenSSH:
  `PerSourceMaxStartups`/`PerSourceNetBlockSize` need 8.5,
  `PerSourcePenalties`/`PerSourcePenaltyExemptList` 9.8 (or `ssh -V` is
  unreadable while such a directive is set);
- `filter.d/sshd.local` exists but was not written by this deploy (its first
  line is not `# Managed by ops-deploy ssh_guard. Do not edit.`), or is not a
  regular file (with `fail2ban_sshd_filter_fix` `auto`);
- OpenSSH logs from `sshd-session` (OpenSSH 10) but the packaged filter's
  `_daemon` does not accept that name (fail2ban would see no failure);
- `nftables.service` is enabled: its `flush ruleset` would drop fail2ban's
  bans along with Tailscale's and Docker's rules. The deploy never enables or
  starts it;
- a service name in `fail2ban_port` does not resolve (`getent services`; the
  `netbase` package), which the nftables actions need.

### CVE-2026-109786 filter override

fail2ban's packaged sshd filter (Debian 12/13, Ubuntu 24.04 at the time of
writing) accepts `on <token>` after the host in `__suff` and
`__on_port_opt`. OpenSSH logs the offered user name verbatim, so a user name
like `x 198.51.100.23 on` makes fail2ban attribute the close line of the
session to `198.51.100.23`: an attacker bans an address of their choice.
Upstream fixed it in fail2ban commit ddd879d. With `auto` the deploy writes
`/etc/fail2ban/filter.d/sshd.local` with those two lines (fail2ban merges a
`.local` over the `.conf` before interpolation, so every failregex built from
them picks them up) while the packaged `sshd.conf` still contains `on \S+`,
or does not exist yet (a fresh install). Once the package carries the fix the
deploy removes its file again and restarts fail2ban.

### Order

1. drop-in directory; `/etc/fail2ban/jail.d` and `/etc/fail2ban/filter.d`;
2. `python3-systemd` for a `systemd` backend (it arms nothing; a fail2ban
   installed without Recommends could not load a systemd jail without it).
   Packages come from apt, each on its own, with no cache refresh (as the
   role's `package` task);
3. the filter override (written or removed), then the jail file;
4. if fail2ban was installed when planning and step 3 changed something:
   restart fail2ban (`systemctl restart` also starts a stopped unit) and run
   the gate;
5. `fail2ban`, then `nftables` for an `nftables…` ban action, the configured
   one or, without one, the one the jail inherits from fail2ban's other jail
   files (`jail.conf`, `jail.d/*.conf`, `jail.local`, `jail.d/*.local`
   without this deploy's file, in fail2ban's order: the jail's section over
   `[DEFAULT]`, a later file over an earlier one, inline comments ignored;
   e.g. Debian 13's nftables default). An interpolated value is not resolved;
   on a host without fail2ban yet nothing is known while planning, and the
   final gate stops fail2ban if `nft` is then missing. A fresh package's
   postinst starts fail2ban with the override and jail already in place; an
   installed one has already loaded them before `nft` exists;
6. restart fail2ban if a package was installed; fail2ban enabled and
   running; the final gate if anything in steps 2–6 changed;
7. the drop-in; if it changed, `sshd -t` and the `sshd -T` check, then the
   reload (or a start of a stopped ssh, the role handler's `state: reloaded`).

A converged host reports no change: nothing is restarted, checked or reloaded.
When fail2ban is running, the probe also reads what its jail has loaded: if
that still contains `on \S+` or lacks the configured ban action although the
files are right (a run interrupted before its restart), fail2ban is restarted
and checked again.

### The gate

`fail2ban-client` against the running jail (waiting up to 60 s for it to come
up after a restart). It stops fail2ban (`systemctl stop`, which also removes
fail2ban's nftables table or iptables chains) and fails the deploy when the
jail does not come up, loaded no failregex, any loaded failregex contains
`on \S+`, it has no ban action or one that is not an `nftables…`/`iptables…`
action, the configured `banaction` is not among them, or with `ban_only`
there is more than one. The final gate adds: the binaries of the ban actions
exist (`nft`; `iptables` and `ip6tables`) and, with `sshd-session`, the
loaded prefix regex accepts that name. An enabled `nftables.service` there
fails the deploy without stopping fail2ban. sshd is never touched by a gate;
a stopped fail2ban leaves OpenSSH's own limits (`PerSourcePenalties` from 9.8)
as the protection.

### sshd effective values

`sshd -t -f /etc/ssh/sshd_config` checks the whole configuration. Then
`sshd -T` must print each rendered directive with its value as sshd prints
it (lowercase; numbers without leading zeros; `LoginGraceTime` in seconds;
`PerSourcePenalties` part by part, words exactly and numbers by value, so
`authfail:5m` matches OpenSSH 10.0's `authfail:300` and 10.3's
`authfail:300.000000`; `PermitRootLogin prohibit-password` as either
`prohibit-password` or `without-password`, which OpenSSH 9.6 prints for it).
sshd takes the first value it reads for most directives,
so an earlier drop-in that sets the same one wins (as does a line of the main
configuration before its `Include`); OpenSSH 10.0 takes the last
`PerSourceNetBlockSize`. Either way the effective value differs. On any
failure the drop-in is removed and the deploy fails before the reload, with
`Invalid sshd config; removed <path>.` or `sshd -T does not show: <line>;
removed <path>.` (the role's `rescue`, extended). Role values whose printed
form is not derived here (free text `sshd -t` still accepts) are checked by
`sshd -t` only.

Differences from the role, on purpose:

- The CVE-2026-109786 filter override, the extra jail keys and directives,
  the gates, the `sshd -T` check and the package and install order above. The former ops-library role (`ssh_guard_deploy`) installed
  fail2ban, let the postinst start it with the packaged filter, and wrote
  the jail afterwards.
- The fail2ban restart is not deferred to the end. The role's handlers do not
  run once the drop-in check fails, which leaves a written jail that fail2ban
  never loads (later runs see it unchanged). Here the jail is applied before
  the drop-in is checked.
- Only a failing `sshd -t`/`sshd -T` check removes the drop-in. The role's
  `rescue` also removes it when writing the file fails (an upload or
  permission error), which would drop a valid earlier drop-in.
- `python3-systemd` is installed for the `systemd` backend (fail2ban only
  recommends it on Debian 12 and Ubuntu 24.04).
- Linux hosts with systemd and apt only. The role's `package` and `service`
  modules would also try other package managers and init systems.

Inherited from the role: with ssh stopped, Debian removes `/run/sshd`, so
`sshd -t` fails on that alone and a changed drop-in is removed (start ssh and
run again). A run interrupted between writing the drop-in and the check leaves
the file unchecked and not reloaded until it changes again. Likewise a run
interrupted between a fail2ban file write and the gate leaves the gate unrun
until something changes again.

### Timed revert

For a host whose only way back is the SSH path these changes touch.
`timed_revert_seconds: 0` (the default) is the plain deploy above; its only
addition is one read-only probe line, the transaction state, so that it
refuses while a transaction is open. With 60..3600 (on a host with the unified cgroup v2 hierarchy, the
default of current Debian and Ubuntu; the apply refuses before any change
otherwise) the deploy runs the same steps (same names, order, commands and conditions; a test compares them with
the plain operations) through the host program `files/ssh_guard_tx.py`,
installed as `/usr/local/libexec/ops-deploy/ssh-guard-tx` (`root 0755`,
standard library, `/usr/bin/python3 -I`), with its state in
`/var/lib/ops-deploy/ssh-guard-tx` (`0700`).

While planning, the program runs read-only from stdin (`plan`) and names the
steps that would run now. A converged host gets no operation. Otherwise the
deploy has three: the directory and the program, then one shell operation,
`Apply under a N s timed revert: <steps>`, which calls `run`. No pyinfra
operation writes an sshd or fail2ban file in this mode.

On the host, under one `flock` (`state-dir/lock`):

1. `run` refuses while a transaction is open (`staged`, `applying`, `armed`,
   `reverting`) or when the generation differs from the one the deploy read
   while planning (the host changed since); with nothing to change it reports
   `unchanged` and arms nothing. Otherwise it stores the bundle and a copy of
   the program under `tx/<id>/`, records `staged` with generation + 1, and
   starts `apply` in a transient unit `ssh-guard-tx-apply-<id>.service`
   (`RuntimeMaxSec=1800`), so a dropped SSH session does not stop it; it waits
   for the result.
2. `apply` snapshots every managed file (content, owner, mode, or absence),
   the managed directories, the fail2ban and ssh units' enabled/active state
   and the packages, records `applying` with the deadline, and starts the
   one-shot timer `ssh-guard-tx-revert-<id>.timer` (`systemd-run
   --on-active=N`), which runs `revert <id>` with the transaction's own copy of
   the program. Only then does it run the steps. Each step runs in its own
   process group (at most 900 s), killed as a whole when the step ends or
   times out, so nothing it started keeps writing. A failing step (a gate,
   `sshd -t`/`-T`, apt, a timeout) reverts at once, after every other process
   of the apply unit's cgroup (a child that left its process group) is
   killed; an apply that outlasts the window reverts too. Success records
   `armed` with the digests of the managed files.
3. `confirm --generation N` (run it over a new SSH connection: `ssh -o
   ControlMaster=no -o ControlPath=none HOST /usr/bin/python3 -I
   /usr/local/libexec/ops-deploy/ssh-guard-tx confirm --generation N`) needs
   an SSH connection opened after the transaction was armed: the nearest
   `sshd`/`sshd-session` process above it (the connection's own process) must
   have started after the apply finished, so a multiplexed or kept-open
   connection from before the change is refused; and `SSH_CONNECTION` set and
   different from the one recorded by `run`. Also the same boot and the
   deadline not passed. It records `confirmed`, then stops the timer.
4. `revert <id>` first kills a still running apply unit and waits until
   `systemctl show` answers that it is `inactive` or `failed` (a failed query
   never counts; after 60 s it restores nothing and fails, to be run again). It acts only on its own open transaction; anything else (a
   confirmed one, a newer one, a final status) is left alone, so a revert
   fires at most once and never touches a later transaction. An `armed`
   transaction whose files no longer have the recorded digests was changed by
   someone else since: `superseded`, nothing restored, the unit fails.
   Otherwise it records `reverting`, restores each file byte for byte with
   owner and mode (or removes it), removes directories the transaction created
   when empty, and then: fail2ban back to its enabled state and, if it ran
   before, restarted onto the restored files, else stopped (which removes its
   bans); ssh reloaded once the restored drop-in passes `sshd -t` (never
   stopped or started). A file it cannot restore makes it stop fail2ban rather
   than load it, and skip the ssh reload. The result is `reverted` or
   `revert-failed` (the unit fails); both are final.

Packages a transaction installed stay installed after a revert (inert: their
service stopped and disabled when it was not there before); the revert names
them (`packages_left_installed`). A reboot drops the transient timer: the
transaction stays open, every deploy refuses and `confirm` refuses (other
boot); decide with `revert <id>` (or inspect first). `status` prints the
state without the recorded SSH connections.

The next deploy warns about a last transaction that ended `reverted`,
`revert-failed` or `superseded`, and refuses while one is open, naming the
`confirm` and `revert` commands. Concurrent deploys of the same host are
excluded by the caller's deploy lock; a plain deploy started while a
transaction is open refuses, and one that changes a file after it is caught
by the digest check.

## dpkg_arch_remove

| Field | Default | |
|---|---|---|
| `targets` | `("i386",)` | dpkg architecture names (`[a-z0-9-]`, not starting with `-`); a single name is accepted, names are trimmed, empty ones dropped and duplicates removed, as in the role |
| `update_cache` | `True` | `apt-get update` after an architecture was removed |
| `purge_packages`, `autoremove` | `False` | **refused** when `True` (see below) |

Reads `dpkg --print-foreign-architectures` while planning. A host where no
target is a foreign architecture gets no operation at all (the converged
case, also the usual one). When targets are present, the installed packages
are listed with `dpkg-query -W -f='${Package} ${Architecture}\n'`; if any of
them has a present target architecture, the deploy fails before any change,
naming them (`libc6:i386, ...`), even if other targets have no packages.
Otherwise it runs `dpkg --remove-architecture <arch>` for each present
target, in `targets` order, then updates the apt cache. Both reads are strict:
a failing `dpkg` or `dpkg-query` fails the deploy instead of reading as "no
foreign architecture". Debian-family hosts only (the role's
`ansible_os_family == "Debian"` assert; the port requires `apt-get`).

Intended difference: the role's `dpkg_arch_remove_purge_packages` (with
`dpkg_arch_remove_autoremove`) removes the foreign-architecture packages
before dropping the architecture. The port does not remove packages: setting
either field is refused when the config is built, so the deploy behaves like
the role with its defaults, which fail on such packages. Remove the packages
deliberately first (or use the role).

## stale_exe_restart

No ops-library role: a pyinfra-only base deploy. A reload never loads a new
executable (nginx's `SIGHUP` forks new workers from the old image), and a
package's maintainer scripts only restart the units the package ships. A unit
that runs a packaged binary under its own name (an nginx started by a service's
own `web-nginx.service`, say) therefore keeps running the old, deleted image
after an upgrade until something restarts it. The file's mtime cannot tell:
dpkg keeps the archive's mtime; the identity of `/proc/PID/exe` can.

```python
from ops_deploy.base import StaleExeRestartConfig, deploy_stale_exe_restart

deploy_stale_exe_restart(
    StaleExeRestartConfig.model_validate(
        {
            "units": [
                {
                    "unit": "web-nginx.service",
                    "binary": "/usr/sbin/nginx",
                    "package": "nginx",
                    "test": "nginx",
                    "expected_argv": ["/usr/sbin/nginx", "-c", "/etc/web/nginx.conf", "-g", "daemon off;"],
                    "http_probe": {"url": "http://127.0.0.1:8080/health", "headers": {"Host": "web.example.org"}},
                }
            ]
        }
    )
)
```

| Field | Default | |
|---|---|---|
| `units` | `()` | the allowlist; empty: the timer only reports and restarts nothing; a unit listed twice is refused |
| `units[].unit` | | a `*.service` name |
| `units[].binary` | | normalized absolute path of the packaged executable |
| `units[].package` | | the Debian package that owns `binary` |
| `units[].test` | | the configuration test; only `nginx` so far |
| `units[].expected_argv` | | the unit's exact `ExecStart` argv, starting with `binary` (no NUL or newline) |
| `units[].http_probe` | `None` | `url` (`http://` to `127.0.0.1`, `::1` or `localhost` with an explicit port), `headers`, `status` (default 200) |

The deploy installs, all `root:root`:

| Path | |
|---|---|
| `/usr/local/libexec/ops-deploy/stale-exe-restart` (0755) | the host program (`base/files/stale_exe_restart.py`, standard library only, `/usr/bin/python3 -I`, Python 3.11 or newer) |
| `/etc/ops-deploy/stale-exe-restart.json` (0644) | the allowlist (`{"schema": 1, "units": [...]}`) |
| `stale-exe-restart.service` | oneshot running the program's `run` mode; `StartLimitIntervalSec=0` (the apt hook may start it after every dpkg run), no `Restart=`, `TimeoutStartSec=50min`, `StateDirectory=ops-deploy/stale-exe-restart` |
| `stale-exe-restart.timer` | hourly, `RandomizedDelaySec=5min`, `Persistent=true`; enabled and started |
| `/etc/needrestart/conf.d/61-ops-deploy-stale-exe-restart.conf` (0644) | `$nrconf{override_rc}{qr(^stale-exe-restart\.service$)} = 0;`: needrestart never restarts the oneshot. needrestart restarts synchronously from apt's `DPkg::Post-Invoke`; a restarted oneshot would wait for dpkg to be idle while apt waits for the restart, blocking apt and the dpkg lock for up to 30 minutes. Written whether or not needrestart is installed (the directory is created), so a later needrestart install by `unattended_upgrades` or a package is covered |
| `/etc/apt/apt.conf.d/80ops-deploy-stale-exe-restart` (0644) | `DPkg::Post-Invoke` that only queues the oneshot (`systemctl --no-block start`, only with `/run/systemd/system` and the unit file present, failures ignored): no restart happens inside dpkg and the hook never fails apt |

The deploy itself never restarts, reloads or starts a consumer unit and never
starts the oneshot: it writes the files, reloads systemd when a unit file
changed, starts the timer, writes the needrestart drop-in and writes the hook last. While planning, the
packaged program runs read-only in `report` mode with the rendered allowlist
(sent on stdin, the allowlist as base64), so `--dry` logs what the next timer
run would do; a host that cannot run it fails the deploy before any change. The
deploy ends with a read-only `report` of the installed program. A converged
host gets no mutating operation. Debian-family hosts with systemd only.

`run` acts on an allowlisted unit only when every check passes, in this order:

1. **dpkg is idle**: no process holds `/var/lib/dpkg/lock-frontend` or
   `/var/lib/dpkg/lock` (`/proc/locks`, read-only), no `apt`, `apt-get`,
   `aptitude`, `dpkg` or `unattended-upgrade` process runs (a process whose name
   cannot be read counts as one; unattended-upgrades' `unattended-upgrade-shutdown`
   helper, which waits under the same process name for the whole uptime, does not,
   unless its command line cannot be read; when it installs on shutdown, it holds
   the dpkg lock), and no package is
   half-installed, unpacked, half-configured, awaiting or pending triggers or
   marked reinst-required. It waits up to 30 minutes (10 s polls), then records
   `deferred` and exits 0; the next timer run tries again.
2. **The unit runs a stale image**: loaded and active (`activating`,
   `reloading` and the like are `changing`: left for the next run; missing or
   unknown properties refuse), every process of its
   cgroup (and the cgroups below it) runs `binary` in the host's mount
   namespace and root directory, the main PID is among them, and at least one
   runs a `(deleted)` image or one with another device/inode than the file on
   disk. A process that cannot be inspected (also a cgroup that cannot be
   listed), one in another namespace or one running another executable makes
   the unit `refused`.
3. **The binary is the package's**: a regular file owned by root and writable
   only by root, `dpkg-query -S` names exactly `package` (no diversion), the
   package is `ii`, and `dpkg --verify` does not list the file (it exits 0 for
   changed files, so its output is read).
4. **The unit is the approved one**: `ExecStart` read over D-Bus
   (`busctl --json`, exact argument boundaries; `systemctl show` loses them for
   `daemon off;`) is exactly `[binary, expected_argv]`, every `ExecStartPre` is
   a `-t` run of `binary`, there is no `ExecStartPost`, and `NeedDaemonReload`
   is `no` (a pending unit edit must not ride along with the restart).
5. **One restart per binary**: no restart was attempted before for this
   binary's device, inode and sha256 (`stale_no_retry` otherwise).
6. **The configuration test passes** as the unit's `User`/`Group` (`runuser`):
   `<binary> -t <expected_argv[1:]>`, then each `ExecStartPre`; exit 0,
   `test is successful`, no `[emerg]`/`[crit]`/`[alert]` line (output in the
   journal, not in the state file). The test runs with the oneshot's limits,
   not the unit's (`LimitNOFILE`), so nginx may warn about
   `worker_connections`; warnings do not fail it.
7. **Nothing changed during the tests** (they can take minutes): dpkg idle
   again, the same main PID still on a stale image, checks 3 and 4 again, the
   same `ExecStartPre`, the same definition (`User`, `Group` and the sha256 of
   the unit file and every drop-in systemd loaded) and the same binary (device,
   inode, sha256) as tested. Otherwise `deferred`: nothing recorded, the next
   run starts over.

Then the attempt is recorded in the state file, `systemctl try-restart <unit>`
runs once (`try-restart`: a unit stopped in the last moment stays stopped), and
the post check waits up to 30 s for: active, a new main PID,
every process on the disk binary, the main process's image (`/proc/PID/exe`)
with the file's sha256; then up to 30 s for the HTTP probe's status. There is
no retry and no rollback: a failed restart or post check is recorded
(`restart_failed`, `post_failed`) and the binary is not tried again.

For an allowlisted unit that is current or inactive, checks 3 and 4 run as
well and the result says `ready` (or why a restart would be refused): an
allowlist entry that does not fit the unit (a typo in the argv, another package,
a changed unit) shows at once instead of at the next upgrade, makes the oneshot
exit 1, and makes the deploy fail while planning, before any change (so does a
unit that is not loaded).

Every other unit is only reported: units whose processes run a stale image
(`(deleted)`, or another inode than the host file at that path) or map deleted
libraries below `/usr`, `/lib*`, `/bin`, `/sbin`, `/opt` (basenames only).
Processes in another mount namespace or root directory (containers, sandboxed
units) are skipped for the path comparison, because their paths are not host
paths; only the kernel's `(deleted)` marks are reported for them, and they are
counted. Deleted libraries never trigger a restart, also not for an allowlisted
unit.

State: `/var/lib/ops-deploy/stale-exe-restart/state.json` (0644, replaced
atomically; it records each attempt before the restart, so a crash cannot turn
into a second restart). A state file that exists but cannot be read or parsed
(also one whose attempts lack a well-formed binary key, time or result)
blocks every action: `run` exits 2 and leaves it as it is, `report` names it as
`state_error`, and the deploy fails while planning until it is repaired or
removed. Fields: `result` (`ok`, `attention`, `deferred`, `config_error`, `error`),
`units` (per allowlisted unit: `status`, `reason`, PIDs, running and disk
identities), `report_only`, `attempts` (per unit: binary key, time, result),
`foreign_namespace_pids`, `unreadable_pids`, `dpkg_waited_s`. The oneshot exits
0 when nothing needs attention, 1 when an allowlisted unit is `not_loaded`,
`refused`, `stale_no_retry`, `test_failed`, `restart_failed`, `post_failed` or
`error`, or is not `ready` (so `systemctl --failed` shows it), and 2 on a configuration,
state or internal error. `stale-exe-restart report` prints the same evaluation as JSON
without testing, restarting or writing anything.

To remove it, first make the oneshot impossible to start, then drain it:

1. `systemctl disable --now stale-exe-restart.timer` (no runs from the timer);
2. delete the apt hook and `/etc/systemd/system/stale-exe-restart.service`. An
   apt process that started before reads the hook from memory, but the hook
   starts nothing once the unit file is gone;
3. `systemctl daemon-reload`: from now on no start request can load the unit;
4. `systemctl stop stale-exe-restart.service` and check that it is `inactive`.
   A run that was queued or running (it may wait up to 30 minutes for dpkg with
   the allowlist already loaded) could otherwise still restart a unit; a
   restart systemd has already started finishes on its own;
5. delete the timer unit (`daemon-reload`), the program, the allowlist and the
   state directory.

Taking a unit off the allowlist and deploying again stops its restarts, except
for a run that already loaded the old allowlist (stop the service as in step 4
if that matters).

## unattended_upgrades

Daily security updates with the distribution's `unattended-upgrades`, plus
needrestart for the service restarts afterwards. There is no ops-library role
to port: hosts ran the package defaults, and one bootstrap playbook wrote
`20auto-upgrades` once. Defaults are security updates only, no reboots.

| Field | Default | |
|---|---|---|
| `debian_point_releases` | `False` | Debian only: also take the main archive's point-release updates (Debian's packaged default); refused on Ubuntu |
| `debian_stable_updates` | `False` | Debian only, needs `debian_point_releases`: also take the `<codename>-updates` suite (`stable-updates`: tzdata, ca-certificates and other updates that cannot wait for the next point release; not in Debian's packaged default) |
| `package_blacklist` | `()` | package name regexes never upgraded (`Package-Blacklist`; letters, digits and `.+*^$_:-`) |
| `remove_unused_kernel_packages` | `True` | `Remove-Unused-Kernel-Packages` |
| `remove_unused_dependencies` | `False` | `Remove-Unused-Dependencies` |
| `automatic_reboot` | `False` | `Automatic-Reboot`: reboot when a run left `/var/run/reboot-required` |
| `automatic_reboot_time` | `"04:30"` | `Automatic-Reboot-Time`, `HH:MM` (the reboot waits for this time after the run) |
| `autoclean_interval_days` | `7` | `APT::Periodic::AutocleanInterval` (0 to 365; 0: never) |
| `needrestart` | `automatic` | needrestart after an upgrade: `automatic` restarts affected services, `list` only lists them, `unmanaged` leaves needrestart alone |
| `needrestart_skip_services` | `()` | `*.service` names needrestart never restarts, on top of the package's own `override_rc` defaults, which match the start of the unit name (`docker*`, `dbus*`, `network*`, getty, the apt units; not `containerd` or `systemd-networkd`) |

The policy lives in two drop-ins; no packaged file is touched, so a package
upgrade never meets a modified conffile:

- `/etc/apt/apt.conf.d/52ops-deploy-unattended-upgrades` sets
  `APT::Periodic::Update-Package-Lists "1"`, `Unattended-Upgrade "1"` and
  `AutocleanInterval`, then clears the packaged `Allowed-Origins`,
  `Origins-Pattern` and `Package-Blacklist` (`#clear`) and writes its own,
  followed by the cleanup, reboot and `SyslogEnable` settings. apt reads it
  after `20auto-upgrades` and `50unattended-upgrades`, so its values win. A
  host whose `20auto-upgrades` disables the daily run is enabled by it.
- `/etc/needrestart/conf.d/60-ops-deploy-unattended-upgrades.conf` sets
  `$nrconf{restart}` (`a` or `l`) and one `override_rc` entry per skipped
  service. needrestart runs from apt's `DPkg::Post-Invoke` hook, so also after
  an unattended upgrade, and the mode applies to every apt run on the host
  (manual or scheduled upgrades too). With `needrestart="unmanaged"` the
  drop-in is removed (needrestart itself stays installed), and the package's
  default applies: on Ubuntu its apt hook restarts services automatically.

Both are `root:root 0644`. A drop-in path that holds anything other than a
regular file (a symlink included) is refused before any change.

Origins, as `Unattended-Upgrade::Origins-Pattern` entries
(unattended-upgrade substitutes `${distro_codename}`):

| Release | Origins |
|---|---|
| Debian 12, 13 | `origin=Debian,codename=${distro_codename}-security,label=Debian-Security`; with `debian_point_releases` also `origin=Debian,codename=${distro_codename},label=Debian`; with `debian_stable_updates` also `origin=Debian,codename=${distro_codename}-updates,label=Debian` (derived from the codename, so a release upgrade needs no change) |
| Ubuntu 24.04 | `origin=Ubuntu,archive=${distro_codename}` (the release pocket, frozen at release: only new dependencies of security updates), `-security`, and the ESM pockets `UbuntuESMApps` `-apps-security` and `UbuntuESM` `-infra-security` (used only with Ubuntu Pro). `-updates` is never taken, as in Ubuntu's own default |

Compared with the package defaults this drops Debian's point-release origin
(unless asked for) and the Debian pre-bullseye security origin; Ubuntu's
origins are unchanged. Packages from other repositories (PGDG, Docker,
Tailscale, vendor kernels, Vector) are never upgraded by it: a vendor
release can need a configuration change. `os_lifecycle` reports them as
pending third-party updates.

Missing `unattended-upgrades` (and `needrestart`, unless unmanaged) are
installed after an `apt-get update` (cache older than an hour). Installed
packages are not refreshed or upgraded, so a converged host plans no change.
The needrestart drop-in is written before that install: needrestart's apt hook
does not run in the apt run that installs it, but it runs in every later one,
and without a configured mode Ubuntu's hook (`-m u`) restarts services
automatically; Debian's only lists them. A run that stops after the install,
or an apt run right after it, still finds the mode.
After the drop-ins a read-only check (reported separately, see
[read-only checks](concepts/helpers.md)) compares the managed keys of
`apt-config dump` (origins, any leftover `Allowed-Origins`, blacklist,
periodic, cleanup and reboot values) with the policy as sorted lists, so
another drop-in that adds an origin (also as a named entry such as
`Origins-Pattern::extra`, which unattended-upgrade reads too) or overrides a
value fails the deploy. It
also fails when `APT::Periodic::Enable` is `0`, when `unattended-upgrade` is
missing, or when `apt-daily.timer` or `apt-daily-upgrade.timer` is not
enabled; the deploy never enables or unmasks them itself.

Supported: Debian 12 and 13 and Ubuntu 24.04 (`ID` and `VERSION_ID` of
`/etc/os-release`), with systemd as PID 1. Any other release is refused
before any change; a new release needs its packaged defaults checked and the
Docker test below run against it first.

What it does not do: no unattended upgrades outside the daily
`apt-daily-upgrade.timer` run, no timer changes, no reboot window by weekday
(`Automatic-Reboot-Time` only picks the time of day), and no
`dpkg-reconfigure`. To hand a host back to the package defaults, delete both
drop-ins.

## ip_options_drop

No ops-library role: a pyinfra-only base deploy and a temporary kernel-bug
mitigation. It drops IPv4 TCP packets that carry IP options (an IHL above 5)
before conntrack sees them. Some IPv4 TCP flaws are only reachable with such
packets: CVE-2026-98432, a use-after-free on the handshake path triggered by
SYNs with IPv4 options, is the reason it exists. Ordinary TCP traffic carries
no IPv4 options, so the rule costs nothing in practice; turn it on until the
host runs a fixed kernel, then turn it off.

```python
from ops_deploy.base import IpOptionsDropConfig, deploy_ip_options_drop

deploy_ip_options_drop(IpOptionsDropConfig())  # install and load
deploy_ip_options_drop(IpOptionsDropConfig(state="absent"))  # remove every trace
```

| Field | Default | |
|---|---|---|
| `state` | `present` | `present` installs and loads the rule; `absent` removes it |

`present` installs:

| Path | |
|---|---|
| `/etc/ops-deploy/ip-options-drop.nft` (0644) | the table `ip ip_options_drop`: chain `prerouting`, `type filter hook prerouting priority -300` (`raw`: after defragmentation, before conntrack), one rule `meta l4proto tcp ip hdrlength gt 5 counter drop` |
| `/etc/systemd/system/ip-options-drop.service` (0644) | oneshot, `RemainAfterExit`, enabled (`WantedBy=sysinit.target`): `nft -f` the file on start and reload, `nft delete table ip ip_options_drop` on stop |

The file declares the table, deletes it and defines it again, so `nft -f`
replaces exactly this table in one transaction (the counter starts at zero)
and never flushes or touches any other table: iptables-nft tables (Tailscale,
Docker, ufw), fail2ban's and `/etc/nftables.conf`'s stay as they are. The unit
runs before `network-pre.target`, like `nftables.service`, and after it,
because the stock `/etc/nftables.conf` of Debian and Ubuntu begins with
`flush ruleset`. `PartOf=` and `ReloadPropagatedFrom=nftables.service`
re-apply the table when `nftables.service` restarts or reloads. A plain
`systemctl start nftables.service`, or an `nft -f` of a file with `flush
ruleset` run by hand, still removes it until the next deploy (see below).

While planning, the deploy reads the loaded table (never changes it) and logs
one line, which also shows in `--dry`:

```text
[host] ip_options_drop: table ip ip_options_drop loaded; dropped 7 packet(s), 448 byte(s) since it was last loaded
```

or `... not loaded` / `... loaded but differs from the managed rule`. For
`present` it also runs `nft -c -f -` with the ruleset, so a kernel or nft that
refuses it fails the deploy before any change; a host without `/usr/sbin/nft`
is refused (install the `nftables` package first; the deploy does not install
it). Then it writes the file and the unit (daemon-reload only when the unit
changed), enables the unit, and:

- starts it when it is not active;
- reloads it when the table is missing or differs from the managed rule
  (something flushed the ruleset or edited the table), or when the file or the
  unit changed;
- changes nothing on a converged host, so the counter keeps counting.

A read-only check closes the run: the unit is active and the chain holds the
drop rule.

`absent` disables and stops the unit (stop deletes the table), removes both
files (daemon-reload if one was there), deletes the table if it is still
loaded without the unit, and checks that unit, file and table are gone. On a
host that never had it, `absent` changes nothing. `/etc/ops-deploy` stays (other
deploys use it).

To read the counter on the host:

```bash
nft list table ip ip_options_drop
```

What it does not do: IPv6 (IPv6 has no IHL; extension headers are a different
matter), protocols other than TCP, or a periodic re-assertion between deploys.

## remote_luks_unlock

Dropbear in the initramfs, so a host with an encrypted root can be unlocked
over SSH at boot. Ported: the role's enabled path with its `grub_ip_param`
network method. Not ported: the `initramfs_conf` method, the force mode and
the cleanup when disabled (`remote_luks_unlock_enable: false`).

```python
from ops_deploy.base import RemoteLuksUnlockConfig, deploy_remote_luks_unlock

deploy_remote_luks_unlock(
    RemoteLuksUnlockConfig(
        interface="eno1",
        ip_mode="static",
        static_ip="192.0.2.10",
        static_gateway="192.0.2.1",
        static_hostname="node",
        authorized_keys=("ssh-ed25519 AAAA... operator@example",),
    )
)
```

| Field | Default | |
|---|---|---|
| `interface` | required | network interface in the initramfs |
| `ip_mode` | `dhcp` | or `static` (then `static_ip`, `static_gateway`, `static_netmask` as IPv4 and `static_hostname` are required) |
| `port`, `idle_timeout` | `2222`, `600` | Dropbear `-p` and `-I` |
| `no_password_auth`, `disable_forwarding` | `true`, `true` | Dropbear `-s` and `-j -k` |
| `extra_dropbear_options` | empty | appended to the options |
| `authorized_keys` | required, at least one | the keys that may unlock |
| `edit_grub` | `true` | `false` when another step renders `/etc/default/grub` with `ip_param(cfg)` in it (see `boot_visible_i915`) |

The deploy installs `dropbear-initramfs` when it is missing (the apt cache is
refreshed only then), sets `DROPBEAR=y` in `/etc/initramfs-tools/initramfs.conf`,
writes `/etc/dropbear/initramfs/authorized_keys` (0600, the role's template with
its header) and the `DROPBEAR_OPTIONS=` line of `dropbear.conf`. Lines are
replaced in place or appended, so the package's comments stay. `DEVICE=` and
`IP=` are removed from `initramfs.conf` only when `DEVICE` names this
interface. On `GRUB_CMDLINE_LINUX_DEFAULT` it removes `ip=` parameters for this
interface, keeps every other token and appends `ip=<ip>::<gateway>:<netmask>:<hostname>:<interface>:none`
(static) or `ip=:::::<interface>:dhcp`; a missing `/etc/default/grub` fails the
deploy before any change. A changed GRUB file is copied to
`/etc/default/grub.<date>~` first, as the role's `backup: yes` does.
`update-initramfs -u -k all` runs when the package, `initramfs.conf`, the keys
or the options changed, `update-grub` when the GRUB file changed. Nothing
reboots.

## boot_visible_i915

Visible boot on Intel graphics with full disk encryption: the i915 driver in
the initramfs and a text GRUB menu, so GRUB, kernel messages and the LUKS
prompt show on the console.

| Field | Default | |
|---|---|---|
| `enable_i915`, `remove_i915_blacklist` | `true`, `true` | `blacklist i915` lines in `/etc/modprobe.d/*.conf` removed, `i915` (and no `1915` typo) in `/etc/initramfs-tools/modules` (0644) |
| `modify_grub_cmdline` | `true` | render `/etc/default/grub` |
| `grub_default_entry` | none | none renders the role's `GRUB_DEFAULT=0`; a menu entry path renders it quoted |
| `grub_base_cmdline` | `quiet`, `splash` | tokens before removal |
| `grub_remove_splash`, `grub_remove_quiet`, `grub_remove_nomodeset` | `true` | |
| `grub_extra_params` | none | appended, duplicates dropped (first kept) |
| `show_grub_menu`, `grub_timeout` | `true`, `5` | hidden menu: style `grub_timeout_style_hidden`, timeout 0 |
| `grub_terminal`, `grub_gfxpayload` | `console`, `text` | empty leaves the line out |
| `grub_backup` | `true` | copy a GRUB file that changes to `/etc/default/grub.<date>~` first |

`/etc/default/grub` (0644) is the role's `grub.j2` as Ansible rendered it,
header included, so a host the role set up shows no change. `grub_default_entry`
replaces the separate `lineinfile` an Ansible caller needed for a pinned
kernel, and `grub_extra_params` takes `remote_luks_unlock.ip_param(cfg)`; then
the whole file comes from one step. `update-initramfs -u -k all` runs when the
blacklist or the modules file changed, `update-grub` when the GRUB file
changed.

## external_bind_storage

No ops-library role: the persistent result of ops-library's attended
`host_storage_migrate` tool after its cutover, declared so a rebuilt host gets
it back. The content is byte for byte what the tool writes. The unit files are
0644 instead of the tool's 0600: they hold no secret, and systemd logs a warning
for every unit file that is not world-readable each time it loads it.

| Path (unit files 0644, `daemon.json` 0600, directories 0700) | |
|---|---|
| `/etc/systemd/system/<path>.mount` per source | binds `<root><path>` to `<path>`; `RequiresMountsFor=`, `BindsTo=` and `After=` the external mount's unit; `WantedBy=local-fs.target` |
| `/etc/systemd/system/<path>.automount` per source with `automount` | `TimeoutIdleSec=0`: the path stays an autofs mount, so a root-run backup fails when the storage is gone instead of writing underneath |
| `/etc/systemd/system/<engine>.d/90-host-storage.conf` per `engines` entry | `Requires=`, `After=`, `BindsTo=` the listed bind mounts: the engine does not start without them |
| `/etc/docker/daemon.json` with `docker_builder_gc_bytes` | the tool's builder GC policy (`maxUsedSpace`); the deploy owns the whole file, so keep `infra.docker_install`'s `configure_daemon` off on that host |

Unit names are `systemd-escape --path` names (`/var/backups/a-b` is
`var-backups-a\x2db.mount`). As in the tool, every path must be normalized and
not `/`, sources unique, every engine path a source and `root` below `mount`. systemd is reloaded when a unit file changed; the
automount (where there is one) or the mount is enabled. Nothing is copied,
mounted, started or restarted: a new `daemon.json` takes effect at Docker's
next start, the units at the next boot or an attended `systemctl start`.

## timer_schedules

Gives packaged timers a fixed time. Distributions spread theirs over hours: with
`RandomizedDelaySec=24h` the monthly RAID check of `mdadm` runs at any time of a day.

```python
TimerSchedulesConfig(timers=(TimerSchedule(unit="mdcheck_start.timer", on_calendar="Sun *-*-1..7 05:00:00"),))
```

`on_calendar` is a systemd calendar expression in the host's time zone. For each entry of `timers` the
deploy writes `/etc/systemd/system/<unit>.d/ops-deploy-schedule.conf` (`root:root 0644`), which
replaces every trigger of the timer (`OnCalendar=`, also `OnBootSec=` and the like) and sets
`RandomizedDelaySec=0`, and then reloads systemd. `Persistent=` stays as packaged: a time that has already passed
since the last run is made up for at once, so do not deploy between the new time and the old one on the
day of a run. Otherwise nothing is started. A timer the host does not have and a time systemd cannot read
are refused before any change. An entry that is dropped leaves its drop-in on the host: remove the file and run
`systemctl daemon-reload`.

## private_paths

Takes the access of other users away from leftovers that no service deploy manages: the
data of a removed service, the home of a site that is kept but no longer deployed, old dumps.

```python
PrivatePathsConfig(paths=("/srv/old-app", "/home/retired"))
```

`paths` are files or directories at least two levels deep; a directory closes everything below
it. Where others have any access, the deploy runs `chmod o=` with the user and group ID of the
path, not as root; the account may be gone. Owner, group and the group's access stay. A path that
does not exist is only a warning. A path that is or contains a symbolic link is refused before any
change, and once more by the command itself. Check first that no other account needs the path, for example a web server or a
log shipper. An entry that is dropped stays closed; `chmod o=rx <path>` opens it again.

`owner_only_paths` (same rules, at least one entry in either list) are closed to the group as well, and so is
everything below them: as soon as the group or others have any access to one entry, the deploy runs `chmod -R go=`
with the IDs of the listed path, which leaves directories 0700 and files 0600. If something below belongs to another
account, the deploy stops before any change.

## tlshd

No ops-library role. `tlshd` (package `ktls-utils`) performs the TLS
handshake for NFS over RPC-with-TLS (RFC 9289) and hands the session to kernel
TLS; [`infra.nfs_export`](services/nfs_export.md) (server) and
`nfs_client_mount` (client) call `tlshd_operations(cfg)` when their `tls` is
set, `deploy_tlshd(cfg)` runs it on its own.

```python
from ops_deploy.base import TlshdConfig

TlshdConfig(role="client", ca_certificate=ca_pem, certificate=client_pem, private_key=SecretStr(client_key_pem))
```

`ca_certificate` and `certificate` must each be exactly one PEM certificate
(and differ), `private_key` exactly one unencrypted PEM private key (PKCS#8,
EC or RSA). Validation errors never show the key.

| Path | |
|---|---|
| `/etc/tlshd/nfs-ca.pem` (root, 0644) | the private CA: the only trust anchor |
| `/etc/tlshd/<role>.pem`, `/etc/tlshd/<role>.key` (root, 0600) | the leaf certificate and key |
| `/etc/tlshd.conf` (0644) | `[authenticate.<role>]` with `x509.certificate=` and `x509.private_key=`; no debug logging |
| `/etc/tlshd/trust/ca-certificates.crt` (root, 0644; directory 0755) | the private CA again, as the only file of the directory tlshd sees as `/etc/ssl/certs` |
| `/etc/systemd/system/tlshd.service.d/trust.conf` (0644) | `[Service]` `BindReadOnlyPaths=/etc/tlshd/trust:/etc/ssl/certs` |

The four PEM files are written with `secret_file` (atomic, refuses a symlink
or other non-regular file in place: `tlshd` refuses symlinked key files);
their content is in no operation name, argument or diff. `ktls-utils` is
installed like the NFS packages (needrestart suspended, list mode,
`--no-install-recommends`, `zfs-share`/`remote-fs-pre.target` enabled again
if they were).

**Trust isolation.** `tlshd` 0.9 (the only noble version) has no trust-store
option and verifies peers against the system CA bundle; it also ignores the
names and key usages of client certificates. Stock, an NFS server would accept
a client certificate from any public CA. The drop-in binds `/etc/tlshd/trust`
(holding only `ca-certificates.crt`, the private CA) over `/etc/ssl/certs` in
`tlshd`'s own mount namespace, so `tlshd` alone trusts only that CA and the
system bundle stays untouched. GnuTLS on noble reads system trust from
`/etc/ssl/certs/ca-certificates.crt` only.

The bind is a directory on purpose. Until 2026-12-01 the drop-in bound the CA
file over the bundle file. `update-ca-certificates` (every `ca-certificates`
update, also unattended-upgrades) writes a new bundle and renames it into
place; the kernel then detaches binds on the replaced file in every mount
namespace, and the running `tlshd` saw the public bundle (112 certificates).
Every handshake failed with "Error in the certificate", and the macmini media
mount returned `EACCES` until `tlshd` was restarted. `/etc/ssl/certs` itself is
never replaced, so the directory bind holds across package updates without a
restart or a `.path` unit.

The deploy's last step checks the result, read-only: the running `tlshd`'s
`/etc/ssl/certs/ca-certificates.crt` (read through `/proc/<MainPID>/root`, its
mount namespace) equals `/etc/tlshd/nfs-ca.pem`, and its `/etc/ssl/certs` is
`/etc/tlshd/trust` itself (same device and inode through `/proc/<MainPID>/root`).
A read-only probe while planning reloads systemd and restarts `tlshd` also when
every file is current but the running process lacks that directory bind (an
earlier run died between the drop-in and the reload or restart, or `tlshd` is
stopped). Between deploys,
[`nfs_tls_status`](services/nfs_tls_status.md) with `tlshd_ca` set reports
both checks every timer run: directory identity (`dir_bound`) and the bundle
bytes, and that the CA file holds at least one readable PEM certificate.

`tlshd.service` is enabled and running. It is restarted whenever one of the
six files changed, also right after the install (the package starts `tlshd`
before its configuration exists); a drop-in change reloads systemd first.
Running NFS connections do not need `tlshd`, new connections (a reconnect
after a server restart) do; a restart changed nothing for a mounted client in
the lab.

## nfs_client_mount

No ops-library role. An NFSv4 mount as a rendered `.mount` unit over a sealed
mount point, with a switch flag, written for the macmini media tree on
Fractal (ops-control `docs/MACMINI_MEDIA_ON_FRACTAL.md`; the server side is
[`infra.nfs_export`](services/nfs_export.md)).

```python
from ops_deploy.base import NfsClientConfig, NfsClientMount, NfsHostsEntry, deploy_nfs_client_mount

deploy_nfs_client_mount(
    NfsClientConfig(
        enabled=False,
        mounts=(
            NfsClientMount(
                where=PurePosixPath("/mnt/cryptdata/media"),
                what="192.168.178.116:/fast/media",
                options=("vers=4.2", "hard", "noatime", "nconnect=4", "xprtsec=mtls"),
                requires_mounts_for=(PurePosixPath("/mnt/cryptdata"),),
                order_docker_after=True,
            ),
        ),
        hosts_entries=(NfsHostsEntry(address="192.168.178.116", name="fractal-nfs"),),
        tls=TlshdConfig(role="client", ...),
    )
)
```

| Field | |
|---|---|
| `enabled` | required; the switch: the mount units exist and run only while it is on |
| `mounts[].where` | absolute, normalized, not `/`, and a path whose unit name needs no escaping (no `-`, no leading `.`): `/mnt/cryptdata/media` is `mnt-cryptdata-media.mount` |
| `mounts[].what` | `<ipv4>:<absolute path>`: the static address, so the mount needs no DNS |
| `mounts[].options` | mount options (`key` or `key=value`, each once); `_netdev` is appended by the deploy and refused here |
| `mounts[].requires_mounts_for` | `RequiresMountsFor=` paths (the filesystem holding the mount point) |
| `mounts[].timeout_sec` | `TimeoutSec=`, default 90: a boot with the server away fails the mount instead of hanging |
| `mounts[].order_docker_after` | a `docker.service` ordering drop-in for mounts that carry container binds |
| `hosts_entries` | `<address> <name>` lines for `/etc/hosts`; addresses and names unique |
| `tls` | `TlshdConfig` with `role="client"`; required for `xprtsec=tls`/`mtls` |

**Whatever `enabled` says** (so a staging mount by hand works before the
switch): `nfs-common` is installed (needrestart suspended, as for
[`nfs_export`](services/nfs_export.md#what-the-deploy-does); on macmini
`remote-fs-pre.target` is `static` and `zfs-share` does not exist, so nothing
is re-enabled), the hosts lines are added, and with `tls` the client side of
[`tlshd`](#tlshd) is deployed. `tlshd` checks the server certificate against
the **reverse lookup** of the server address, not the mount source; without a
PTR record the name is `unknown` and every handshake fails, hence the hosts
line (a dedicated name such as `fractal-nfs`, in the server certificate's
SANs). A missing line is appended (after a newline if the file lacks a final
one); a line with exactly that address and name (comments ignored) is kept;
a line that gives the address other names, or the name to another address,
refuses the whole deploy: foreign lines are never rewritten.

**With `enabled`**, per mount:

- `/etc/systemd/system/<unit>.mount` (root, 0644): `[Unit]` `Description`,
  `Wants=`/`After=network-online.target` (and `tlshd.service` with `tls`),
  `RequiresMountsFor=`; `[Mount]` `What=`, `Where=`, `Type=nfs4`,
  `Options=<options>,_netdev`, `TimeoutSec=`; `[Install]`
  `WantedBy=remote-fs.target`.
- With `order_docker_after`:
  `/etc/systemd/system/docker.service.d/<unit stem>.conf` with `[Unit]`
  `After=<unit>`: ordering only, so Docker still starts when the mount fails,
  and containers it auto-starts at boot (`restart: unless-stopped`) bind the
  mounted tree. Without it, that drop-in is removed if present.
- `systemctl daemon-reload` when the unit or the drop-in changed.
  `docker.service` is **never** restarted or reloaded; the drop-in applies at
  its next start.
- The unit is enabled and, unless it is already mounted, started.

**The sealed mount point.** While planning, the deploy probes `where`
(read-only: `findmnt`, `stat`, `lsattr`, `ls`, `mountpoint`):

| State | Result |
|---|---|
| an `nfs4` mount of exactly `what` | idempotent: nothing is started |
| mounted from another source or with another type | refused |
| a symlink, missing or not a directory | refused |
| a mount point of anything else | refused |
| not `root:root`, mode not `0000` (setgid/sticky bits count), no immutable attribute (`lsattr -d` shows no `i`), or not empty | refused |
| otherwise | sealed: the unit is started |

A refusal stops the whole deploy before anything runs. Right before
`systemctl start` the same probe runs again on the host (a read-only check;
the state may change after planning) and fails the deploy unless the mount
point is still sealed or already correctly mounted. The deploy never creates,
changes or removes the mount point itself: sealing it (`mkdir`, `chmod 0000`,
`chattr +i`) is an attended step. A changed unit while mounted is reloaded,
never remounted: new options apply at the next mount.

**With `enabled` off**, per mount: the unit is stopped (if active) and
disabled (if enabled), the unit file and the docker drop-in are removed, and
systemd reloads if one was removed. On a host that never had them this is a
no-op; the mount point is not probed.

## cpu_tcc_offset

No ops-library role: a pyinfra-only base deploy. It sets the CPU's TCC
offset, so the processor's own thermal control circuit throttles at TjMax
minus `offset` instead of at TjMax. On an i5-8500B (TjMax 100 °C) `offset:
10` throttles at 90 °C. The throttling is the CPU's, immediate and without a
daemon; the fan stays under the firmware's control.

```python
from ops_deploy.base import CpuTccOffsetConfig, deploy_cpu_tcc_offset

deploy_cpu_tcc_offset(CpuTccOffsetConfig(offset=10))
```

| Field | Default | |
|---|---|---|
| `offset` | required | 1 to 63 °C below TjMax |

The kernel's `intel_tcc_cooling` driver shows the offset as the thermal
cooling device of type `TCC Offset` (`cur_state` is the offset in °C); the
value is lost at every reboot. The deploy keeps one file,
`/etc/udev/rules.d/60-cpu-tcc-offset.rules` (`root:root 0644`, overwritten
when its content, mode or owner differ), which sets `cur_state` whenever that
device appears, so at every boot. It writes the file to a temporary file in
the same directory and renames it over the rule path (`mv -fT`): a symlink at
that path is replaced, never written through, and a directory there fails the
deploy. It reads the device's `cur_state` first; a `cur_state` that cannot be
read fails the deploy before any change (only a host with no `TCC Offset`
device counts as "no device"). When the host has the device and the file
changes, or the device's `cur_state` is not the offset (an earlier run wrote
the rule but its apply failed), it runs `udevadm control --reload && udevadm
trigger --action=add --subsystem-match=thermal --attr-match='type=TCC Offset'
--settle`, so the offset applies without a reboot, and then reads `cur_state`
back: udev ignores a failed attribute write, so the deploy fails unless the
device now holds the offset. A converged host plans no change. Check it with
`grep . /sys/class/thermal/cooling_device*/type
/sys/class/thermal/cooling_device*/cur_state`. On a host without that device
the rule matches nothing and the deploy only writes the file.

Rollback: remove the rule file and write `0` to the device's `cur_state` (or
reboot after removing the rule).

## default_qdisc

No ops-library role: a pyinfra-only base deploy. It makes `fq_codel` the
default qdisc and the root qdisc of the listed interfaces, so a saturated
uplink (a large upload) no longer queues every other flow behind it: the RTT
under load stays at a few milliseconds instead of tens, and nothing is rate
limited.

```python
from ops_deploy.base import DefaultQdiscConfig, deploy_default_qdisc

deploy_default_qdisc(DefaultQdiscConfig(interfaces=("enp4s0",)))
```

| Field | Default | |
|---|---|---|
| `qdisc` | `fq_codel` | the only accepted value |
| `interfaces` | required | one or more kernel interface names (at most 15 characters of letters, digits, `_ . -`, not starting with `.`, `_` or `-`), each listed once |

It installs:

| Path | |
|---|---|
| `/etc/sysctl.d/60-default-qdisc.conf` (0644) | `net.core.default_qdisc = fq_codel` below a managed header |
| `/etc/systemd/system/default-qdisc.service` (0644) | oneshot, `RemainAfterExit`, enabled (`WantedBy=multi-user.target`): one `ExecStart=/usr/sbin/tc qdisc replace dev <iface> root fq_codel` per interface, after each interface's `sys-subsystem-net-devices-<iface>.device` |

Why both: `net.core.default_qdisc` only decides the qdisc of a qdisc created
later. An interface keeps the root qdisc it got when it first came up, also
across a link down and up. An interface the initramfs brings up (a host with
[remote LUKS unlock](#remote_luks_unlock) and `ip=` on the kernel command
line) gets the kernel's `pfifo_fast` (under `mq` on a NIC with several
transmit queues) before any sysctl file applies, and keeps it. The unit sets
the root qdisc again at every boot; the sysctl covers every qdisc created
later (new interfaces, Docker veths, a NIC that is re-registered).

While planning, the deploy reads `/proc/sys/net/core/default_qdisc` and
`tc qdisc show dev <iface> root` for every interface and logs one line, which
also shows in `--dry`:

```text
[host] default_qdisc: net.core.default_qdisc = fq_codel; root qdisc enp4s0 mq
```

Then it:

- writes the sysctl file and runs `sysctl -w net.core.default_qdisc=fq_codel`
  only when the running value differs;
- writes the unit (daemon-reload only when it changed) and enables it when it
  is not enabled; the deploy never starts it, since it sets the running
  qdiscs itself;
- runs `tc qdisc replace dev <iface> root fq_codel` for each interface whose
  root qdisc is not already `fq_codel`. A root `mq` is replaced by a single
  `fq_codel` (on a NIC with one transmit queue nothing is lost; on a NIC with
  several, all of them then share one fq_codel instance).

A converged host plans no change. The deploy refuses, before any change, a
host that is not Linux with systemd as PID 1, has no `/usr/sbin/tc`
(iproute2), has no listed interface (`/sys/class/net/<iface>`), or whose
default qdisc or root qdisc it cannot read. It has no `absent` mode: remove
the two files, `systemctl disable default-qdisc.service` and set the qdisc
back by hand if it is ever not wanted.

## interface_name_pins

No ops-library role: a pyinfra-only base deploy. It pins network interface
names to the NICs' permanent MAC addresses with systemd `.link` files, so a
new PCIe card that renumbers the bus cannot rename an interface that netplan,
`ip=` on the kernel command line or a monitor refers to by name.

```python
from ops_deploy.base import InterfaceNamePin, InterfaceNamePinsConfig, deploy_interface_name_pins

deploy_interface_name_pins(
    InterfaceNamePinsConfig(
        pins=(
            InterfaceNamePin(
                file="10-lan.link",
                name="enp1s0f1",
                permanent_mac="90:e2:ba:00:00:69",
                comment=("Keep the LAN port name when a PCIe card is added.",),
            ),
        )
    )
)
```

| Field | Default | |
|---|---|---|
| `pins` | required | one or more `InterfaceNamePin`; no `file`, `name` or `permanent_mac` twice |
| `pins[].file` | required | file name in `/etc/systemd/network`: two digits, `-`, letters, digits, `_ . -`, ending in `.link` (the number orders it before `99-default.link`) |
| `pins[].name` | required | the interface name (at most 15 characters of letters, digits, `_ . -`, not starting with `.`, `_` or `-`) |
| `pins[].permanent_mac` | required | lower-case `aa:bb:cc:dd:ee:ff` |
| `pins[].comment` | `()` | lines written as `# <line>` above `[Match]` (no line breaks inside a line) |

Each file is

```ini
# <comment lines>
[Match]
PermanentMACAddress=<permanent_mac>

[Link]
Name=<name>
```

(`root:root`, 0644, no managed header: the comment lines are the whole
preamble, so files written by hand with the same text converge without a
change).

While planning, the deploy reads `ip -o link show` and refuses, before any
change, a pin whose MAC no interface on the host has (the `permaddr` when `ip`
shows one, otherwise `link/ether`). A pinned interface that has another name
now is logged as a warning; it gets the pinned name at the next boot. The
deploy also refuses a host that is not Linux with systemd as PID 1 or has no
`update-initramfs` (initramfs-tools).

Then it ensures `/etc/systemd/network` (0755), writes the files, and only when
one of them changed runs `update-initramfs -u -k all`. Debian/Ubuntu's
initramfs `udev` hook copies every `/etc/systemd/network/*.link` into the
initramfs (as `usr/lib/systemd/network/`), where the interface is named first;
a host that brings the interface up there (remote LUKS unlock with `ip=`)
needs the pin in the initramfs, and so does every other host for consistent
names before the root file system is mounted. Check with
`lsinitramfs /boot/initrd.img-$(uname -r) | grep '\.link$'`.

The deploy never renames a running interface (no `udevadm trigger`, no link
down): the names apply at the next boot. A converged host plans no change. It
has no `absent` mode and leaves a file in place whose pin was removed from the
config: delete it by hand and run `update-initramfs -u -k all`.

## darwin_log_trim

macOS only. Caps launchd-written log files (a job's `StandardOutPath` or
`StandardErrorPath`) that grow without bound.

```python
from ops_deploy.base import DarwinLogTrimConfig, deploy_darwin_log_trim

deploy_darwin_log_trim(DarwinLogTrimConfig(logs=("/private/var/log/voxhelm/voxhelm.log",)))
```

launchd opens those files once, in append mode, and the job keeps the
descriptor. newsyslog can only rename a log; the job then keeps writing to the
renamed file, and once newsyslog compresses and deletes it, to a deleted
inode whose space only comes back when the job restarts. So this deploy does
what logrotate's `copytruncate` does instead: a root LaunchDaemon
(`de.wersdoerfer.log-trim`, plist in `/Library/LaunchDaemons`) runs the program
`/usr/local/libexec/ops-deploy/log-trim` (`base/files/darwin_log_trim.py`,
`/usr/bin/python3 -I`, standard library, Python 3.9) daily at `hour:minute`
(default 04:15 local) and logs to `/private/var/log/ops-log-trim.log`, one
line per action. Label and paths are fixed, so a config cannot point the root
job anywhere else.

`logs` must be canonical paths below `/private/var/log` (`/var` is a
symbolic link; the config refuses other spellings, repeats that differ only in
case, the job's own log, and logs whose rotated names, `.N.gz` or `.trim-*`,
would be another log). For each file the program, running as root, requires
the canonical path, and its directory and every ancestor to be root-owned,
not writable by group or others and without an ACL (ACL entry lines of
`ls -lde`, also next to extended attributes); it takes an exclusive `flock`
on the directory (a directory held by another run is skipped), opens the file
without following a symbolic link and requires a regular file with one link
and no ACL, and every existing generation slot to be a regular file. A file
of at least `max_bytes` (default 50 MiB) is compressed completely into
`<file>.trim-tmp` (exclusive create, root's alone, 0600), synced and renamed
to `<file>.trim-done`; only then is it emptied in place through a descriptor
of the same inode, the generations moved up into the
first free slot (`<file>.<keep>.gz` is deleted only when every slot is taken;
`keep` default 5), the copy published as `<file>.1.gz` and only then given
the file's owner and mode (without group/other write). The writer's next
append starts at offset 0 because of append mode (checked with a launchd job
on macOS 27, 2026-11-19). The next run finishes or undoes an interrupted one:
a `.trim-tmp` (the compression did not finish) is deleted, a `.trim-done`
(complete; whether the file was truncated cannot always be told) is always
published (it stays root's, 0600), so at worst one generation repeats entries
and none is lost; that run then rotates nothing more for the file. The
generated names are looked up as spelled, so the filesystem decides which
spellings are the same entry. Lines written between the end of the copy and the
truncation are lost. One file's failure does not stop the others; the exit
status is then 1.

The deploy refuses hosts other than macOS and hosts where a directory on the
way to the program, the plist, the marker (`/private/var/db/ops-deploy`) or
the job's log, or the installed program or plist, is not root's alone
(owner, mode or ACL), writes the program and plist, and (re)loads the job (`launchctl
enable`, `bootout`, `bootstrap`) when the fingerprint of plist and program
recorded at the last load (`/private/var/db/ops-deploy/de.wersdoerfer.log-trim.loaded`,
removed before each load and written after it) differs or the job is not
loaded, so an interrupted deploy is completed by the next one.
It never runs the trim itself. Tests: `tests/test_base_darwin_log_trim.py`
(plist, the program against real files on macOS including symlinks, hard
links, writable directories, failed compression and recovery, the deploy
against the fake connector).

## Tests

`tests/test_base_*.py` run each deploy against the fake connector: first run,
converged run (no change), drift and refusal cases, config validation, and the
the files they write (authorized_keys, the journald drop-in, the fail2ban
jail and the sshd drop-in of the SSH guard) against golden renders under
`tests/golden/` (the bytes the roles wrote before the switch, so the next deploy
restarts nothing). `tests/test_base_tlshd.py` and `tests/test_base_nfs_client_mount.py`
also check that the private key appears in no operation name, argument or
upload record, that `docker.service` is never started, stopped, restarted or
reloaded, the order install, hosts line, tlshd, daemon-reload, enable, seal
check, start, and every refusal of the sealed-mount-point probe.
`tests/test_base_stale_exe_restart_host.py` runs the host program's decision
table against an in-memory host (every refusal, test failure, deferral, one
restart per binary, post checks, the report), and
`tests/test_base_stale_exe_restart.py` the deploy against the fake connector.

`tests/test_base_ip_options_drop_docker.py` runs `ip_options_drop` against
real systemd and nftables. It is skipped unless
`IP_OPTIONS_DROP_DOCKER_CONTAINER` holds the full ID of a running container
named `ops-deploy-ip-options-drop-*`, labelled
`ops-deploy.fixture=ip-options-drop`, with `--network none` (its own network
namespace: the rules never reach the Docker host), not privileged, no mounts,
`NET_ADMIN` and systemd as PID 1. Build it from `ubuntu:24.04` with `systemd
systemd-sysv dbus nftables python3` and run it with `--cgroupns private
--cap-add SYS_ADMIN --cap-add NET_ADMIN --security-opt apparmor=unconfined
--tmpfs /run --tmpfs /run/lock`, as entry point `/sbin/init` after remounting
`/sys/fs/cgroup` read-write. pyinfra's Docker CLI is wrapped so it can only
inspect, exec and copy; the test restarts the container itself to boot it
again. It checks: a first run installs, enables and starts, a SYN with IPv4
options to a loopback listener is dropped and counted while a plain
connection works; a second run changes nothing and keeps the counter; a
flushed ruleset converges with one reload; `nftables.service` reloads and
restarts keep the table; a boot with `nftables.service` enabled loads it
after that unit's flush; `absent` removes unit, file and table and leaves
other tables alone, and a second `absent` run changes nothing.

`tests/test_base_journald_docker.py` runs `journald_config` against a real
systemd and journald in an owned Docker container and is skipped unless
`JOURNALD_SYSTEMD_DOCKER_CONTAINER` holds that container's full ID. The
container must be named `ops-deploy-systemd-journald-20261020`, carry the
labels `ops-deploy.fixture=journald-systemd` and `ops-deploy.run=journald-20261020`,
and run systemd as PID 1 with no network, binds, ports or devices, a private
cgroup namespace and `SYS_ADMIN` as its only added capability (an Ubuntu 24.04
image with `systemd`; the entry
point remounts its own cgroup2 tree writable before `exec /sbin/init`, which
needs AppArmor unconfined). The test checks that the first run restarts
(new invocation ID and PID) and flushes, a converged run leaves journald and
the file alone, mode drift restarts, `restart_on_change=False` does not, the
flush moves a volatile journal to disk, `absent` restarts once, and a symlinked
drop-in is replaced or unlinked while its target stays untouched.
`tests/smoke/test_base_smoke.py` deploys each one twice on the
[smoke VM](concepts/smoke.md) (the second run must not change anything; not
`dpkg_arch_remove`, which has only fake-connector tests) and
checks the end state, including an SSH login with the managed key. It works on
a throwaway user, units and directories and restores the hostname, default
target and editor.

`tests/test_base_ssh_guard_docker.py` runs `deploy_ssh_guard` against real
sshd, fail2ban, nftables and systemd. It is skipped unless
`SSH_GUARD_DOCKER_CONTAINER` holds the full ID of a running container named
`ops-deploy-ssh-guard-*`, labelled `ops-deploy.fixture=ssh-guard`, with
`--network none`, not privileged, no mounts, `NET_ADMIN` and systemd as
PID 1. Build it from `debian:trixie` with the image's `docker-clean` apt
hook removed, `systemd systemd-sysv openssh-server fail2ban python3-systemd
netbase` installed and `nftables` only downloaded (`apt-get install
--download-only --no-install-recommends nftables`), so the deploy can install
it with no network; enable `ssh` and `fail2ban`. Run it with
`--cgroupns private --cap-add SYS_ADMIN --cap-add NET_ADMIN --security-opt
apparmor=unconfined --tmpfs /run --tmpfs /run/lock`, as entry point
`/sbin/init` after remounting `/sys/fs/cgroup` read-write. pyinfra's Docker
CLI is wrapped so it can only inspect, exec and copy.

The test first resets the container to the shape of a host exposed to
CVE-2026-109786 (packaged filter loaded, Debian's nftables default ban
action, `nft` missing, no guard files) and checks that the stock filter
blames the injected address. It then covers: the first run in the documented
order; the spoof regression on the installed filter (`fail2ban-regex` on
session strings with documentation addresses, nothing written) and legitimate
sessions unchanged; bans reaching nftables for IPv4 and IPv6 and unbans
removing them; a converged run; a running jail that still has the vulnerable
filter although the files are right (restart and gate, nothing written); jail
drift; the gate stopping fail2ban (and its nftables table) when the vulnerable
filter is loaded with `fail2ban_sshd_filter_fix` `off`, and recovery;
drop-in drift; an earlier drop-in that shadows a directive (`sshd -T`
mismatch: drop-in removed, no reload); a value `sshd -t` rejects; a stopped
ssh; and the role's defaults on the exposed host (nftables installed for the
inherited nftables action). The timed revert (60 s window): armed with every
deploy refused, then reverted by the timer (files gone, fail2ban back on the
stock filter, ssh reloaded onto the old configuration, nftables left
installed); armed and confirmed from a new connection (nothing reverts after
the deadline, the next timed run plans no operation); a stale revert of the
confirmed transaction against a newer armed one (nothing); a drop-in changed
after the transaction (`superseded`, left alone, failed unit); a value `sshd
-t` rejects (reverted at once, ssh reloaded onto the old drop-in); and a
caller killed with its process group while the apply runs (the apply
finishes in its unit, the timer reverts); and a timed-out step whose `setsid`
child would write after the rollback (killed with the unit's cgroup first). `confirm` runs over real SSH logins
to the container's loopback with a test key: a new login confirms, a login
through a ControlMaster opened before the change and a plain `docker exec`
are refused.

`tests/test_base_ssh_guard_tx.py` runs the host program against stub
`systemctl`, `systemd-run`, `dpkg-query` and `apt-get` (timers are recorded
and fired by the test): arming before the first change, byte-exact restores,
confirm rules, refusals, an old timer against a newer transaction, the digest
check, immediate revert, restore failures, a killed apply, a revert waiting
for a running apply, a timed-out step and a backgrounded child (both killed
before they can write), and bundle validation.

`tests/test_base_ssh_guard_sshd_check.py` runs the generated `sshd -t`/`-T`
check with `sh` against a stub `sshd` that prints what OpenSSH 10.0 and 10.3
print (integer and decimal penalty times): matching values keep the drop-in;
a shadowed directive, another time or mode, penalties off or missing, and a
failing `sshd -t` remove it.

`tests/test_base_stale_exe_restart_docker.py` runs `stale_exe_restart`
against real systemd, nginx, dpkg and apt. It is skipped unless
`STALE_EXE_DOCKER_CONTAINER` holds the full ID of a running container named
`ops-deploy-stale-exe-*`, labelled `ops-deploy.fixture=stale-exe-restart`,
with `--network none`, not privileged, no mounts and systemd as PID 1, built
from `debian:trixie` with `systemd systemd-sysv dbus nginx python3`,
`nginx.service` masked (a `/dev/null` link) and the installed nginx `.deb`
under `/opt/stale-exe-fixture/debs` (`apt-get download nginx` while building),
for example `--cgroupns private --cap-add SYS_ADMIN --cap-add SYS_PTRACE
--tmpfs /run --tmpfs /run/lock`, `/sbin/init` after remounting
`/sys/fs/cgroup` read-write (`SYS_PTRACE`: root reads other users'
`/proc/PID/exe`, as on a host). pyinfra's Docker CLI is wrapped so it can only
inspect, exec and copy. The test sets up a `webapp-nginx.service` shaped like
a service's own nginx unit plus units holding a copy of a library, a copy of an
executable and a sandboxed one, then checks: the first deploy installs
everything and restarts nothing, the second changes nothing; after a
package-style replacement (a copy renamed over the binary: same bytes, new
inode) the report names the stale unit and the report-only ones; the oneshot
restarts only the allowlisted unit, once; a broken configuration fails the
test and restarts nothing; a pending unit edit is refused; a held dpkg lock
makes the run wait; and a real `apt-get install --reinstall` of the cached
package queues the oneshot through the hook, which restarts the unit after apt
has finished.

`tests/test_base_unattended_upgrades_docker.py` runs
`deploy_unattended_upgrades` against real apt, unattended-upgrades and
needrestart, once per container in `UNATTENDED_UPGRADES_DOCKER_CONTAINERS`
(full IDs, space separated; skipped when unset). Each container is named
`ops-deploy-uu-*`, labelled `ops-deploy.fixture=unattended-upgrades`, runs
systemd as PID 1 with `--network none`, not privileged and without mounts,
and is built from `debian:12`, `debian:13` or `ubuntu:24.04` with
`systemd systemd-sysv unattended-upgrades needrestart` installed and the
image's `docker-clean` and `docker-disable-periodic-update` apt files removed
(started like the ssh_guard fixture: `--cgroupns private --cap-add SYS_ADMIN
--security-opt apparmor=unconfined --tmpfs /run --tmpfs /run/lock`, an entry
point that remounts `/sys/fs/cgroup` writable and execs `/sbin/init`). The
test checks that `unattended-upgrade --dry-run --debug` resolves exactly the
security origins for the release's codename and the blacklist, needrestart
evaluates the drop-in (`restart` `a`, the skipped service), the packaged
`20auto-upgrades` and `50unattended-upgrades` keep owner, mode, inode, mtime
and content, a converged run changes nothing, an origin added by another
drop-in fails the check without a change, and `needrestart="unmanaged"`
removes only its drop-in.
