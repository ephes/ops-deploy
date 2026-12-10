# macOS owner-session SSH tunnel

The native `MacosSshTunnelConfig` / `deploy_macos_ssh_tunnel` API preserves the
existing `macos_ssh_tunnel` role's local owner and Aqua-session model. Deployment installs the tunnel stopped,
including when the existing label is enabled and loaded. The existing explicit
lifecycle commands start it.
The full API passed the owned ARM fixture on `cd4ee3e7920232aabcf142971bec96e044611f55`. The earlier published
descriptor-probe prerequisite alone qualified neither deployment nor an
inventory engine switch.

`identity.probe_identity` inspects an existing Ed25519 forwarding identity using
OpenSSH through a pinned regular-file descriptor. It creates no temporary key
copy and passes no private bytes in argv, stdin, environment or logs. Missing
or drifted public material is reported for the separately owned mutation path;
it never rotates a key. When both private/public files are absent the result is
`missing`; an existing private file with no public counterpart reports `drift`.
An orphan `.pub` and exact-mode violations are refused, matching the original
mutation algorithm's contract (including public mode `0644`, not `0600`). Unsafe
links, ownership and replacement races are also refused. A missing identity in
dry planning needs no prospective key.

The packaged ops-library mutation/recovery algorithm remains byte-identical for
actual creation and reconciliation. No-op probes do not call its temporary-key
derivation path. An owner/group-correct, non-writable identity parent whose mode
has drifted (for example `0750`) is reported as drift and repaired by that
unchanged mutator to `0700`; unsafe ancestry, canonical file modes and orphan
refusal remain strict.

Set the actual local `owner`, `home`, relay `host`/`user` and forwarded `target`.
The connection runs as that owner locally and requires the existing GUI launchd
domain. launchd keeps the SSH process alive (`KeepAlive`) and starts it again
at most every 300 seconds (`ThrottleInterval`) when it exits sooner: an offline
relay costs two attempts per ten minutes, under the crash-loop threshold of
obs-triage `launchd-check` (5 runs). A connection that lived longer is
restarted at once. `manage_identity=True` selects the original identity management;
`relay_home` additionally preserves the existing unprivileged relay authorization
step. Authorization failure occurs before stopping a previously loaded tunnel.
`state="absent"` unloads and removes only the tunnel's named files, preserving
the caller-owned identity and relay authorization.

`retire_identity=True` (only with `state="absent"` and `manage_identity`) also
retires the credentials, in the original removal play's order: the tunnel is
stopped and its files removed, then every relay `authorized_keys` line ending
with ` <identity_comment>` is removed over the same delegated SSH session (when
`relay_home` is set), and only then the private and public identity are
retired by the unchanged ops-library mutator, which renames both files to
`.<name>.remove-<hex>.tmp` quarantines in the same directory instead of
unlinking them (the original removal left the same files). A relay failure stops the run with
the identity in place, so a rerun can revoke it. The revocation keeps the
file's mode and treats a missing `authorized_keys` or `~/.ssh` as already
revoked. Because every line with the comment goes, a retirement with
`relay_home` refuses the generic default `identity_comment`
(`restricted-forwarding`): the comment must be unique to this identity on the
relay account. Status reports
`current` only when the tunnel is absent, no identity (or pending creation
intent) remains and the relay holds no line with the comment; an unsafe or
partial identity is drift and is left to the mutator, which refuses unsafe
entries itself. Verification after the removal does not repeat the relay call.

`ssh_port` defaults to `22`, retaining the original SSH template bytes. An
explicit nondefault port appends a `Port` directive inside the sole managed
`Host` block; values must be in `1..65535`. This supports an owned high-port
SSH fixture without altering any machine's existing SSH service. Installation
remains stopped even when the prior label was enabled and loaded; that is a
changed first transition, not a no-op. Use `status` to inspect the job and `check` to verify HTTPS through the tunnel.
After disabling automatic login start, `stop` confirms success only when
launchd reports the named job missing from the owner's GUI domain. If the
controller reports “Cannot determine tunnel state”, run the indicated
`launchctl print` command in the owner's logged-in GUI session and retry
after resolving the error. Automatic login start may already be disabled.

