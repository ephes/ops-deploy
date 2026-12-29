# vaultwarden

Port of the `vaultwarden_deploy` Ansible role: [Vaultwarden](https://github.com/dani-garcia/vaultwarden),
the Bitwarden-compatible password manager, installed from the vendor's `.deb`
packages ([vaultwarden-deb](https://vaultwarden-deb.pages.dev/)) as a systemd
service behind Traefik, plus the port preflight of the former playbook that ran the
role. Backup and restore are ported too ([below](#backup-and-restore)),
and so is the `vaultwarden_remove` role (see [Removal](#removal)).

```python
from ops_deploy.services.vaultwarden import VaultwardenConfig, deploy_vaultwarden

cfg = VaultwardenConfig(
    domain="https://vault.example.com",
    secrets=SecretRef("secrets/prod/vaultwarden.yml"),
    smtp_host="localhost",
    smtp_from="vault@example.com",
    traefik_entrypoint="web-secure",
)
deploy_vaultwarden(cfg, store.load(cfg.secrets))
```

ops-control registers it (see its `docs/PYINFRA.md`).

## Secrets

| Key | Required | Used for |
|---|---|---|
| `admin_token` | while the admin panel is enabled | `ADMIN_TOKEN` in `/etc/vaultwarden.env` |
| `admin_enabled` | no (`true`) | the former playbook read the admin panel switch from the secrets file; `true` or `false` |
| `smtp_username`, `smtp_password` | no (empty) | `SMTP_USERNAME`/`SMTP_PASSWORD`; without a user name neither line is written (the role's template) |

An empty or `CHANGEME` admin token is refused while the panel is enabled, as
the role asserts; any other `admin_enabled` value than `true`/`false` is
refused. Values must be single lines (the file is line based). Errors name
keys, never values. `/etc/vaultwarden.env` reaches the host only on stdin
(`secret_file`).

## Configuration (`VaultwardenConfig`)

Defaults follow `vaultwarden_deploy/defaults/main.yml` (ops-library
`540ede2b`).

| Field | Default | Notes |
|---|---|---|
| `domain` | required | `DOMAIN`; the route's host is the domain without scheme and path, and must be a DNS name without a port |
| `apt_repo_url` | `https://vaultwarden-deb.pages.dev` | the repository and its signing key |
| `rocket_address`, `rocket_port` | `127.0.0.1`, `8000` | IPv4 only (the role renders `http://<address>:<port>`); the port preflight and health check use them |
| `websocket_enabled`, `signups_allowed`, `invitations_allowed`, `show_password_hint`, `org_creation_users` | role defaults | `.env` |
| `smtp_host`, `smtp_port`, `smtp_security`, `smtp_from`, `smtp_from_name` | role defaults (`""`, `587`, `starttls`, `""`, `Vaultwarden`) | `smtp_from` is required with `smtp_host` (the role's assertion) |
| `smtp_auth_mechanism` | `Plain` | the template's `default('Plain')` |
| `smtp_accept_invalid_certs`, `smtp_accept_invalid_hostnames` | `false` | |
| `smtp_debug` | `None` | `None` is the role's undefined variable: no `SMTP_DEBUG` line, and config.json's `smtp_debug` is left alone |
| `experimental_client_feature_flags`, `sends_allowed`, `emergency_access_allowed`, `icon_service`, `log_level` | role defaults | |
| `traefik_enabled`, `traefik_entrypoint`, `traefik_certresolver` | `true`, `websecure`, `""` | an empty resolver renders `tls: {}` |
| `traefik_ip_allowlist` | `()` | source networks (each `address/prefix`) that may reach Vaultwarden; non-empty puts a `vaultwarden-ipallowlist` `ipAllowList` on the router, so every other client gets `403` (web vault, API, live sync and `/admin` alike); empty serves everyone; the role's `vaultwarden_traefik_ip_allowlist` (default `[]`) |
| `healthcheck_enabled`, `healthcheck_timeout` | `true`, `30` | `GET /alive`, `timeout / 5` tries 5 s apart |

`service_name`, `user` and `site_path` are fixed by the packages
(`vaultwarden`, `/var/lib/vaultwarden`). `.env` values must be single lines.

Not ported, as the former playbook used none of them: package version pins
(`vaultwarden_package_version`, `vaultwarden_web_vault_package_version`) and
the apt hold (`vaultwarden_packages_hold`): the deploy installs whatever the
repository offers when a package is missing, never upgrades, and never
touches an existing hold. `vaultwarden_debian_codename` is always the host's
release, `vaultwarden_service_enabled`/`_state` are always enabled/started,
and the Molecule helpers (`vaultwarden_skip_*`) do not exist.

## What the deploy does

1. Checks the secrets and renders `/etc/vaultwarden.env`; reads the host's
   release (`/etc/os-release`): `bullseye`, `bookworm`, `trixie`, `jammy` or
   `noble`, the Ubuntu ones using the `bookworm` suite (the role's
   validation). Anything else fails before any operation.
2. Port preflight (read-only, the playbook's `bind: loopback`): a TCP
   listener on the Rocket port at a loopback or wildcard address, or at the
   configured `rocket_address` (any address when that is `0.0.0.0`), fails
   the deploy unless every process behind it runs in `vaultwarden.service`.
   With the admin panel off this check also runs before the planning
   probe, including during dry runs.
3. `apt-transport-https`, `ca-certificates`, `curl` and `gnupg` (cache
   refreshed when older than an hour); `/etc/apt/keyrings` `0755`; the
   signing key `vaultwarden-deb-repo-keyring.gpg` downloaded once (an
   existing key is kept, its mode set to `0644`, as `get_url` without
   `force`); `/etc/apt/sources.list.d/vaultwarden.list` with the line
   `apt_repository` writes (`root:root 0644`); `apt-get update` only when the
   key or the list changed.
4. `vaultwarden` and `vaultwarden-web-vault` installed when missing; a
   read-only step then requires an installed version for each and prints
   them (the role's "Report installed package versions").
5. `/var/lib/vaultwarden/data` and `/var/log/vaultwarden`,
   `vaultwarden:vaultwarden 0750`.
6. `/etc/vaultwarden.env`, `root:vaultwarden 0640`, through `secret_file`.
7. With `smtp_host` set and `data/config.json` present (the admin panel saved
   settings, which then override the environment): the role's SMTP settings
   (`smtp_host`, `smtp_port` as a number, `smtp_security`, `smtp_from`,
   `smtp_from_name`, the two `accept_invalid` flags as booleans, and
   `smtp_debug` when set) merged into it **on the host** by
   `files/smtp_config_sync.py` (stdin request, `python3 -I`). A read-only
   check while planning compares every setting by value and JSON type and
   the file's `vaultwarden:vaultwarden 0600`; only a difference runs the
   merge. If the package user or group is missing, a readable restored
   file is marked pending. The merge checks ownership after package
   installation and fails if the account is still missing.
   Unmanaged keys are kept. A rewrite writes the merged object as
   Ansible's `to_nice_json` does (sorted keys, indent 4, ASCII escapes, no
   final newline) to a temporary file renamed over `config.json`; an owner
   or mode difference alone is fixed in place. The file (which holds the
   admin token once the panel saved it) never leaves the host and is never
   printed. A symlink, another file type (a FIFO is opened without waiting
   for a writer), invalid JSON or a JSON value that is not an object fail
   the deploy.
   With `admin_enabled: false`, the same step removes both `admin_token`
   and `disable_admin_token` even without SMTP. Either saved override can
   keep the panel open after removing `ADMIN_TOKEN` from the environment.
   Re-enabling the panel requires a token in the secrets file.
   During planning the deploy checks for these keys and probes `/admin`
   if neither key is present. This catches an interrupted run that removed
   the keys but never restarted the process.
8. `/etc/systemd/system/vaultwarden.service.d/override.conf` (`0644`) with
   the role's hardening.
9. The Traefik route `/etc/traefik/dynamic/vaultwarden.yml` (`0644`), when
   `traefik_enabled`. With `traefik_ip_allowlist` the router carries the
   `vaultwarden-ipallowlist` middleware; the HTTP router only redirects to
   it. Requests with a token in the query leave no line in Traefik's access
   log ([below](#requests-kept-out-of-the-access-log)). The maintenance freeze
   (`vaultwarden_maintenance`) writes its own file with a priority-100000 router and is not affected. A client that reaches
   the host over a public address (a LAN client using the public IPv6 address,
   or hairpin NAT through the WAN address) is outside a LAN/tailnet list.
10. `service_rollout` of `vaultwarden.service`: systemd reloaded when the
    drop-in changed; enabled and started; restarted when a package was
    installed or the env file, config.json or drop-in changed (not right
    after this run started it). When disabling the panel, saved overrides
    or a missing disabled response also force a restart, even if the
    service has just started.
11. The host checks `/alive` when health checks are enabled. With
    `admin_enabled: false` it also checks `/admin` even if health checks
    are off. Both requests go directly to the configured Rocket listener
    without a proxy, curl configuration or redirects. They share the path
    parsed from the saved `domain` URL, excluding query, fragment and
    trailing slashes. If the file or domain is absent, the deploy uses
    the configured `domain`. An unreadable file or invalid URL aborts the
    check. The saved URL and response bodies stay on the host.

    `/alive` must return HTTP 200. For `/admin` the complete body
    must match [Vaultwarden's disabled response](https://github.com/dani-garcia/vaultwarden/blob/1.38.0/src/api/admin.rs#L100-L103)
    within 24 attempts, five seconds apart. Its status is 404 since 1.38.0
    and 200 before that. Both count, any other answer does not. Check that
    response when upgrading Vaultwarden. The deploy fails if either saved admin key
    remains or reappears, or the effective path changes during verification.

## Requests kept out of the access log

Clients send some tokens in the query. The router `vaultwarden-unlogged` takes
these requests. It is a copy of the main router (same allowlist, headers,
service and TLS) with `observability.accessLogs: false` (Traefik 3.3+):

| Path below | Query | Used for |
|---|---|---|
| `/notifications/` | `access_token`, `token` | live sync, login with a device |
| `/attachments/` | `token` | attachment downloads |
| `/api/sends/` | `t` | file downloads of a Send |

The paths are below the path of `domain`. The rule needs one of these paths and
one of these query parameters with a value, so a login or `/admin` with a made-up `?t=x` is still logged. A failed
request of this kind is also missing in Traefik's log (and in Logyard, which
ships it). Vaultwarden's own log has it, with the token of the live sync
shortened, unless Traefik answered itself (allowlist, Vaultwarden down). A
live-sync connection that was open when the router was added is still logged
once, when it closes.

Not covered: requests over plain HTTP, which Traefik only redirects (clients
use the `https` URL), and routers with a higher priority from other files.

## Rendered files and the role

The deploy ships the role's templates (ops-library `540ede2b`, 2.56.0; the
route's `traefik_ip_allowlist` blocks from da310974).
`tests/test_vaultwarden_golden.py` compares `/etc/vaultwarden.env`, the
drop-in and the route for three cases with `tests/golden/vaultwarden`,
recorded when they were byte-identical with the role's renders; since then only
the route changed. A converged host gets no change.
`tests/test_vaultwarden_smtp_sync.py` runs the config.json script as the
deploy does.

Differences:

- The route has one more router, [without an access log](#requests-kept-out-of-the-access-log).
- Traefik is never restarted (the former role's handler restarted it after a route
  change; its file provider watches the directory). systemd is reloaded only
  for a changed drop-in, and Vaultwarden is restarted after the files are
  written, before the health check (the former role's handlers ran after it).
- config.json is compared by meaning: a file whose settings already match
  but whose layout is not `to_nice_json`'s (the admin panel writes its own)
  is left alone, where the former role rewrote it and restarted Vaultwarden.
- The apt cache is refreshed when older than an hour, not on every run.
- `vaultwarden.list` is kept `root:root 0644`; `apt_repository` sets the mode
  only when it creates the file.
- No pins and no hold (above). A missing `python3` on the host fails the
  config.json step.

## Backup and restore

`ops_deploy.services.vaultwarden` also ports `vaultwarden_backup` and
`vaultwarden_restore` (with `vaultwarden_shared`'s paths). Pyinfra can restore archives written by the former backup role.

| Function | Config | Role |
|---|---|---|
| `deploy_vaultwarden_backup` | `VaultwardenBackupConfig(...)` | `vaultwarden_backup` |
| `deploy_vaultwarden_restore` | `VaultwardenRestoreConfig(legacy_restore_confirmed=True, ...)` | `vaultwarden_restore` |

The fields are the roles' variables without the `vaultwarden_`,
`vaultwarden_backup_` or `vaultwarden_restore_` prefix (the backup's
`group_owner` is `vaultwarden_backup_group`). `retain` defaults to the
playbook's 7; `encrypt` with `age_recipient` (an `age1...` public key, the
playbook's `backup_age_recipient` secret) encrypts the archive.

**Backup.** Installs `sqlite3` and `rsync` (and `age` to encrypt), reads
`vaultwarden --version`, then one host script: create the backup root and
directory (`root:root 0700`), restrict older archives to `0600`, require the
data directory and the config file, stop Vaultwarden, copy the database with
`sqlite3 .backup`, `attachments/` and `sends/` (`rsync -a`), the RSA keys,
the settings saved in the admin panel (`data/config.json`, if there are any), the config, the systemd override and the Traefik route, start Vaultwarden
again only if this run stopped it (whatever the copy did), write
`manifest.yml`, pack `<root>/<prefix>-<timestamp>.tar.gz` (`0600`), remove the
directory, optionally encrypt to `.tar.gz.age` and remove the plain archive,
and keep the newest `retain` archives of the prefix (plain and encrypted, by
mtime). The final archive is fetched into `~/backups/vaultwarden` (`0700`,
the copy `0600`).

**Restore** (the legacy path; Echoport is the documented restore runner). It
refuses before anything else unless `legacy_restore_confirmed`. On the
controller it picks `latest` (the newest `*.tar.gz`/`*.tar.gz.age` in
`local_dir`, default `~/backups/vaultwarden`) or a name there, and decrypts an
`.age` archive with `age_identity` (default `~/.config/sops/age/keys.txt`)
into memory; no plaintext file is written on the controller. The archive goes
to the host on the restore script's stdin. The script:

1. resets the staging directory, unpacks the archive there, requires
   `data/` and `data/db.sqlite3`, and requires the staged database's
   `PRAGMA integrity_check` to print `ok`;
2. ensures the data, attachments, sends and log directories and the override
   and Traefik directories, refuses symlinked `attachments`, `sends`,
   `db.sqlite3`, RSA keys or `config.json`, and refuses while a Traefik transaction holds its
   lock when the archived route differs from the live one;
3. stops Vaultwarden (if its unit is installed) and requires `systemctl
   is-active` to report `inactive` or `failed`, then takes the safety copy
   `<safety_root>/<UTC timestamp>` (data directory, config, override, route);
   a failure here aborts with the live data untouched;
4. removes the database's `-wal`/`-shm`/`-journal`, puts back the database
   (`0640`), attachments and sends (`rsync -a --checksum`), keys and saved settings (`0600`), config
   (`root:vaultwarden 0640`), override and route (`0644`), reloads systemd,
   gives the data directory to `vaultwarden`, enables and restarts
   Vaultwarden. Any failure here stops Vaultwarden, puts the safety copy back
   once the unit is confirmed down, and leaves it stopped.

Vaultwarden prefers `data/config.json` to the environment file. The live file
is therefore replaced by the archive's or, when the archive has none (the case
for all archives from before 2026-12-29), removed. The safety copy keeps it.
After the restore the script's output is logged: the safety copy, a removed
`config.json` and the reminder to check that the admin panel and registration
are closed.

The staging directory always goes (created fresh, never reused); the safety
copy stays for the operator. `dry_run` selects the archive (no decryption, no
upload), checks the mount, resets the empty staging directory and runs the
symlink check; it changes no live file. `archive` is never an absolute path.
`required_mount` guards the backup root and the staging directory. The role's
staging default is `/tmp/vaultwarden-restore` (an existing parent such as
`/tmp` keeps its mode); ops-control's pyinfra restore binding is meant to pass
`/opt/backups/vaultwarden/.restore-work` on the external disk instead. The
rollback puts the old Traefik route back without the transaction check, as
the role does.
Other differences: the backup prunes before the controller fetches,
`age_recipient` must be an X25519 `age1...` key, and a unit that is not
installed must not be running either.

Tests: `tests/test_vaultwarden_backup_restore.py` (fixture vault and a
throwaway age key; both scripts end to end with stubbed `systemctl`).


## Removal

`remove_vaultwarden(VaultwardenRemoveConfig(confirm=True))` ports the
`vaultwarden_remove` role (ops-library `44a532b`) as called by the former
`playbooks/remove-vaultwarden.yml` (removed 2026-11-16).
Without `confirm` it fails before any host probe. In the role's order: stop
and disable `vaultwarden` (failures ignored) when one of its unit files
exists; purge both packages (any dpkg state but not-installed;
`remove_config=False` removes installed ones without purging); remove
`/etc/systemd/system/vaultwarden.service.d` and reload systemd; remove the
Traefik route (behind the transaction guard); remove every enabled copy of
the vendor repository line from `/etc/apt/sources.list` and every
`sources.list.d/*.list` (suite `bookworm` on Ubuntu, the release codename
elsewhere; commented-out copies stay, as with the module; a file left empty
is deleted, other lines stay as they are, a symlinked `.list` file becomes a
regular file) and refresh the apt cache once when one was there (unlike the
module, which retries and puts the line back when the refresh fails, a
failed refresh fails the removal with the line gone; a rerun goes on); remove the signing key
and `/etc/vaultwarden.env`.

The data (`/var/lib/vaultwarden`) and `/var/log/vaultwarden` always stay:
the former playbook removed them only with `-e remove_data=true` (or
`-e vaultwarden_remove_data=true`), which the removal recipe never passes; that path and its archive under `/root` are not ported.
Unlike the role, Traefik is not restarted after the route went.
