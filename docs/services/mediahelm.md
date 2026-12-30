# mediahelm

The intake of Mediahelm: websites send images and videos, [workers](mediahelm_worker.md) fetch them, convert them and bring the
results back. The intake computes nothing and calls nobody. Its own documentation is in the repository of Mediahelm
(`docs/operations.md`, `docs/api.md`, `docs/workers.md`).

```python
from ops_deploy.services.mediahelm import MediahelmConfig, deploy_mediahelm

cfg = MediahelmConfig(
    source_path=tree.path,  # a fetched commit of Mediahelm, see "Git source"
    source_commit=tree.commit,
    python_version="3.14.11",
    secrets=SecretRef("secrets/prod/mediahelm.yml"),
    sites=("blog", "blog_staging"),
    workers=("studio",),
    listen_host="100.64.0.7",
    traefik_host="mediahelm.example.com",
    allowed_networks=("100.64.0.0/10",),
)
deploy_mediahelm(cfg, store.load(cfg.secrets))
```

## Who reaches what

| From | `/v1/` (websites) | `/worker/` (workers) |
|---|---|---|
| through Traefik, from `allowed_networks` | yes, with the key of a site | no router, so Traefik's own 404 |
| through Traefik, from anywhere else | 403 | no router, so Traefik's own 404 |
| directly on `listen_host:port`, from `worker_networks` | yes, with the key of a site | yes, with the key of a worker |
| directly, from anywhere else | dropped by systemd (`IPAddressDeny=any`) | dropped |

Workers use the port directly, so no time limit of a proxy applies to their results. The connection is plain HTTP: `listen_host` has
to be an address in a VPN that encrypts by itself. Until the VPN is up after a boot, the start fails and systemd tries it again.

Every deploy checks the route on the host: `/v1/health` answers, `/worker/v1/claim` gets Traefik's own 404 (Mediahelm would answer with
JSON), and with `refused_address` a request to that address of the host, which then also is its source, gets 403.

## Secrets

`site_key_<name>` for every name in `sites` and `worker_key_<name>` for every name in `workers`, each made with
`mediahelm new-key` and each different. **Only their SHA-256 hashes reach the host.** A client without a key in the configuration is out
with the next deploy. To replace a key, change the secret, deploy the intake and then the client; jobs wait in between.

### Groups of sites

Sites that are set up all the time do not each need an entry and a deploy. They form a group in `site_groups` with one secret,
`site_secret_<group>`, also made with `mediahelm new-key`. The key of a site follows from it and from the site's id, a UUID. The intake
calculates it again, so **this secret itself reaches the host**, in `mediahelm.env`, which only the service and root can read. The tool that
sets up the sites calculates the same and gives each site nothing but its own key. The format is in Mediahelm's `docs/operations.md`,
"Many sites".

- **Shut out a site** that is known by `<group>.<id>` or by its name in `sites`: add it to `blocked_sites` and deploy.
- **Replace the secret:** change it, deploy the intake, then give all sites their new keys. Their jobs wait in between.
- Whoever has the secret can make the key of every site in the group. Tests and production should be two groups.

## Configuration (`MediahelmConfig`)

| Field | Default | Notes |
|---|---|---|
| `source_path`, `source_commit` | required, `None` | a checkout of Mediahelm and its commit |
| `python_version` | required | a release (`3.14.11`) or a series |
| `sites`, `workers` | required | names, also for the log of Mediahelm; lower case, digits, `_` |
| `site_groups` | `()` | [groups of sites](#groups-of-sites) with one secret each; up to 20 characters, lower case, digits, `_` |
| `blocked_sites` | `()` | these get in no more: `<group>.<id>`, or a name in `sites` |
| `listen_host`, `port` | required, `10077` | an IPv4 address of the host inside `worker_networks` |
| `worker_networks` | `100.64.0.0/10`, `fd7a:115c:a1e0::/48` | who may connect to the port at all |
| `traefik_host`, `allowed_networks` | required | name and allowlist for the websites. `listen_host` has to be in the allowlist, because the deploy asks Traefik from the host itself |
| `traefik_entrypoint` | `web-secure` | |
| `refused_address` | `None` | see above; outside of `allowed_networks` |
| `site_max_bytes` | 20 GiB | for each site; at least 9 GiB, because a video may have 8 |
| `group_max_bytes` | 20 GiB | for all sites of a group together; at least 9 GiB as well. `site_max_bytes` holds for each of them, too |
| `min_free_bytes` | 5 GiB | new jobs are refused if less would stay free on the disk |
| `service_name`, `user`, `site_path` | `mediahelm`, `/home/mediahelm/site` | |

**Room for the files:** at most about `site_max_bytes` times the number of `sites`, plus `group_max_bytes` for each group, and never more
than the free space above `min_free_bytes`. The health report then says `storage_full`; websites wait and try again.

**No backup, on purpose.** The files in `data/files/` are private pictures that Mediahelm deletes after a day at the latest. A backup would
keep them. The database only knows the jobs of the moment, and websites send lost jobs again. After the loss of the host a deploy is
enough.

## On the host

`/home/mediahelm` (0700): `site/` (source), `venv/`, `data/` (database and files), `mediahelm.env` (0600). The unit
`mediahelm.service` may write to `data/` only and has 512 MB of memory.

Queue and workers, on the host:

```sh
sudo systemd-run --quiet --pipe --uid=mediahelm -p EnvironmentFile=/home/mediahelm/mediahelm.env \
  /home/mediahelm/venv/bin/mediahelm status
```

To take it out of service: remove `CAST_MEDIAHELM_API_BASE` from the websites first, then
`systemctl disable --now mediahelm.service`, and delete the route file, the unit and the user with its home.
