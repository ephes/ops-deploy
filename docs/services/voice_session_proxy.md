# voice_session_proxy

A loopback HTTP proxy on the Home Assistant host, between Home Assistant's
built-in voice bridge (the `llama_cpp` conversation agent) and the OpenClaw
gateway. Home Assistant sends a new `user` (its conversation id) with every
voice interaction and appends the current time to the system prompt, so every
spoken question started a cold OpenClaw session. The proxy gives all voice
turns of one day one shared, warm OpenClaw session:

- for `POST /v1/chat/completions` with a JSON object body, `user` becomes
  `<session_prefix>-<YYYY-MM-DD>`; the voice day rolls over at
  `rollover_hour` local time (`timezone`);
- the line "Current time is HH:MM:SS. Today's date is YYYY-MM-DD." is removed
  from system and developer messages;
- only the system and developer messages and the last user message are
  forwarded, because the OpenClaw session already holds the earlier turns.
  A request without messages, or whose last message is not a user message,
  keeps its content, including its `user`.

The proxy handles `GET` and `POST` only (any other method gets `501`). It
forwards a `GET` without a body and reads a `POST` body by its
`Content-Length` only: a chunked `POST` without that header reaches the
gateway with an empty body. Other requests (`/v1/models`, other paths, a chat
body that is not a JSON object) reach the gateway unchanged within these
limits. Home Assistant's requests fit them. Of the request
headers only `Authorization`, `Content-Type`, `Accept` and `User-Agent` are
forwarded. The response status, headers (without `Connection`, `Keep-Alive`,
`Transfer-Encoding` and `Content-Length`) and body are passed on as they
arrive, including streamed responses; the proxy answers with HTTP/1.0 and
closes the connection after each response.

The deploy holds no secrets. Home Assistant's `Authorization` header for the
gateway passes through the proxy; the proxy neither stores nor logs it. It
stores nothing and logs one line per request to the journal: method, path
without the query string, status, session key and duration, never the request
or response text (`journalctl -u voice-session-proxy`).

```python
from ops_deploy.services.voice_session_proxy import VoiceSessionProxyConfig, deploy_voice_session_proxy

deploy_voice_session_proxy(cfg=VoiceSessionProxyConfig())
```

## Configuration (`VoiceSessionProxyConfig`)

| Field | Default | Notes |
|---|---|---|
| `service_name` | `voice-session-proxy` | the unit `voice-session-proxy.service` |
| `user` | `voice-session-proxy` | name of the systemd `DynamicUser`; no account is created |
| `site_path` | `/usr/local/lib/voice-session-proxy` | holds `voice_session_proxy.py` |
| `listen_port` | `18790` | 1024 to 65535; the proxy always listens on `127.0.0.1` |
| `upstream_url` | `http://127.0.0.1:18789` | the OpenClaw gateway; must start with `http://127.0.0.1:` or `http://localhost:` |
| `session_prefix` | `voice-wohnzimmer` | lowercase letters, digits and `-`, at most 41 characters, starting with a letter or digit |
| `rollover_hour` | `4` | 0 to 23, local hour at which the shared session starts a new day |
| `timezone` | `Europe/Berlin` | the unit's `TZ`; an IANA name (`Area/Location`) |

The script reads one more setting the config does not set:
`VOICE_PROXY_UPSTREAM_TIMEOUT` (seconds, default 300) bounds each read from
the gateway. The listener follows the shared bounded-httpd rules (the block
kept identical to `services/_metrics_httpd/files/bounded_httpd.py`): at most
32 connections at once, a 10 s read timeout and 15 s for the request line and
headers. An unreachable gateway answers `503`.

## What it writes

| Path | Owner, mode | |
|---|---|---|
| `/usr/local/lib/voice-session-proxy` | `root:root 0755` | `site_path` |
| `/usr/local/lib/voice-session-proxy/voice_session_proxy.py` | `root:root 0644` | the proxy, standard library only, run as `/usr/bin/python3 -I` |
| `/etc/systemd/system/voice-session-proxy.service` | `root:root 0644` | the unit |

Before any change the deploy refuses to run when a TCP listener on
`listen_port` (loopback or wildcard address) belongs to anything but
`voice-session-proxy.service` (`port_preflight`, read-only, the check
opaq_app uses). It then goes through the shared `service_rollout`: it reloads
systemd when the unit changed, enables and starts the service, and restarts it
when the script or the unit changed (not right after this run started it).
Last, `wait_port` tries `127.0.0.1:<listen_port>` 30 times, one second apart,
until it accepts a connection (read-only; it also runs on a deploy that
changed nothing).

## Unit hardening

The unit runs the script as a systemd `DynamicUser` with
`NoNewPrivileges=yes`, `ProtectSystem=strict`, `ProtectHome=yes`,
`PrivateTmp=yes`, `PrivateDevices=yes`,
`RestrictAddressFamilies=AF_INET AF_INET6` and `MemoryMax=128M`, and restarts
it after 2 s whenever it exits (`Restart=always`). The settings reach the
script as `VOICE_PROXY_*` environment variables in the unit; none of them is
secret.

## Deploy route

ops-control registers the service as `voice_session_proxy` (pyinfra only,
deploy only, host `macmini`). Its `pyinfra_support/voice_session_proxy.py`
accepts five inventory variables, `voice_session_proxy_listen_port`,
`_upstream_url`, `_session_prefix`, `_rollover_hour` and `_timezone`, and
refuses any other `voice_session_proxy_*` variable; `service_name`, `user`
and `site_path` keep their defaults there. In ops-control, review the dry run with
`just pyinfra-check voice_session_proxy macmini`, then run
`just deploy-one voice_session_proxy macmini`. Home Assistant uses the proxy
through `homeassistant_llama_cpp_base_url`; ops-control's
`docs/VOICE_ASSIST_CLANKY_BRIDGE.md` describes that wiring, the measurements
and the rollback.

A script that fails at start never opens the port while systemd restarts
the unit every 2 s, so the deploy fails at the port check; the journal
(`journalctl -u voice-session-proxy`) shows why. A restart loop can open the
port for a moment, so after the port check the deploy also checks that the
unit stays active: it reads the unit's `NRestarts`, waits 5 s (longer than
`RestartSec=2` plus a start), and fails unless `systemctl is-active` reports
the unit active and `NRestarts` is unchanged. A script that fails later than
that, or only on a request, still gives a successful deploy, and so does
another process that takes the port between the preflight and the port
check. The checks do not contact the gateway.

Tests: `tests/test_voice_session_proxy.py` (the day rollover, the request
rewrite, a proxied and streamed request against a local upstream, the
loopback check of `upstream_url`, and the rollout: first deploy, converged
rerun, restart after a script change, the failed port check, a unit that
restarts after the port opened, and a foreign listener).
