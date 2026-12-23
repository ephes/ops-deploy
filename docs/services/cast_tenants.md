# cast_tenants

Podcast hosting: one [cast_hosting](https://github.com/ephes/cast_hosting) site
per customer on one host. All sites share one read-only release of the code;
each has its own Linux user, directory, database, systemd unit, route and
certificate. Sites are set up by *orders* that an agent on the host fetches
from the management site. The management site never gets access to the host.

```python
from ops_deploy.services.cast_tenants import CastTenantsConfig, SourceDir, deploy_cast_tenants

cfg = CastTenantsConfig(
    source=SourceDir(path=cast_hosting_checkout, commit="…"),  # full commit ids
    tool=SourceDir(path=ops_deploy_checkout, commit="…"),
    domain="podcasts.example.com",  # sites are <slug>.podcasts.example.com
    agent_url="https://manage.example.com",
    secrets=SecretRef("secrets/prod/podcasts.yml"),
)
deploy_cast_tenants(cfg, secrets)  # agent_token, login_public_key
```

## Two parts

- **`deploy_cast_tenants`** runs from the controller and prepares the host: the
  release, this package with pyinfra as the *tool*, the settings, the
  `cast-tenants` command and the agent `cast-tenants-agent.service`.
- **`cast-tenants`** runs on the host and is the only thing that touches a site.
  `cast-tenants run` takes one order as JSON on standard input and carries it out
  with pyinfra's local connector. The agent starts the same command for every
  order it fetches, so an order typed by hand and one from the browser do the same.

The agent works on two orders at a time (`--workers`), each in a process of its own.
The management site hands out only one import at a time, so a long import never holds
up a new site. (With a management site that hands out two, the second import waits on
the host and keeps its worker busy.) An import that went silent keeps its turn there
until its time of 15 minutes is over. Locks below `/run` keep them apart, also from an operator and a deploy:

- `cast-tenants-<slug>.lock` for a whole order: nothing else touches the site, not
  even an update, until its import is done.
- `cast-tenants.lock` while the host changes (users, ports, units, routes): sites are
  set up, updated and removed one after the other.
- `cast-tenants.import.lock` during an import: the disk gets one at a time, whoever
  ordered it.

A deploy that changes the tool, the settings or the token restarts the agent before it
updates the sites. That stops the running orders; the management site hands them out
again later.

| Command | Does |
|---|---|
| `cast-tenants run` | carries out one order from standard input |
| `cast-tenants stale` | lists finished sites that another release or other settings were applied to |
| `cast-tenants update` | brings those up to date; goes on after a failure and exits 1 |
| `cast-tenants agent` | fetches and carries out orders; `--once` (one after the other), `--url` and `--token-file` are for tests |

## Orders

```json
{"kind": "create", "slug": "my-podcast", "title": "My podcast", "language": "en",
 "theme": "bootstrap5", "email": "customer@example.com", "test": true}
```

The fields and the HTTP interface are those of the management site's agent API:
`GET /agent/jobs/next`, `POST /agent/jobs/<id>/steps`, `PUT /agent/jobs/<id>/finish`,
each with a bearer token. Everything in an order is checked again on the host.

- `create` sets the site up. The steps are `account`, `database`, `service` and
  `address`. The last one waits until the site answers over HTTPS with a valid
  certificate.
- `import` does the same and then runs `manage.py import_feed` (`feed_url`, `limit`)
  with the account, memory limit and sandbox of the site. Its progress lines become
  steps.
- `remove` deletes the unit, the route, the account and all files of a site
  (`address`, `service`, `data`). It works only for sites whose record on the host
  says `test`, whatever the order says, and only with the site's mail address.
  Everything else is refused.

Every order may run again. A site that exists keeps its title, theme, language,
port, key and `test` mark; an order with another mail address for the same slug is
refused. A removed site counts as removed when the order comes again.

The messages in steps and results are for customers and name no paths. Details are
in the journal of `cast-tenants-agent.service`.

## Files

| Path | Content |
|---|---|
| `/srv/cast-tenants/releases/<commit>` | code, virtual environment and static files, root's and never changed once complete |
| `/srv/cast-tenants/tools/<commit>` | this package with its locked dependencies |
| `/srv/cast-tenants/sites/<slug>` | home of the site, `0700`: database, media, cache |
| `/etc/cast-tenants/config.json` | `HostSettings`: domain, commits, limits |
| `/etc/cast-tenants/tenants/<slug>.json` | record of the site, written first and removed last |
| `/etc/cast-tenants/tenants/<slug>.env` | its environment, `0640`, readable by the site only |
| `/etc/cast-tenants/names.json` | names with their first certificate order |

Old releases and tools stay in place; delete them by hand when no unit names them.

The Django secret key of a site is made on the host and never leaves it. The agent's
token is root's. The private half of the login key is not on this host's side at all:
sites only know the public one.

## Decisions

- **SQLite** instead of PostgreSQL: a site's data is one directory, so there is no
  shared server to protect, no password to hand out, and a removal is complete.
  cast_hosting sets WAL and `BEGIN IMMEDIATE` itself. With one process per site
  there is one writer anyway.
- **Media in the site's directory**: a shared bucket would give every site a key that
  opens the files of all others.
- **One certificate per name** over the resolver of the host's Traefik. Traefik keeps
  the certificate of a removed site, so the same test name costs nothing the next
  time. New names are counted: more than `new_names_per_week` (40) in seven days are
  refused, because Let's Encrypt stops at 50 per registered domain, other names of
  the domain included. A wildcard needs a DNS challenge in Traefik's static
  configuration.
- **One process with four threads and 768 MB** per site. The site serves its audio
  itself, so four slow downloads at once keep others waiting; raise `threads` before
  a site gets many listeners.
- **The unit names the release** by its commit. An update therefore moves site by
  site, and a failed one does not affect the others. The failed one may already have the
  new unit or a migrated database; it stays listed as stale until an update of it
  succeeds, also when the deploy goes back to the release before.

## Configuration (`CastTenantsConfig`)

| Field | Default | Notes |
|---|---|---|
| `source`, `tool` | required | checkouts of cast_hosting and of ops-deploy with their commits; use `core.git_source.fetch_source`, because everything in the directory is published to the host under that commit |
| `domain` | required | parent of all sites; a wildcard record has to point to the host |
| `agent_url` | required | origin of the management site, `https` (or `http` on the host itself) |
| `cert_resolver` | `letsencrypt` | name in Traefik's static configuration |
| `port_base`, `max_tenants` | `20000`, `200` | loopback ports of the sites |
| `threads`, `memory_max` | `4`, `768M` | per site |

Secrets: `agent_token` and `login_public_key` (32 raw bytes in base64).

The host needs `uv` in `/usr/local/bin`, Traefik with a file provider on
`/etc/traefik/dynamic`, and Python 3 for pyinfra. ffmpeg is installed.

## Going back

Deploy with the previous commits. The deploy finds their directories complete and
updates the sites to them. Migrations are not undone. A tool from before the agent had
two workers does not know the locks of a site and of the imports: before going back to
one, let an import that was started by hand come to its end.
