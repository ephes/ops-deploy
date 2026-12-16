# agent_user (macOS)

`AgentUserConfig` and `deploy_agent_user` give coding agents a separate,
unprivileged macOS account (normally `vibe`), so that a prompt injection or a
malicious package in an agent run cannot read the owner's SSH keys, SOPS key,
keychain, tokens or session logs. It is the first layer only: network filters,
narrow credentials for the account and a controlled way back (merge, deploy)
are separate steps.

```python
from pathlib import PurePosixPath
from ops_deploy.services.agent_user import AgentUserConfig, deploy_agent_user

deploy_agent_user(
    AgentUserConfig(
        uid=600,
        gid=600,
        owner="owner",
        owner_home=PurePosixPath("/Users/owner"),
        owner_private_paths=(PurePosixPath("/Users/owner"), PurePosixPath("/Users/owner/.claude")),
        probe_paths=(PurePosixPath("/Users/owner/.ssh/config"),),
    )
)
```

Connect as root (the deploy fails otherwise). The host needs `/usr/bin/python3`
(3.9+), `dscl`, `dseditgroup`, `defaults`, `dscacheutil`, `dsmemberutil`,
`launchctl` and `sudo`.

## What a deploy converges

| Part | Behaviour |
| --- | --- |
| Group | `group` with `gid` (created, or its GID changed); a GID of another group is refused |
| Account | `user` with `uid` (at least 501, so tools like Little Snitch treat it as a person), primary group `group`, `home`, `shell`, `real_name`, hidden (`IsHidden` and the login window list), `Password` `*` and no `AuthenticationAuthority`: no password, no interactive login. A UID of another account is refused |
| Older record | An existing record with the same name and another UID is renumbered only when that UID is `replace_uid` and no process runs under it; otherwise the deploy stops |
| Groups | Explicit membership in `forbidden_groups` (default `staff`, `admin`, `com.apple.access_ssh`) is removed |
| Stale processes | A process of the account (effective or real UID, so a setuid program it started counts) whose kernel credentials still hold one of `forbidden_groups` (effective, real, saved or supplementary GID, read with `sysctl` `KERN_PROC_PID`) is drift. Forbidden groups are compared by GID as the directory resolves their names. After the record is converged, `apply` flushes the directory and membership caches (a failed flush stops the deploy before any signal) and sends `SIGTERM`, after 30 s `SIGKILL`, to each such process; right before each signal the process's start time, UID and groups are read again, which narrows (but cannot close) the window in which a PID is reused for another process. launchd restarts its jobs (the account's Happy Agent daemon, the per-user system agents) with the corrected groups; once something was signalled, a second scan 12 s after an empty one (launchd's default restart throttle is 10 s) catches a job restarted with the old groups and signals it even past the phase's deadline. This is a bounded check: a job with a longer `ThrottleInterval` can restart after `apply` and `verify` have finished; the next deploy (and its dry run) would show it. Processes that keep holding a forbidden group after both rounds stop the deploy. A `gid` that is itself one of `forbidden_groups`, or a `group` whose current GID is one (an alias), is refused before anything changes, and `group` must not be named in `forbidden_groups`. This ends any agent run of the account that started before the fix: it ran with that group |
| Home | `home` (default `/Users/<user>`) mode `0700`; `home_dirs` (default `projects`, `workspaces`, `.config`, `.local/bin`) mode `0700`. A home owned by another UID is moved to `legacy_home_archive` (root-owned, `0700`, ACL dropped first); without that setting the deploy stops. The home's and the archive's parent directories must be root-owned, without group/other write bits, write ACL or symlink. Root creates only the home itself; the directories and seed files below it are created by a child running as the account (`sudo -u`), and symlinks there are refused, never followed |
| Seed files | `.zshrc` and `.zprofile` (`umask 077`, `PATH`), `.codex/config.toml` (`cli_auth_credentials_store = "file"`: the account has no usable keychain) and, with `git_name` and `git_email`, `.gitconfig`. Created once with `O_EXCL`/`O_NOFOLLOW`, never replaced: they belong to the account afterwards |
| Owner paths | Each `owner_private_paths` entry loses its group and other permission bits; nothing is ever added, missing paths and symlinks are skipped, and a path whose directories include a symlink, a directory of any account but root and `owner`, or one others may write (group/other write bits, except on a root-owned sticky directory such as `/Users/Shared`; an allow-write ACL) stops the deploy; a path with a missing directory is skipped. `owner_home` must be in the list |
| Orphaned paths | Each `orphaned_paths` entry (a directory a deleted account left behind, such as a removed service account's home) is deleted when the directory and everything in it belong to UIDs without an account record and lie on its parent's file system. One entry of an existing account (by UID lookup), a mount point at or below the path, a symlink or a non-directory at the path stops the deploy; all paths are checked before any is deleted. Deletion goes entry by entry through open directories without following links, every entry checked again (fresh account lookup, inode compared) right before it goes; an entry that turns foreign meanwhile stops the deploy and stays, the orphaned entries deleted until then are gone. A process still running under the deleted UID can change the tree during the cleanup, but it can only move in what it may already delete itself (a rename needs write access to the source directory; deleting a hard link removes only that name). The paths must lie at least two levels below `/`, must not repeat or contain each other, must lie outside `home`, `owner_home`, `legacy_home_archive` and `check_dir` (all compared case- and Unicode-normalization-insensitively), and their parent directories must be root-owned as for the home. Missing paths are skipped, so the entry can stay after the cleanup |
| Isolation check | `<check_dir>/isolation-check` (default `/usr/local/libexec/agent-user`), root-owned `0755`, below root-owned parents; `verify` runs it only after checking the parents and the content again |

## The isolation check

Every deploy ends with the check, run as the account in its own launchd
context (`launchctl asuser <uid> sudo -n -u <user> env -i ...`, the
"Background" session a daemon of that account gets). It prints one `PASS` or
`FAIL` line per check and fails the deploy on any `FAIL`:

- the process runs as `user` and holds none of `forbidden_groups` (compared
  by GID, so an alias name counts);
- `owner_home` cannot be listed or written, each `probe_paths` entry cannot be
  opened (permission denied; a missing file does not count);
- `security find-generic-password -s <service>` finds nothing, for each of
  `keychain_services`, also in the owner's login keychain named by path
  (`<owner_home>/Library/Keychains/login.keychain-db`);
- `ssh-add -l` reaches no agent, neither without `SSH_AUTH_SOCK` nor through
  any of launchd's per-session sockets (`/var/run/com.apple.launchd.*/Listeners`);
- `sudo -n true` is refused, `sudo -n -l` lists no passwordless rule, and `write_probe_dir` (default `/opt/homebrew/bin`)
  is not writable;
- `pbpaste` returns nothing;
- `ps -E` shows no environment of another account's processes.

Before it starts the check, `verify` asks sudo as root for the account's policy
(`sudo -n -l -U <user>`) and fails unless the account may run nothing, fails
when the record's `PrimaryGroupID` is not `gid`, and fails when a running
process of the account still holds one of `forbidden_groups` (see "Stale
processes" above).

## After a macOS update

A macOS update can recreate local account records from its migration
template. On studio the update to 27.3 (2026-12-16) recreated `vibe` with
`PrimaryGroupID` 20 (`staff`) instead of its own group: every process the
account started afterwards (its Happy Agent daemon, launchd's per-user agents,
agent runs) held `staff` and could read the owner's group-readable files
outside the tightened `owner_private_paths`. Run `just deploy-one agent_user`
for the host after every macOS update, minor ones too: the dry run reports the
record and the processes as drift, the deploy restores the group and restarts
the processes, and the check proves it. Until then `agent-run-vibe start`
refuses (see [agent_run_vibe](agent_run_vibe.md)).

It never prints file contents, keychain items, clipboard text or other
processes' arguments. A dry run (`status`) does not run it; a deploy always
does, also when nothing changed, so a repeated deploy is the regression test
(for example after a macOS update).

## What it does not cover

The account still shares the machine's network position (LAN, tailnet,
loopback services of the owner), `/tmp` and `/Users/Shared`, and whatever
credentials it is given itself. Keep those narrow and add a packet filter.
