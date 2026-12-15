# happy_connections (macOS)

`HappyConnectionsConfig` and `deploy_happy_connections` register remote
[Happy Agent](https://github.com/slopus/happy-agent) daemons, such as the one
[happy_agent](happy_agent.md) runs as an agent account, in the owner's own
Happy Agent, so Happy Desktop offers them as further machines without anyone
typing a connection by hand.

```python
from ops_deploy.services.happy_connections import (
    HappyConnection,
    HappyConnectionsConfig,
    deploy_happy_connections,
)

deploy_happy_connections(
    HappyConnectionsConfig(
        owner="owner",
        config_path="/Users/owner/.config/happy/happy.toml",
        connections=(HappyConnection(id="agent-mac", name="agent@mac"),),
    ),
    secrets={
        "agent-mac_address": "<Tailcat address of the remote daemon>",
        "agent-mac_token": "<API token of the remote daemon>",
    },
)
```

Connect as root or as the owner. The host program works as the owner under a
Python with `tomllib` (`python`, default `/opt/homebrew/bin/python3`; macOS's
own `/usr/bin/python3` is 3.9): started as root with the system Python, it
only starts itself again with `sudo -u <owner>` under that Python before it
opens any path, so root never runs the owner's interpreter; started as the
owner, it switches to that Python, once (a configured Python without `tomllib`
is named, not retried); a connection as another account is refused.

## How Happy Agent keeps remote connections

Happy Agent 2026.12 (API.md, "Remote connections") reads remote standalone
daemons from machine configuration: `[connections.<id>]` tables with `name`,
`address` (the remote's Tailcat address), `port` (default `24779`) and `token`
(the remote's API token) in the user-wide `~/Happy/Config/happy.toml`. Entries
an admin bot adds with `set_remote_connection` live in the daemon-owned
`~/.happy/agent/runtime.toml` instead, and a runtime entry with the same ID
wins. There is no HTTP route that adds a Tailcat connection, and the daemon
reads `happy.toml` only when it starts: **a changed block takes effect after
the owner reloads Happy Agent from Happy Desktop** (or at its next start).

## What a deploy converges

| Part | Behaviour |
| --- | --- |
| Block | One block between the lines `# BEGIN ops-deploy happy_connections` and `# END ops-deploy happy_connections` in `config_path` (default `~/Happy/Config/happy.toml`; a symlink is followed, as the owner). It holds one `[connections.<id>]` table per configured connection, with the address and token from `secrets` (`<id>_address`, `<id>_token`). Everything outside the markers stays byte for byte, line endings included; without markers the block is appended after one blank line. The file is written atomically with mode `0600`; a file with the block that others can read (mode bits or a macOS ACL, `ls -le`) is not current, and the deploy sets `0600` and removes the ACL (`chmod -N`). The file's directory must be the owner's alone (`0700`, no ACL; chezmoi's `private_` directories are), so nobody else can open the temporary file, which is made private before the first byte is written. The path is resolved once; the owner's home and its ancestors are assumed not writable by other accounts (on the owner's Macs `agent_user` keeps the home `0700`) |
| Refusals | Broken markers: every occurrence of a marker text must be a whole line ending in LF (or the end of the file), at most one pair, END after BEGIN; CRLF or a stray CR around a marker counts as broken. While a block is written: a managed ID that the text outside the block defines in any spelling, and text outside the block that is not valid TOML (both read with `tomllib`, so quoting, escapes, dotted keys, inline tables and multi-line values count as TOML reads them); the merged file must parse and contain every managed ID. Connection names or addresses that contain marker text. A `config_path` that is not a regular file of the owner. Addresses and tokens of the wrong shape (the token: 20–200 base64url characters; the address: printable, no quote or backslash) |
| Status | Compares the block's SHA-256 with the planned one, the mode, and whether the whole file parses with every managed ID (TOML table scope runs on past the END line); the block itself (it holds the tokens) travels only on stdin. A conflict outside the block fails the status too |
| `enabled = false` or no connection | Removes the block (and the blank line before it) without the conflict check, but only when the rest still parses; no check |
| Check | Read-only, through the owner's running daemon (`~/.happy/agent/server.sock` and its `token`): `GET /v0/connections` and, for each loaded entry, `GET /v0/connections/<id>/api/v0/health` until `ready` or `health_timeout` (default 60 s, a retry budget: no request starts after it, and each socket operation gets at most what is left of it). An entry that is not loaded yet, loaded with another name, or loaded before `happy.toml` last changed (its mtime is newer than `~/.happy/agent/daemon.pid`, so an address or token change under the same name counts too) prints the owner step "reload Happy Agent from Happy Desktop once" and passes; an up-to-date entry whose remote does not answer fails the deploy. A managed ID that the daemon-owned `runtime.toml` also defines (an earlier `set_remote_connection`) fails it, whether the daemon runs or not: that entry wins over `happy.toml`. Only a missing socket or a refused connection counts as "daemon not running" (passes); a missing token, a timeout or an unreadable answer (roster entries included) fails |

## Keeping the block with chezmoi

When the owner's `happy.toml` comes from a dotfiles manager, that manager must
keep the block. With chezmoi, make the file a modify template
(`modify_private_happy.toml` with the `chezmoi:modify-template` directive)
that writes the managed configuration and then copies the block, markers
included, from `.chezmoi.stdin`:

```
{{- /* chezmoi:modify-template */ -}}
[defaults]
provider = "claude"
{{- $begin := "# BEGIN ops-deploy happy_connections" }}
{{- $end := "# END ops-deploy happy_connections" }}
{{- $parts := splitList $begin .chezmoi.stdin }}
{{- $ends := splitList $end .chezmoi.stdin }}
{{- $beginLines := regexFindAll "(?m)^# BEGIN ops-deploy happy_connections$" .chezmoi.stdin -1 }}
{{- $endLines := regexFindAll "(?m)^# END ops-deploy happy_connections$" .chezmoi.stdin -1 }}
{{- if or (gt (len $parts) 2) (ne (len $ends) (len $parts)) (ne (len $beginLines) (sub (len $parts) 1)) (ne (len $endLines) (sub (len $ends) 1)) (and (eq (len $parts) 2) (not (contains $end (index $parts 1)))) }}
{{-   fail "happy.toml: the happy_connections block markers are broken" }}
{{- end }}
{{- if eq (len $parts) 2 }}

{{ $begin }}{{ index (splitList $end (index $parts 1)) 0 }}{{ $end }}
{{- end }}
```

The deploy appends the block after one blank line, the layout this template
renders, so the two never rewrite each other's part. Both accept the markers
only as whole lines ending in LF (or, for the last line, at the end of the
file), at most one pair, END after BEGIN, and stop otherwise.

## Display names and the connection rail

Happy Desktop labels a remote machine with the remote daemon's own node name
(`config.node.name`, falling back to the connection `name`) and shows, in its
connection rail, the remote's node avatar or else the first letter of that
label (Happy Desktop 2026.12.3: `label.replace(/^@/, "").slice(0, 1)
.toUpperCase()` on a grey tile). There is no per-connection initial or colour.
A node avatar can only be set by the remote's own admin bot
(`set_node_avatar`, no HTTP route), or is taken from the account's macOS
picture when the daemon first starts. Give each remote daemon a node name with
a first letter of its own: [happy_agent](happy_agent.md) sets it from
`node_name`.
