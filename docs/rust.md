# Rust binaries

`rust/` is the Cargo workspace of the four Rust ports that replace Python
programs ops-deploy installs: `echoport-command-guard`, `metrics-httpd`,
`software-live` and its APT helper `software-live-apt`. It moved here from the
former ops-library repository on 2026-11-18, with its history and its eight
releases. Ops-library was archived that day
([`rust/HISTORY.md`](https://github.com/ephes/ops-deploy/blob/main/rust/HISTORY.md)).
The workspace's own documentation is
[`rust/README.md`](https://github.com/ephes/ops-deploy/blob/main/rust/README.md);
this page is the short version for ops-deploy work.

## What it means for the rest of the repository

- The package never contains `rust/`: the wheel and the sdist hold only
  `src/ops_deploy` (`tests/test_rust_workspace.py` builds both and checks).
- `just check` needs no Rust toolchain. Ruff skips `rust/`.
- `tests/test_rust_workspace.py` keeps the frozen Python guard under
  `rust/oracle/` byte-identical to
  `src/ops_deploy/base/files/echoport_remote_command_guard.py.txt`, the guard
  ops-deploy installs. A change to that file fails `just check` until the
  oracle, the Rust guard's fixtures and the port follow.
- A Rust-only commit changes nothing the hosts install: they get a binary
  only through a release pinned in ops-control (version and sha256), and
  ops-control's pin of ops-deploy needs no bump for it.

## Checks

| Recipe | What it runs |
|---|---|
| `just rust-check` | fmt, clippy, tests (the workspace, then metrics-httpd alone), cargo-deny, the lock and cargo-deny check of the guard's fuzz crate, the `rust-apt` isolation check, the `rust/scripts` tests, the fixture drift checks (the guard and software-live against their frozen oracles, metrics-httpd against the retired endpoint scripts, also frozen, and the static-site script ops-deploy installs) and the metrics-httpd parity harness |
| `just rust-check-apt [ubuntu24.04] [debian13] [ubuntu26.04]` | `software-live-apt` and the software-live parity harness in containers of these distributions (default: all; Docker) |

They need rustup's `cargo` first in `PATH` (the toolchain of
`rust/rust-toolchain.toml`), cargo-deny 0.20.2, uv with Pythons 3.12 to 3.14,
`htpasswd`, and Docker for `rust-check-apt`. A change under `rust/` runs them
before it is pushed; there is no CI job.

### serde_json features

`cargo test --workspace` unifies the features of shared dependencies:
software-live enables serde_json's `raw_value`, so the workspace run tests
metrics-httpd and the guard with it. The releases build each crate alone
(`-p <crate>`): metrics-httpd gets `arbitrary_precision` only, the guard
neither. `just rust-check` therefore runs `cargo test -p metrics-httpd` once
more on its own, with `METRICS_HTTPD_STANDALONE=1`; `pyjson::tests::raw_value_key_is_an_ordinary_key` checks
there that serde_json has no `raw_value` and that the key
`$serde_json::private::RawValue` stays an ordinary key, as in Python.

Reachability of serde_json 1.0.154's advisories (lock moved to 1.0.157 on
2026-12-10, together with the yanked serde 1.0.229 and pin-project-lite
0.2.17): RUSTSEC-2026-0649 (a `RawValue` deserialised from a `Map` skips
validation) and RUSTSEC-2026-0650 (a `Value` parsed from text bypasses the
depth limit through the `$serde_json::private::RawValue` key) both need
`raw_value`. Only software-live enables it, and software-live reads
`RawValue` from text only (`pyjson::loads`, with its own depth limit), never
from a `Map` and never `Value` from outside text. RUSTSEC-2026-0659
(non-UTF-8 error text for a `bool` map key) needs a typed map with `bool`
keys, which none of the crates deserialises. The released binaries keep
their versions; the next regular release of each crate takes the new lock.

## Releases

Releases are built locally in `linux/amd64` containers (on a Mac: colima
with Rosetta) and published as GitHub releases of ops-deploy, tag
`<crate>-v<version>`:

```bash
just rust-release software-live           # build, publishes nothing
just rust-release-publish software-live   # tag, GitHub release, verify the uploads
```

`build` refuses a dirty checkout, a commit that is not on `origin/main` and a
version that is already released; `publish` never moves a tag or replaces an
asset. The install helper `ops_deploy.helpers.rust_release` (and the
software-live switch for its variant archives) downloads
`https://github.com/ephes/ops-deploy/releases/download/<crate>-v<version>/…`
and checks the sha256 that ops-control pins. The eight releases built in
ops-library were published here again byte for byte on 2026-11-18, so the
same pins download the same bytes; an installed version is never downloaded
again.
