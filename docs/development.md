# Development

The project uses [uv](https://docs.astral.sh/uv/) and [just](https://just.systems).

| Recipe | What it runs |
|---|---|
| `just sync` | `uv sync --locked` |
| `just test` | `pytest -n <half the CPUs, at most 4> --dist worksteal` with bytecode cached in `~/.cache/ops-deploy/pycache` (pass extra args: `just test -k toy`; `PYTEST_JOBS=auto just test` for one worker per CPU; serial, for example with `--pdb`: `just test -n 0`) |
| `just test-changed` | only the test files the working-tree change can affect (`scripts/affected_tests.py`, see below); an inner loop, not a gate |
| `just test-since <base-sha>` | run the affected tests since the slice base, including local changes |
| `just typecheck` | `mypy` in strict mode over `src/` and `tests/` |
| `just lint` | `ruff check` and `ruff format --check` |
| `just fmt` | apply ruff fixes and formatting |
| `just docs` | `mkdocs build --strict` |
| `just size-cap` | code-line count of helpers + ops + core against the cap (see below) |
| `just check` | lint, typecheck, test, size-cap and docs: the local gate before a push |
| `just smoke` | real deploys to the local lima VM ([smoke target](concepts/smoke.md)); `smoke-up`, `smoke-ssh`, `smoke-down` manage the VM |
| `just rust-check`, `just rust-check-apt` | the Rust workspace under `rust/` (not part of `just check`; see [Rust binaries](rust.md)) |
| `just rust-release <crate>`, `just rust-release-publish <crate>` | local release build of a Rust crate and its GitHub release ([Rust binaries](rust.md)) |

Run the Influx token, mail relay SASL and tree ownership helper tests locally with
`uv run pytest tests/test_influx_read_token.py tests/test_mail_relay_sasl.py tests/test_own_tree.py`.
They use temporary files, synthetic credentials and the current user's UID and GID.
The SASL tests stub the native password check and run stand-ins for the Cyrus commands.
These tests require neither root nor Docker.

The GitHub Actions workflows run only on manual dispatch (`workflow_dispatch`,
since 2026-11-15), never on a push or pull request. `.github/workflows/ci.yml`,
when started by hand, runs the steps of `just check` on Python 3.12 and 3.13;
the gate before a push is a local `just check`.

`just test` runs the suite with [pytest-xdist](https://pytest-xdist.readthedocs.io/).
By default it starts half as many workers as the machine has CPUs (rounded
down, at least one) and at most 4, so several agents or checkouts can run
suites on one machine at the same time (the shared machines allow at most 4
workers per suite); `PYTEST_JOBS` overrides the count (a number, or
`auto` for one per CPU). `--dist worksteal` hands out tests, not files, and
lets an idle worker take tests a busy one has not started yet, so no single
file bounds the wall time (as it would with `--dist loadfile`). Tests of one file may therefore run on several workers and
module-scoped fixtures once per worker. Most of the time goes into waiting
on subprocesses, so the speedup is large (on an 18-core M5 Max: about 12
minutes serial, about a minute and a half with 9 workers, `PYTEST_JOBS=9`).

More things keep the suite fast:

- **Bytecode.** The recipe unsets `PYTHONDONTWRITEBYTECODE` (agent sessions
  set it) and points `PYTHONPYCACHEPREFIX` at `~/.cache/ops-deploy/pycache`
  (or `$XDG_CACHE_HOME/ops-deploy/pycache`, or your own
  `PYTHONPYCACHEPREFIX`), so the tree stays free of `__pycache__` while
  collection and the Python children the tests start (pyinfra runs,
  Home Assistant pipelines) load cached bytecode instead of compiling the
  package each time. Children started with `-I` ignore the prefix and compile
  as before.
- **Throwaway PostgreSQL** (`tests/throwaway_postgres.py`). A fixture that
  starts its own cluster calls `remove_orphaned_segments()` before `initdb`
  and keeps `immediate_stop_on_signals(pg_ctl, data)` open while the cluster
  exists. The first removes only this user's 56-byte PostgreSQL shared
  memory headers with nothing attached and a dead creator (orphans of
  killed clusters, which once filled all 32 SysV slots on Studio), and logs
  when `ipcs` fails or prints an unrecognised table (Linux) instead of
  guessing. The second swaps the SIGTERM/SIGINT handlers for the fixture's
  lifetime (main thread only): it runs `pg_ctl stop -m immediate`, then
  re-delivers the signal to the previous handler, so pytest still stops as
  usual. Used by `test_postfixadmin_backup_restore.py`.
- **Stub executables** (`tests/stubs.py`). On macOS the first `exec` of a
  newly written file costs 0.2 to 0.6 s, under load more than a second; a
  second exec of the same inode, or of a hard link to it, a few ms. The cost
  is the same in a plain login shell; new files carry a
  `com.apple.provenance` attribute, and the system's policy check runs once
  per new executable. `stubs.install(path, content)` writes each distinct
  stub once per run into a cache under pytest's base temp directory and
  hard-links it to `path`, so a stub every test writes anew costs that once.
  The test sees a regular file with the same path, content and mode (only
  the link count and the modification time differ), so use it for stubs the
  code under test runs, not for files it inspects (several host scripts
  refuse files with other hard links). Do not write a stub in place
  afterwards, not even with the same content: other workers would see it
  empty for a moment. Install it again or unlink it first; the helper fails
  loudly, also in a serial run, once a cached copy was written to. Keep
  per-test paths out of a stub's text where that is equivalent (derive them
  from `$0` or `sys.argv[0]`): a stub with a test's path in it is new for
  every test. A short timeout around a fresh stub must not count that first
  start (see `tests/processes.py` below).
- **Fake tools of the fan controller** (`tests/drive_fan_control_fixtures.py`).
  One calibration runs up to 190 commands. The same fake script answers them
  inside the test process; one full calibration, the timeout test and a
  comparison of both ways still start real processes (`real_processes`).
- **HTTP servers in a thread** end within 10 ms of `shutdown()`:
  `tests/conftest.py` lowers the default poll interval of `serve_forever()`
  (0.5 s, which every such test waited in its teardown).

A test must not depend on how busy the machine is. On a loaded Mac a program
start takes many times as long, so "one second is plenty" is wrong now and
then. `tests/processes.py` has the tools for tests of timeouts and kills:

- `count_timeouts_from(monkeypatch, ready)` starts the clock of
  `subprocess` timeouts once the child is ready (its pid written, its trap
  set), for code that runs in the test process; the timeout itself can then be
  short;
- `limit_for(argv)` measures what a child needs right now, for a program that
  runs on its own and takes its limit as a setting;
- `wait_ended(pid)` sees that a process was killed. Do not sleep past the
  moment at which a survivor would have written a file: that takes seconds, and
  under load it passes without having shown anything;
- `wait_until(condition, what)` waits for a state instead of a fixed pause.

Prove "it gave up in time" by what did not happen (the stalled answer was still
outstanding), not by an upper bound on the wall clock; measure your own work
with `time.thread_time()`. A fake clock is better than either where the code
takes its time from a module it imports.

Waits that only stand in for a
production timeout are shortened in the test, not slept out: the
`ssh_guard_tx` revert test runs a copy of the program with `QUIESCE_WAIT`
rewritten to 1 s, and the Traefik proof tests patch `proof.POLL` (the API
poll interval, passed to the proof in its spec) along with `SETTLE` and
`PATIENCE`. Tests running in parallel must not share state:

- use `tmp_path` for files, never a fixed path below `/tmp` on the
  controller (a short `tempfile.mkdtemp(dir="/tmp")` is fine where a Unix
  socket path must stay short);
- bind servers to port `0` and read the port back;
- keep parametrize ids stable across processes (no `time.time()` or other
  run-dependent values in an id; pass `ids=`), or xdist refuses to run
  because the workers collected different tests;
- give a child whose environment you build from scratch a locale
  (`"LANG": "C"`): without one, Homebrew's bash on macOS may crash in a
  `$(LC_ALL=C ...)` subshell (status 139). `tests/conftest.py` sets
  `LANG=C` for the suite itself when neither `LC_ALL` nor `LANG` is set;
- do not rely on process state left behind by an earlier test, nor on the
  order of tests within a file (with `worksteal` another worker may run the
  next one).
  `tests/conftest.py` puts pyinfra's state, inventory, config and host
  context back after each test (`ContextManager.use()` does not restore it
  when the block raises), and the umask (host programs run in-process set
  `0o077`).

## Infra host-script tests

Run the four standalone reconciler tests together with:

```sh
uv run --locked pytest tests/test_tailscale_repo_key.py tests/test_tailscale_host.py \
  tests/test_sanoid_host.py tests/test_monitoring_infra_host.py
```

The tests call the scripts with their JSON stdin payloads. Temporary files
hold keys, policy and rollout state. Executable doubles stand in for GPG
and the Tailscale CLI, and in-process fakes supply HTTP, LocalAPI, systemd
and Postfix responses. A second check or apply verifies convergence; failed
rollouts exercise recovery from a pending restart.

## Only the affected tests: `just test-changed`

`just test-changed` runs the test files that `scripts/affected_tests.py`
selects for the working-tree change against `HEAD` (staged, unstaged and
untracked files). `uv run python scripts/affected_tests.py --explain [PATH ...]`
says why each path selects what.

For a handoff, record the base SHA before the first slice commit and give it
to the clerk. On the slice checkout, use that same SHA even after committing:

```bash
base=$(git rev-parse HEAD)  # at slice start
# After the slice commits, preview the selection, then run it.
uv run python scripts/affected_tests.py --base "$base" --explain
just test-since "$base"
```

The comparison includes staged, unstaged and non-ignored untracked files.
An identical tree prints `NONE` and the recipe skips pytest. An unknown base
stops the recipe with an error. A deleted path, including the old name in a
rename, selects `ALL` because its dependencies can be missing from the
current import graph.

The rules:

- a changed test file selects itself;
- a changed module selects every test file whose import closure contains it
  (static imports read with `ast`, import lines inside the source of child
  programs, and dotted module names in strings such as
  `importlib.import_module("ops_deploy.x")` or monkeypatch targets), and the
  tests that load a helper importing it by path (`tests/integration/*/harness.py`,
  `smoke/*.py`: helpers no test imports, found by the tests naming them);
- any file selects the test files that import a module naming it (its file
  name, a path suffix such as `traefik_routine/run.sh`, also spelled as path
  segments, `"golden" / "nyxmon"`, or a template family prefix such as
  `ssh_guard_deploy__`), and, under `services/<svc>/` or `infra/<x>/`, the
  tests of that package;
- `PATH_RULES` in the script adds what only a run shows (tests that build a
  path at run time, such as `f"smoke/daybook_{name}_native_fixture.py"`);
- `tests/test_policy.py`, `tests/test_traefik_hsts.py`, `tests/test_size_cap.py`
  and `tests/test_affected_tests.py` always run, and the sweeps over the whole
  package (`tests/test_become_environment_secrets.py`,
  `tests/test_remote_shell_execution.py`, `tests/test_traefik_edge_headers.py`)
  on any change under `src/`;
- the whole suite runs (fail open) for the core packages (`core`, `ops`,
  `helpers`, `base`, `testing`), `conftest.py`, test helpers imported by 15
  or more test files (such as `tests/fakehost.py`), `pyproject.toml`,
  `uv.lock`, the `justfile`, the selector itself, any path no rule maps
  (documentation no module names runs only the always-run tests), and any
  Python file under `src/` or `tests/`, or `smoke/*.py`, that does not parse
  (`--explain` names the file and line; the selector does not cache it).

The script caches what it parses in `~/.cache/ops-deploy/affected-tests.json`
(per file, by size and modification time); a selection takes about a second.
An unreadable or malformed cache is rebuilt. If only individual file records
are malformed, the selector reparses those files and reuses the valid records.
For one changed source file it typically picks a few dozen of the roughly 500
test files.

The rules were checked against a full run that recorded, per test file, the
modules it executed (coverage with `--cov-context=test`) and the repo files it
opened, listed, ran or imported, also inside child Python processes (through
a `sitecustomize` on `PYTHONPATH`; children started with `-I` or a clean
environment are not seen). Every file a test opened, ran, imported or
executed is now selected when it changes; what remains are directory
listings by the import system. It is still an inner loop that a rule can
miss (a path a child process builds, a file only stat-ed): run `just test` or
`just check` before each commit.

## Golden host files

Rendered host files are pinned under `tests/golden/`; after an intended change
to one, rerun its test with `OPS_DEPLOY_UPDATE_GOLDEN=1` and review
`git diff tests/golden` (see [Testing deploys](concepts/testing.md#golden-host-files)).
There are no Ansible parity, drift or role-oracle tests any more, and no
`just test-parity`: every deploy runs on pyinfra, and nothing in the suite
needs an ops-library checkout or `ansible-core` (the macOS SSH tunnel's
authorization transport is compared with the original Ansible SSH arguments
frozen as literals in `tests/test_macos_ssh_tunnel_transport.py`). The owned native harnesses
under `tests/integration/` and their workflows run pyinfra only: since
2026-11-16 none installs Ansible or checks out ops-library.

The USB backup tests exercise bookmark pruning, retention and attestation with
in-memory ZFS responses and temporary files. The storage and mail monitoring
tests run the packaged renderers with local fixtures. To run these checks:

```sh
uv run --locked pytest tests/test_zfs_usb_bookmark_anchors.py tests/test_zfs_usb_snapshot_retention.py \
  tests/test_zfs_snapshot_file_attestation.py tests/test_usb_replication_health.py \
  tests/test_nyxmon_storage_exporter.py tests/test_mailgun_relay_probe.py tests/test_mail_monitoring_probe_settings.py
```

## Rules enforced by tests and lint

- Never enable pyinfra privilege arguments or choose another user in `ops_deploy`
  (`tests/test_policy.py`): sudo/doas/dzdo/su uploads otherwise use shared plaintext
  temporary staging. Literal `False` may disable each actual SDK flag. Empty/None
  user clearing requires the corresponding flag disabled in the same call;
  `_su_user` clearing requires all three flags disabled (there is no `_su` flag).
  True, dynamic values, integer zero, user overrides and clearing alone remain
  forbidden. Explicit private connecting-identity handoffs preserve this invariant.
- No secret-looking or payload (`*_JSON`, `*_DATA`, `*_SPEC`) environment
  name in a user-switched command's environment or on a command line, and no
  pyinfra `_env` (`tests/test_become_environment_secrets.py`, see
  [Secrets](concepts/secrets.md#rules)).
- `pyinfra.api.MaskString` is banned (ruff `TID251`); use `HiddenValue`.
- Every service package under `src/ops_deploy/services/` (except private
  `_name` packages) has a page in the `mkdocs.yml` navigation:
  `docs/services/<package>.md`, or the shared page `SHARED_PAGES` in
  `tests/test_docs_coverage.py` names for it, which must mention the package.
  Every `docs/services/*.md` is in the navigation, since `mkdocs build
  --strict` does not warn about a page left out of it. A new service adds its
  page and its nav entry in the same change.
- The suite must not touch the network or the controller's rsync; use the
  [test harness](concepts/testing.md). It has grown to several thousand tests
  that wait on many real subprocesses, so it takes minutes, not seconds (see
  `just test` above): keep new tests in-process where you can and give a slow
  one a reason.
  `tests/smoke/` is the exception and is skipped unless `just smoke` runs it.

## Size cap on the shared layer

The shared layer (`src/ops_deploy/helpers`, `ops` and `core`) must stay at or
below **1,700 code lines**. The cap guards against framework creep: services
should call a small set of plain helpers, not grow an abstraction layer.

The cap was 1,500 until the owner raised it to 1,650 on 2026-10-21, to make
room for `helpers.rust_release`, the Rust release helper shared by all Rust
ports (the shared layer was then at 1,633 code lines).

On 2026-10-27 the approved existing `sync_tree` extension added 45 shared code
lines (1,648 → 1,693): explicit remote rsync selection and a verified preceding
preparation operation for genuinely fresh destinations. The cap is now 1,700.
The native uv branch remains in `base`, and service-specific Darwin operations
remain in their service packages; this change adds no shared Mac framework.

On 2026-12-11 and 2026-12-12 the exact CPython releases and the repair of an
incomplete venv took the layer to 1,766 code lines. The cap stayed at 1,700:
two modules that only service deploys import moved out of `helpers` to the
services, `services._python_runtime` (42 code lines) and
`services._python_security` (52), as `services._service_home` had before. The
layer is at 1,672 code lines since. Building blocks of this kind, which
services use but `helpers`, `ops` and `core` do not, belong there.

`scripts/size_cap.py` (`just size-cap`) prints line and code-line counts per
layer and exits non-zero above the cap. A code line is a physical line holding
at least one Python token other than a comment, outside a docstring (the first
string statement of a module, class or function). Blank lines, comments and
docstrings are free, since the rendered documentation is built from them. Only
`*.py` files count; Jinja templates do not. Services (`services/`), the
host-level base deploys (`base/`) and the shared host services (`infra/`) are deploys, not part of the shared layer, and do not
count.

Run `uv run --locked python scripts/size_cap.py --files` for every file's
contribution to the current total, largest first. Ties are ordered by path
relative to `src/ops_deploy`. Above the cap, the default invocation prints
the five largest contributions to standard error. These counts describe the
current tree, regardless of which files changed.

`just check` runs the default size-cap check, and `tests/test_size_cap.py` also fails the suite
above the cap. Record the numbers at each phase gate. Raising the cap is an
owner decision; change `DEFAULT_CAP` only together with that decision.
