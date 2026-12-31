# zulip

[Zulip](https://zulip.com), a team chat with topics, natively under a user of its own: no Docker, no Puppet, no supervisor. It uses the
PostgreSQL of the host and leaves the host's Redis, nginx and other services alone.

```python
from ops_deploy.services.zulip import ZulipConfig, deploy_zulip

cfg = ZulipConfig(
    release_version="13.5",
    release_sha256="283df94f...",  # https://download.zulip.com/server/SHA256SUMS.txt
    secrets=SecretRef("secrets/prod/zulip.yml"),
    host="chat.home.example.com",
    organisation="Chat",
    language="de",
    admin_name="Kim",
    admin_email="kim@example.com",
    port=10078,
    postgres_version=19,
    s3_endpoint="https://s3.example.com",
    uploads_bucket="zulip-uploads",
    avatars_bucket="zulip-avatars",
    allowed_networks=("192.168.1.0/24", "100.64.0.0/10"),
    check_address="192.168.1.10",
)
deploy_zulip(cfg, store.load(cfg.secrets))
```

!!! warning "Never run Zulip's own installer on such a host"
    It wants a machine for itself. It replaces the configuration of nginx, gives the shared Redis another password, and its sources for apt
    can block every later installation. Zulip supports neither this setup nor PostgreSQL 19; look at the notes of a release before a large step.

## What runs

Everything belongs to the user `zulip`, listens on loopback and is in `zulip.slice` with `memory_max` (6 GiB) for all of it together. Each unit
has a limit of its own, too. At rest it needs about 1.5 GB.

| Units | What for |
|---|---|
| `zulip-web.socket`, `zulip-web` | Django behind Gunicorn. The socket belongs to systemd, so requests wait during a restart instead of failing |
| `zulip-tornado` | brings messages to the clients the moment they are sent |
| `zulip-workers`, `zulip-scheduled-messages`, `zulip-scheduled-emails`, `zulip-fts` | work in the background, search index |
| `zulip-nginx` | an nginx of its own on `port`. It sees `/home/zulip/nginx` in place of `/etc/nginx`, so the routes of the release work unchanged |
| `zulip-redis`, `zulip-memcached`, `zulip-rabbitmq` | instances of its own; those of Debian's packages are masked, unless the host had the package before |
| `zulip-tusd`, `zulip-avatars` | uploads; avatars from the private bucket |
| `zulip-camo`, `zulip-smokescreen` | fetch pictures from other servers; Smokescreen refuses addresses of the home network |
| `zulip-katex` | formulas |
| `zulip-firewall` | keeps the other users of the host away from Zulip's ports |
| `zulip-*.timer` | the jobs that Zulip's own installation gives to cron |

`systemctl restart zulip.target` restarts all of it. Logs are in the journal of the units, in `/var/log/zulip`, where the access log of nginx leaves out the query of a request (its error log does not).

**Why Gunicorn and not uWSGI or Granian.** The release starts Django with uWSGI. Gunicorn needs one nginx file of ours and no change in Zulip's code. Granian
2.8 has no time limit for a request: two that hang take Zulip down. Gunicorn ends them after 55 seconds, like uWSGI.

**Other services on the host stay out.** Zulip expects a machine of its own and trusts requests from 127.0.0.1. So `zulip-firewall.service` lets only `root` (Traefik) and `zulip` get to its ports, plus
`health_users` to the one of nginx. It is an nftables table of its own, `inet zulip`, and touches no other rule. No unit of Zulip starts without it, and every deploy tries all ports as `nobody`.
Memcached and Django only have a socket for `zulip`. This does not hold back processes that run as root, for example in a container with the network of the host.

## PostgreSQL

The database `zulip` belongs to the role `zulip`, which connects over the socket without a password. The tables are in the schema `zulip`. The deploy creates what is missing,
installs no other version and never restarts PostgreSQL. It adds two things to the host's installation: Zulip's list of stop words, and **PGroonga** from the apt
sources of Groonga, for the search. All other packages of that source are blocked.

With PGroonga the search finds words in every language and also their beginnings: `Rechnung` finds `Rechnungen`. It does not find the middle of a word, nor `Haeuser` for `Häuser`.

`postgresql-<version>-pgdg-pgroonga` and `libgroonga0` are **on hold**, because a new library with the old extension in the database can crash PostgreSQL. To update them, in a quiet moment:

```sh
apt-mark unhold postgresql-19-pgdg-pgroonga libgroonga0
NEEDRESTART_SUSPEND=1 apt-get install --only-upgrade postgresql-19-pgdg-pgroonga libgroonga0
runuser -u postgres -- psql -d zulip -c 'alter extension pgroonga update'
systemctl restart zulip.target
apt-mark hold postgresql-19-pgdg-pgroonga libgroonga0
```

Before a new major version of PostgreSQL, PGroonga has to exist for it.

## Secrets

| Key | What |
|---|---|
| `bootstrap_admin_password` | the first password of the owner; only used when there is no account yet |
| `s3_access_key`, `s3_secret_key` | an S3 identity that may list, read, write and delete in both buckets |
| `secret_key`, `avatar_salt`, `shared_secret`, `camo_key`, `redis_password`, `rabbitmq_password` | internal ones, each `openssl rand -hex 32` |
| `zulip_org_id`, `zulip_org_key` | a UUID and 64 random letters and digits: the identity towards Zulip's push service, unused until somebody registers |

They have to be at least 16 letters, digits, `_` or `-`; the access key may be shorter. A new `secret_key` signs everybody out.

## Configuration (`ZulipConfig`)

| Field | Default | Notes |
|---|---|---|
| `release_version`, `release_sha256` | required | see [Updates](#updates) |
| `host` | required | the only address. Changing it later breaks links to messages and attachments |
| `organisation` | required | its name; a later change is taken over |
| `language`, `admin_name`, `admin_email` | `en`, required | only used when the organisation is created. The address is also named on Zulip's error pages |
| `port` | required | of Zulip's nginx on loopback. `units.INTERNAL_PORTS` has the ports behind it; the deploy stops first if another service uses one |
| `postgres_version` | required | the one that runs on the host |
| `s3_endpoint`, `s3_region`, `uploads_bucket`, `avatars_bucket` | required, `us-east-1` | two private buckets that exist already. The endpoint must not lead through a proxy that drops headers with an underscore, like Traefik with `aliasHeadersStrategy: delete`: Zulip's metadata are called `x-amz-meta-user_profile_id`, and S3 then refuses the signature. `http://` and a port are fine inside a VPN |
| `resolver` | `127.0.0.1` | a DNS server for nginx, which asks for `s3_endpoint` itself |
| `max_upload_mib` | 100 | for one file |
| `push_notifications` | `False` | see [below](#push-notifications) |
| `allowed_networks`, `check_address` | required | who gets to Zulip, and an address of the host in one of them |
| `health_users` | `()` | users of the host who may ask nginx on `port`: the one of the monitoring, for `/health`. They have to exist before the deploy |
| `memory_max` | `6G` | for all units together |

The organisation can only be joined by invitation, and nobody can read without an account. Gravatar, video calls, previews of links, the introduction film and statistics for Zulip are off, so clients and
server do not ask other servers for them.

**Who gets in:** Traefik has no route for other addresses than `allowed_networks` and answers them with its own 404. Every deploy asks for both on the host.

## Accounts without mail

There is no way for mail, so nobody gets one: no invitations, no confirmation and no "forgot password". Instead, on the host:

```sh
zulip-release invite kim@example.com               # prints a link for one account, valid for ten days
zulip-release manage change_password kim@example.com   # asks for a new password
```

In the settings of the organisation the owner makes accounts inactive and gives roles.

## Updates

Set `release_version` and `release_sha256` and deploy. The host then

1. builds the release beside the running one (`zulip-release prepare`): it checks the checksum, takes Node, uv, tusd, go-camo and Smokescreen in the versions and with the
   checksums that the release names itself, and builds the virtualenv from its lock file;
2. stops Zulip, dumps the database to `/var/lib/zulip-release/before-<version>.dump`, migrates and starts the new release (`zulip-release switch`). Without a large migration this takes about fifteen seconds.

The release from before and its dump stay until the next update.

Three lines of the release are changed: `zerver/views/upload.py` and the nginx file for attachments insist on `https://` and the default port for S3 and now take what `s3_endpoint` says. If a release has other lines there, the build stops with a message while the old release still runs (`allow_s3_endpoint` in `zulip-release.sh`).

Between two small versions the files that this module replaces hardly ever change. Before a new **major** version compare, between the tags in Zulip's repository, `puppet/zulip/manifests/app_frontend_base.pp`,
`app_frontend_once.pp`, `puppet/zulip/templates/supervisor`, `uwsgi.ini.template.erb`, `nginx.conf.template.erb`, `templates/nginx`, `puppet/zulip/files/nginx`, `puppet/zulip/files/rabbitmq` and `scripts/lib/setup_venv.py` with `units.py`, `templates/` and `files/` here.

## The way back

```sh
zulip-release status        # which versions are there
zulip-release back 13.4
```

`back` puts back the release **and the database** from before the last switch, because Zulip's migrations only run forwards. **Messages since the update are missing then.** The replaced database stays as `zulip_until_<time>`;
the command to delete it is in the output. Then set the old version in the configuration, or the next deploy updates again.

**If a switch breaks off:**

- before the migration, the old release starts again by itself and nothing has changed;
- during it, Zulip stays stopped, also after a reboot;
- if the new release starts but does not get healthy within three minutes, it keeps running. What people write then is missing after `back`.

In the last two cases deploy the same version again to finish it, or go `back`; until then the host refuses another version. `status` says which case it is, and `back` with the version that runs already changes nothing. If `back` or a `restore` breaks off, run it again, `restore` with a dump that fits; nothing else starts Zulip until then.
`runuser -u postgres -- pg_dump -Fc zulip_until_<time>` makes a dump of the database from before.

## Backup and restore

`services/_echoport_runner/templates/zulip_backup.py.j2` puts one archive together: the dump of the database, the objects of both buckets, and `zulip.conf`, `settings.py` and `zulip-secrets.conf`. **The archive has the secrets in clear.**
More attachments than `zulip_echoport_backup_max_files_gib` fail the backup; think about a copy of the buckets then.

A restore through Echoport goes into a new database `<prefix>_<restore id>`. It compares the numbers of rows and looks for the file of every attachment; the running Zulip is not touched. To really put a backup back:

1. Unpack the archive on the host and copy `files/uploads` and `files/avatars` back into the buckets, if objects are missing.
2. On a new host, take the secrets from `config/zulip-secrets.conf` and deploy.
3. `zulip-release restore /path/zulip.dump`. A dump of an older release is migrated. The replaced database stays, as with `back`.

## Push notifications

Notifications on phones go through Zulip's servers, as only the makers of the app can send them. Registering means that somebody accepts Zulip's terms, and Zulip then gets the address of the
server, the contact address and basic facts about the organisation; for every notification it gets who is to be woken and when. The deploy allows only
encrypted notifications, so Zulip cannot read them, and apps too old for that get none. To register: set `push_notifications=True`, deploy, then `zulip-release manage register_server` on the host, which shows the terms.

## Removing it

There is no recipe. By hand and in this order: remove the route file, `systemctl disable --now zulip.target` and stop `zulip-*`, delete the units with `zulip.slice`, `/etc/zulip`, `/usr/local/lib/zulip-release`, `/usr/local/sbin/zulip-release`, `/etc/logrotate.d/zulip`,
`/etc/tmpfiles.d/zulip.conf`, then the database and role, the user with its home, `/var/lib/zulip`, `/var/log/zulip`, `/srv/zulip-locks`, `/var/lib/zulip-release` and the buckets. The masks of RabbitMQ, memcached and epmd and the
hold on PGroonga can stay as long as the packages do.
