# ops-deploy

Typed [pyinfra](https://pyinfra.com) deploys for self-hosted services.

This is the public half of a pyinfra-based deployment setup: typed service
configuration and deploy functions. Inventory and SOPS-encrypted secrets live
in a separate private repository, which builds a config, decrypts its secrets
on the controller and calls a deploy function from here.

Deploys run through ops-control with pyinfra. In ops-control, run
`just pyinfra-check <service>` to review the dry run and diff before every
`just deploy-one <service>`. For services with lifecycle routes, use
`just backup <service>`, `just restore <service>` or `just remove-one <service>`.
References to Ansible roles and ops-library in these docs describe where the
ports came from. Both are retired from deployment.

It contains the configuration base class, secret references, the
`sync_tree` and `secret_file` operations, deploy helpers (users, systemd,
uv/Django, Traefik, health checks), an in-process test harness, host-level
base deploys (hostname, unit masks, headless mode, journald, authorized keys,
uv, Node.js, shell basics, SSH guard and more), the shared host services
PostgreSQL, Redis, Traefik, certbot DNS-01 certificates and authoritative
BIND, pre-deploy backup steps, and more than eighty service packages under
`src/ops_deploy/services/`, from Django sites, mail, Home Assistant,
Paperless and RustFS to the macOS native apps. Most of them are the deploys
ops-control runs with pyinfra; a few are test services (`toy`, `toyweb`) or
lifecycle steps of another service. The documentation has a page for each
(`tests/test_docs_coverage.py` checks that every service package is on a page
in the navigation). The Rust binaries that replace small Python daemons live
under `rust/` ([`rust/README.md`](rust/README.md)).

## Requirements

- Python 3.12+
- [uv](https://docs.astral.sh/uv/) and [just](https://just.systems)
- pyinfra is pinned to `3.10.*`

## Development

```bash
just sync        # create the locked environment
just test        # pytest (in-process, no network)
just typecheck   # mypy --strict
just lint        # ruff check + format check
just docs        # mkdocs build --strict
just check       # all of the above: the gate before a push
```

Documentation lives in `docs/` (`just docs-serve` to browse it). The GitHub
Actions workflows run only on manual dispatch, so `just check` runs locally
(docs/development.md).

## License

MIT
