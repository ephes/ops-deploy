# agent_run_vibe (macOS)

`AgentRunVibeConfig` and `deploy_agent_run_vibe` install `agent-run-vibe`, a
root-owned starter that runs one agent-run worker as the unprivileged agent
account (normally the [agent_user](agent_user.md) account `vibe`). The
owner's runner stays the owner; only the worker process and its workspace
belong to the agent account. One sudoers rule lets the owner's account (the
`caller`) call the program, with fixed verbs and no other argument.

```python
from ops_deploy.services.agent_run_vibe import AgentRunVibeConfig, deploy_agent_run_vibe

deploy_agent_run_vibe(AgentRunVibeConfig(caller="owner", caller_home="/Users/owner"))
```

Connect as root. Deploy `agent_user` first: the account, its home and
`~/workspaces` must exist. The worker profiles need the account's own logins
(Codex: `happy-agent-ctl codex-login`, a file login in `~/.codex`); never copy
the owner's.

## What a deploy converges

| Part | Behaviour |
| --- | --- |
| Program | `<install_dir>/agent-run-vibe` (default `/usr/local/libexec/agent-run-vibe`), root-owned `0755`, Python 3.9+ stdlib, started as `/usr/bin/python3 -I` |
| Config | `<install_dir>/config.json`, root-owned `0644`, no secrets: account, home, worker `PATH`, `codex` path, enabled profiles, allowed models and efforts, blocked run-name tokens, limits |
| Run records | `state_dir` (default `/var/db/agent-run-vibe`) and its `runs/`, root-owned `0700`: one directory per attempt with `record.json` (pids, start times, state, exit) |
| Audit log | `audit_log` (default `/var/log/agent-run-vibe.log`), root-owned `0644`: JSON lines for `start` (and the worker's `exit` with its duration), `stop`, `collect`, `cleanup`, `token-store` and every refusal of these verbs (time, verb, attempt, run, profile, model, account, caller, exit or reason), never a brief or report. `status` (the runner asks once a minute) is not logged |
| sudoers | `/etc/sudoers.d/agent-run-vibe`, root-owned `0440`: `<caller> ALL = (root) NOPASSWD:` the program with exactly one of `start`, `stop`, `status`, `collect`, `cleanup` and no further argument (no wildcard), `Defaults!` `env_reset, !setenv, !use_pty, !log_output`. Written last, first as a dot file (sudo skips those) that `visudo -c -f` must accept, then renamed; when `visudo -c` refuses the whole policy afterwards the previous file (or none) is put back and the deploy stops |
| Existing directories | `install_dir`, `state_dir` and its `runs/` are created root-owned; one that exists under another owner stops the deploy (its run records could not be trusted), root's own gets its mode fixed. `install_dir` may only contain letters, digits, `.`, `_`, `-` and `/` (it is a sudoers command path) |
| Trusted paths | The parents of `install_dir`, `state_dir`, `audit_log` and `/etc/sudoers.d` must be root-owned, without group/other write bits or a write ACL along their whole path, symlinks root's; root works on the resolved paths |
| `enabled = false` | Removes the sudoers rule first, then the program, its config and the stored Claude tokens; run records and the audit log stay |

## The program

```
sudo -n /usr/local/libexec/agent-run-vibe/agent-run-vibe start   < job.json   # worker output on stdout/stderr
echo <attempt> | sudo -n .../agent-run-vibe status                            # one JSON line
echo <attempt> | sudo -n .../agent-run-vibe stop
echo <attempt> | sudo -n .../agent-run-vibe collect                           # {"files": {"report.out": ...}}
echo <attempt> | sudo -n .../agent-run-vibe cleanup
```

- **Input only on stdin.** `start` reads one JSON object with exactly the
  keys `attempt` (a UUID), `run` (an agent-run run name), `profile`, `model`,
  `effort`, `brief`, for the Claude profiles `account` and, for `claude-code`,
  `repo` and optionally `base`, `author` and `source`, on one line (at most `max_input_bytes`,
  default 1 MiB); with `source` that many bytes of a git bundle follow. The other verbs read one attempt id. The program takes no path from the caller.
- **Fixed profiles.** `profiles` switches them on. `codex-scout` (default):
  `codex exec --ephemeral --json --skip-git-repo-check -s read-only
  -c approval_policy=never -m <model> -c model_reasoning_effort=<effort>
  -C <ws> -o <ws>/.agent-run/report.out -`, model and effort from
  `codex_models` and `codex_efforts`. `claude-scout` (enable it in
  `profiles`, then `agent-auth sync --only-starter`): `claude -p` with
  `--tools WebSearch,WebFetch` only, so no shell and no file tool; permission
  mode `dontAsk`, no settings, hooks, skills or MCP servers of the account, a
  config directory inside the workspace, the final message in `report.out`.
  Model, effort and `account` (only for the Claude profiles) from
  `claude_models`, `claude_efforts` and `claude_accounts`. Never
  `--dangerously-bypass-approvals-and-sandbox`, never `bypassPermissions`.
  `selfcheck` and `selfcheck-sleep` run fixed shell scripts and only for root
  (the verify step); through sudo they are refused.
- **`claude-code`** (enable it in `profiles` and set `repo_owners`) works in a
  repository. Before the worker starts, the account clones
  `https://github.com/<repo>` (an owner from `repo_owners`; branch `base` or
  the default one) into `<ws>/repo` with no login, no git configuration and no
  prompt, so a private repository fails (exit 69). Its code can come from the caller
  instead: `source` is the size of a git bundle of the branch `base` (at most
  `max_source_bytes`, default 256 MiB) that follows the job on stdin. Only for a
  repository listed in `private_repos` (default: none, else exit 65); root passes the
  bytes to the account's `_clone` unread and the account gets no login. `HOME` is `<ws>/home`, empty
  and closed to commands: Claude also starts `zsh` outside the sandbox, with
  the token, and that would run a planted `.zshenv`. Tool caches are in
  `<ws>/cache`, start empty and go with the workspace. Claude gets its file, search
  and web tools and `Bash`, with fixed `--settings`:
  - Commands run only in Claude Code's sandbox (macOS Seatbelt); Claude does
    not start without it, no command may leave it. They read and write the
    clone, `<ws>/cache` and `$TMPDIR`, read the system's files but nothing else
    below `/Users`, reach only `code_domains` (package registries, GitHub's
    public files), open no local port and cannot look at other processes.
  - The file tools are bound to the same two folders and may not touch the
    clone's `.git/config` and `.git/hooks` (commands may not either).
  - With `author` (`name`, `email`) the worker starts on the branch
    `impl/<run>`, and `collect` also returns `bundle`: `state` (`bundle`, `none`
    or `failed` with `reason`), `head`, `base`, `branch`, `clean` and, as base64,
    a git bundle of the commits since the clone's start (at most
    `max_bundle_bytes`, default 20 MiB). Git reads the clone for that inside
    `sandbox-exec`, without network, writes, other programs or other files
    below `/Users`: a configuration the worker planted runs nothing. The caller
    must treat the bundle as a stranger's data.