The PR-path-triggered and manually dispatchable `Native Mac applications integration` workflow builds and installs
the exact requested Git wheel, requires actual ARM Darwin and the non-root
hosted-runner identity, and proves real OpenSSH derivation with unchanged fixture
metadata across twenty repeats. Its evidence records explicit pass/fail status,
cleanup (including cleanup errors), and limitations. The metadata observer covers
the owned fixture tree; it does not claim a whole-host filesystem syscall trace.
It creates only disposable owned identities, never uses an inventory host or
changes SSH authentication. GitHub's current [runner reference](https://docs.github.com/en/actions/reference/runners/github-hosted-runners)
lists `macos-15` for ARM; the fixture independently checks the actual architecture.

The same workflow runs one hosted job per owned fixture: descriptor identity and
Darwin uv as the runner, then tunnel, OpsGate, llama-server, Voxhelm control
plane and remote worker as root through the runner's existing sudo. Root
fixtures create unique accounts, labels, ports and a private root; cleanup
removes only those, waiting for the exact PIDs of their launchd jobs and
spawned helpers, and always writes a receipt (including the first failure's
type and code location, never its message) even when setup is refused.

## Delegated authorization transport

Relay authorization uses the original delegated SSH session model: compression,
`ControlMaster=auto` and `ControlPersist=60s`. Set `ssh_connect_timeout` to the
original controller's configured connection budget (default10), and
`ssh_control_path` to its existing absolute control-socket pattern when selected;
`%h`, `%p` and `%r` are supported. For example, a controller configured with
Ansible timeout30 and `/tmp/ansible-ssh-%%h-%%p-%%r` supplies `ssh_connect_timeout=30`
and an absolute `ssh_control_path`, such as
`/Users/operator/.ansible/cp/ansible-ssh-%h-%p-%r`. This keeps the same basename
under the existing owner-private `~/.ansible/cp` directory.
The cache-location deviation from shared `/tmp` is deliberate: an explicit
cache parent must already be a canonical directory owned by the actual owner
with mode0700; existing sockets must be owner-owned mode0600 sockets. The
status fact never creates or hardens that directory. An absent/untrusted cache
uses the ordinary direct SSH fallback. Unselected generic profiles retain
`ControlMaster=no` and `ControlPath=none`.

The multiplex profile affects only delegated relay authorization.

Existing identity and strict initial-connection known-host checks remain mandatory.
An explicit multiplex profile trusts a same-owner previously authenticated cached
session, like the original Ansible controller; it does not revalidate known hosts
on each reused channel. Existing shared `/tmp` control sockets are never used or
modified. Planning checks
actual relay authorization, and any changed install actually converges it before
stopping the local job. A relay failure is not treated as success. The local
post-install verification then checks identity, resources, disabled state and
absence of the named GUI job without another remote authorization roundtrip,
matching the original local role. SSH retains its connection deadline; the port's
invented whole-command30-second limit is removed for this original delegated
step. Local subprocess and stop/listener bounds remain unchanged.

For an isolated repair, dispatch the native workflow with `fixture=tunnel` and
an exact implementation SHA. The default `all` and PR selection retain all seven
owned fixtures. No inventory target is accepted by this workflow.

## Transport repair qualification

The isolated [owned ARM Darwin tunnel run](https://github.com/ephes/ops-deploy/actions/runs/40609684700)
built the exact reviewed implementation wheel, verified all 617 expected tracked
resource bytes in its noneditable install, and proved a real multiplex master.
Four stopped/absent recovery states repeated without managed changes. Invalid
identity and relay connection failures preserved the running GUI job; cleanup
closed the owned master and removed its socket and private cache directory.
The native receipt does not enumerate extra installed files or assert a Git
`direct_url`; those are separate controller checks.

The combined [full CI matrix](https://github.com/ephes/ops-deploy/actions/runs/40611069357)
passed on Python 3.12 and 3.13. A separate fresh immutable controller check
enumerated all 640 package files, matched the full set and bytes to Git, and
verified its noneditable exact Git provenance. Actual normal owner-session
default recovery, explicit repeat and convenience deploy/check also succeeded;
the three deploy calls executed only read-only verification with zero managed
changes or uploads. Recovery retained the already-stopped job, resources,
identity and relay authorization. Earlier deployment failures remain in the
operator receipt; this is successful recovery rather than a new stop transition.
Normal private-cache socket/session I/O is not a whole-host zero-I/O assertion.
