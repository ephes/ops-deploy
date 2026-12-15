# happy_agent (macOS)

`HappyAgentConfig` and `deploy_happy_agent` run a standalone
[Happy Agent](https://github.com/slopus/happy-agent) daemon as a system
LaunchDaemon under an unprivileged account (normally the `agent_user`
account `vibe`). The owner's own Happy installation stays untouched and
connects to it as a remote over Tailcat.

```python
from ops_deploy.services.happy_agent import HappyAgentConfig, deploy_happy_agent

deploy_happy_agent(
    HappyAgentConfig(
        version="2026.12.3",
        archive_sha256="<sha256 of happy-agent-2026.12.3-darwin-arm64.tar.gz>",
        profile_name="Owner",
        profile_email="owner@example.org",
    ),
    secrets={"api_token": "<43 base64url characters>"},
)
```

Connect as root. Deploy `agent_user` first: the account and its home must exist.

## What a deploy converges

| Part | Behaviour |
| --- | --- |
| Binary | The pinned release `happy-agent-<version>-<target>.tar.gz` is downloaded with the system `curl`, checked against `archive_sha256`, its single member extracted (no other tar entry is written), checked with `codesign --verify --strict` and installed root-owned `0755` as `<install_dir>/<version>/happy-agent` (default `/usr/local/libexec/happy-agent`). The account cannot replace it, and the daemon does not update itself |
| Config | `~/Happy/Config/happy.toml` of the account, `0600`, replaced whenever it differs, but only when it is missing or carries this deploy's header: an existing file without it (a real Happy installation of the named account) stops the deploy and is not replaced. Directory modes the account broke itself (`~/Happy` without search permission) stop the status probe; the account repairs them. Root never opens a path in the account's home: a child running as the account (`sudo -u`) reads and writes this file and its directories. The account can still edit its own config between deploys; the next deploy puts it back. Contents: `[profile]`, `[feature.team] enabled = false`, `[api] token` (the secret `api_token`), `[feature.tailcat]`, `[defaults] permission_mode` (default `auto`, never Full access), `[harnesses.happy] providers` (default `["codex"]`: Claude subscriptions run only through the unmodified Claude Code, the `claude_code` harness), the `claude_code` and `codex_cli` harnesses and, for each `claude_accounts` ID (default none), an account table `[providers.<id>]` with `type = "claude"` and `credential_isolation = true` (no credential, so the account never falls back to the account user's own Claude login). Credentials never go into this file: `happy-agent-ctl` saves them through the API into the daemon-owned `~/.happy/agent/runtime.toml` |
| LaunchDaemon | `/Library/LaunchDaemons/<launchd_label>.plist` (default label `de.wersdoerfer.happy-agent.<user>`): `UserName`/`GroupName` the account, `HOME`, `PATH`, `CODEX_HOME`, `Umask` `077`, `RunAtLoad`, `KeepAlive`, logs in `log_dir` (default `/var/log/happy-agent-<user>`, `0700`, owned by the account) |
| Control tool | `<install_dir>/happy-agent-ctl` (root-owned) and `<install_dir>/<launchd_label>.json` (paths only, no secrets) |
| Restart | A changed plist reloads the job (bootout, bootstrap); a changed binary or config restarts it with `launchctl kickstart -k` (SIGTERM, a graceful shutdown); an unchanged deploy leaves the running daemon alone. `<install_dir>/.restart-pending-<launchd_label>` marks a restart that has not happened yet (a failed kickstart): the next deploy restarts the daemon |
| Trusted paths | `install_dir`, the parent of `log_dir` (default `/var/log`, resolved through the `/var` symlink) and `/Library/LaunchDaemons` must be root-owned, without group/other write bits and without a write ACL along their whole path, symlink targets included; otherwise the deploy stops. `log_dir` must be `/var/log/happy-agent-<name>` (the account owns it; a symlink there is refused) and `install_dir` must not lie in `/var/log`. A symlink on these paths must be root's, without `..` in its target; root-side work then uses the resolved paths. The control tool and its JSON must have no write ACL; a file with one is rewritten. The account must not be root. The control tool is run from the resolved `install_dir` |
| Connection entry | Only with `connection_reader` (default none): `<install_dir>/<launchd_label>.connection` (not `*.json`, which the control tool reads as instance configs), the control tool's `connection --json` line (`id`, `name`, Tailcat `address`, `port`; never the token), owned by that account with group `wheel`, `0400`, without any ACL. Written after the health check when a read-only `connection-status` probe finds it missing or different from the daemon's entry with the planned id, name and port, and after every converge (a restart may change the address). It lets a deploy controller that logs in as that account without passwordless sudo (atlas: the owner) read the address for [happy_connections](happy_connections.md); a refused `sudo -n` would alert the owner. Without a reader an entry left from before is removed by the converge |
| `enabled = false` | Unloads the job and removes the plist and the connection entry; binary, config and the account's data stay |

The verify step waits up to 120 s for the authenticated `/v0/health` to report
`ready` and, with Tailcat on, for its address.

`node_name` (default: `connection_name`) is the installation's display name
(`config.node.name`). Happy Agent keeps it in its database from its first
start on (`[node] name` in `happy.toml` only names a fresh installation, which
otherwise takes the Mac's name), so the deploy sets it through the API: a
read-only check (`happy-agent-ctl node-name --check`) and, when it differs,
`happy-agent-ctl node-name` (`PATCH /v0/config`) after the converge. Happy
Desktop labels the remote machine with this name and shows its first letter
in the connection rail when the node has no avatar; give every daemon a name
whose first letter differs from the owner's other machines.
[happy_connections](happy_connections.md) registers the daemon in the owner's
own Happy Agent.

## happy-agent-ctl

Run as root (`sudo /usr/local/libexec/happy-agent/happy-agent-ctl ...`; it
starts with `#!/usr/bin/python3 -I`). Before it touches the daemon's token,
socket, Tailcat files or projects it drops root for good and runs as the
account, so the account's files cannot steer root. It prints no token or
credential and only short validated values from the daemon (anything else
shows as `?`). `verify` fails when the daemon config cannot be read or no
account is found; `selftest` fails unless every `selftest_probe_paths` entry
was tried and denied.

| Command | What it does |
| --- | --- |
| `health [--wait N]` | launchd state, API readiness with the daemon and protocol version (`api: ready (version 2026.12.3, protocol 36)`), Tailcat, the accounts and their credential source |
| `claude-token [ACCOUNT]` | reads a token from `claude setup-token` (hidden prompt or stdin) and saves it for the account (default `claude`) with `PUT /v0/providers/<account>/token`, then runs one inference check |
| `claude-token --new` | the same for a further Claude account, never `claude`: the first `claude_accounts` ID that the daemon lists and still has switched off (it turns on with the token). It stops before reading a token when none is free, and chooses again under a lock (`~/.happy/agent/happy-agent-ctl.lock`) after reading it, so two runs never fill the same account. With none free: add an ID to `claude_accounts` and deploy. Happy Agent 2026.12.3 cannot add accounts through its API (`POST /v0/providers` answers `404`); a daemon whose health reports `providerAccounts` gets `POST /v0/providers` instead |
| `codex-login` | `codex login --device-auth` as the account (its own `CODEX_HOME`, a file login), then a provider scan and one inference check |
| `verify [ACCOUNT ...]` | one inference check per account (default: every enabled account with a credential) |
| `connection --output FILE` | reads the Tailcat address and daemon token in a child running as the account, then writes the `[connections.<id>]` entry for the owner's Happy, `0600`, as the invoking user (needs `sudo` from that user) |
| `connection --json` | prints `id`, `name`, the Tailcat `address` and `port` as one JSON line, without the token: what a deploy controller reads to write the entry with [happy_connections](happy_connections.md), taking the token from its own secrets. The address is unguessable and only reaches Happy's authentication boundary, but treat it as private |
| `node-name [--check]` | the daemon's display name: `--check` prints `current` or `changed` and changes nothing; without it, waits for the daemon (`--wait`, 120 s) and sets `node_name` with `PATCH /v0/config` when it differs |
| `selftest` | registers a scratch project, opens a terminal in the daemon that checks who it runs as and that each `selftest_probe_paths` entry is unreadable, prints `PASS`/`FAIL` and archives the project. A smoke test of a cooperative daemon: the result file lives in the account's scratch project, so a compromised account could fake it; the isolation proof is agent_user's check, run by root |

Never copy the owner's own Claude or Codex login (keychain item,
`.credentials.json`, `auth.json`) to the account: each account gets its own
setup token or device login.