- **Claude tokens.** `token-store ACCOUNT` (token on stdin) keeps an
  account's `claude setup-token` token in `state_dir/tokens/` (root, directory
  `0700`, file `0600`). The verb is not in the sudoers rule: only root reaches
  it, `agent-auth` calls it as `ssh root@HOST`. `start` hands the token to the
  worker as the first line of stdin, where the shell moves it into Claude's
  environment and passes only the brief on, through a pipe (Claude reads a
  file on stdin from its start, so it would see the token in its prompt): never on a command line (`ps`, sudo's log), never in the audit
  log. Without a token `start` refuses (exit 69).
- **Refusals before anything starts** (exit 64/65/69/75, no worker): input
  too large, unknown keys, an attempt already started, a run name with one of
  `blocked_name_tokens` as a whole token (default `bookkeeping`, `mail`,
  `paperless`, `remarkable`: lane work needs the owner's own access), a model
  or effort outside the lists, a profile not enabled. A call through sudo by
  any account but `caller` (`SUDO_USER`/`SUDO_UID`) is refused as well.
  `start` also refuses (exit 69) while the account's groups as sudo would
  give them (`getgrouplist` with its primary group, compared by GID) include
  one of `forbidden_groups` (default `staff`, `admin`, `com.apple.access_ssh`, as in
  [agent_user](agent_user.md)): a macOS update can reset the account's primary
  group to `staff`; `just deploy-one agent_user` restores it.
  `blocked_name_tokens` must not contain `agent`, `run`, `vibe` or `verify`:
  the verify step runs as `agent-run-vibe-verify`.
- **The worker** runs as the account in its own launchd context:
  `launchctl asuser <uid> sudo -n -u <user> env -i HOME USER LOGNAME SHELL
  LANG PATH TMPDIR [CODEX_HOME] /bin/sh -c 'umask 077; cd <ws>; exec ...'`,
  in a new process group, the brief on stdin (a root-only unlinked temporary
  file), its stdout and stderr straight to the caller: root never reads the
  worker's output. `claude-scout` gets `CLAUDE_CONFIG_DIR` and
  `CLAUDE_CODE_SUBPROCESS_ENV_SCRUB` instead of `CODEX_HOME`, its token from
  stdin (above), and its stdout goes to `report.out`; `claude-code` likewise,
  but without that variable (it would switch the permission mode) and with its
  own `HOME`, cache folder and certificate file, started in the clone; there
  the sandbox keeps the token from the commands. The workspace is
  `<home>/workspaces/ws-<run>-<attempt[:8]>`.
- **Root never touches the account's files.** A child running as the account
  (`sudo -u <user> /usr/bin/python3 -I <program> _mkws|_clone|_collect|_cleanup`)
  creates the workspace (`mkdir`, fails when the name exists), reads the
  result files (`O_NOFOLLOW`, regular files only, at most `max_report_bytes`
  each) and removes the workspace; root passes the collect output on, capped
  at about six times `max_report_bytes`, without parsing it. Those helper
  verbs refuse to run as anyone but the account.
- **Process control.** `start` stays the worker's parent and records its
  process group; every second it also records the account's processes it
  finds in that group or below it (Codex starts each command in a process
  group of its own) by pid and start time. The worker's processes are: its
  group while the leader is the recorded one, the remembered processes that
  still have the same start time, and every descendant of these; only
  processes of the account or the root `sudo` leader count, and no other
  process of the account (its Happy Agent daemon) is touched. `stop` (or a
  TERM/INT/HUP to `start`) sends TERM to each of them, again to every new one
  it finds while it waits (it keeps what it found, so a process whose parent
  exits meanwhile is still signalled), and KILL after `stop_grace_s`
  (default 30 s). A `stop` while `start` is still preparing is
  seen right before the launch: the worker is not started. When `start` fails
  after the launch, it sends KILL to the worker's group while the leader is
  still its unreaped child, then stops what is left. `start` ends the group
  itself after `max_runtime_s` (default 12 h) and when processes the worker
  left behind still run `leftover_grace_s` (default 300 s) after it exited.
  `status` reports `running`, `exited` (with the exit code), `lost` (the
  starter died) or `unknown`, plus the group's process count and CPU seconds.
  `collect` and `cleanup` refuse while the attempt runs.

## Verify

Every deploy (also an unchanged one) ends with a check that starts no model:
`visudo -c` accepts the policy; `sudo -l -U <caller>` lists each verb;
`<caller>` runs `status` through `sudo -n` and is refused for the program with
another argument and for `token-store`; a `selfcheck` worker reports that it runs as the account in
the `Background` launchd context, cannot list `caller_home`, has only the
fixed environment variables and no ssh agent, and plants a symlink
`report.out -> /etc/master.passwd` that `collect` does not follow; `cleanup`
removes workspace and record; a `selfcheck-sleep` worker with a child is ended
by `stop` with nothing left; an oversized input is refused, and, when
`blocked_name_tokens` is not empty, a run name with its first token.

## Security notes

- Residuals of process control: a pid is signalled a moment after `ps`
  listed it (macOS has no pidfd), so a process that exits and whose pid is
  handed out again within that moment could be hit; macOS hands out pids in
  ascending order up to 99999. A process that leaves the worker's group and
  loses its parent within a second of its start (a double-forked daemon) is
  not found, and neither is a background child of a command whose shell
  exits within that second. For `codex-scout` such a process still runs in
  Codex's read-only sandbox (no writes, no network), so it can only use CPU.
  For `claude-code` it stays in Claude's sandbox as well: it can use CPU and
  change files of its own workspace until `cleanup`, which only alters what
  the caller checks anyway; the network ends with Claude's proxy. Once
  `start` saw the worker's last process end, the attempt has no processes
  for `status`, `stop` or `cleanup` (no reused group id can be mistaken for
  it). Finding the worker's processes by an environment tag would
  close that gap, but needs root to read the environment of the account's
  processes, its Happy Agent daemon's included; not done.
- The helpers run as the account: a symlink the account placed in its own
  workspace can only make them read or delete what the account may read or
  delete anyway.

- The rule is a bridge from the caller down to the agent account: any process
  of the caller can start workers and spend the account's quota, nothing more.
  The program runs nothing of the caller's as root; `codex` (owned by whoever
  installed Homebrew) runs only after the switch to the account.
- The account shares its UID with its Happy Agent daemon: such a process can
  read a worker's environment and files. Keep tokens out of the worker
  environment where possible; a separate UID would be the next step. A
  `claude-scout` worker has its token in the environment: it is good for
  inference on that account only, and the daemon holds the same one already.
- **The token and the code a `claude-code` worker runs.** Tests and build
  scripts of the repository run as the account while the token sits in the
  environment of the Claude process. What keeps them apart is Claude Code's
  sandbox: checked with a dummy value (2026-12-28), a command in it finds the
  value neither in its own environment nor in any process, while a process of
  the same account outside the sandbox can read it. Anthropic does not call
  that sandbox a security boundary, so a hole in it (or in macOS Seatbelt)
  would expose the account's inference tokens, no GitHub or other login. The
  answer then is to revoke and renew the token (`agent-auth setup`).
- `$TMPDIR` of the commands is `/tmp/claude-<uid>` (Claude Code sets it,
  `CLAUDE_CODE_TMPDIR` does not change it), shared with the account's
  other Claude sessions; they may see each other's temporary files.
- `WebFetch` fetches from this Mac, so a Claude worker can also reach pages in
  the local network that need no login, as every process of the account can.
