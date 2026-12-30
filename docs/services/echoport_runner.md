# Echoport backup runners (generic parts)

`ops_deploy.services._echoport_runner` holds what the Echoport backup runners
that FastDeploy starts have in common: the port of ops-library's
`fastdeploy_runner` role, the runner templates of its `echoport_backup` role,
and the pieces shared by the former ops-control register playbooks
(`playbooks/common/*.yml`, removed 2026-11-16). Each runner is ported in a slice of its own,
which adds its config in ops-control and its own entry point (design note
`ECHOPORT-FASTDEPLOY-REGISTRATIONS-20261105` on ops-meta's `pyinfra-port`
branch, §3 and §3.8). The same-host root runners (class A1) use
`registration.register_runner` below. The deploy-user runners (classes A2
and A3, and heis-production and villakunterbunt-staging) use
`registration.register_deploy_runner`. The generic runner `echoport-backup`,
which serves many Echoport targets, uses `generic.register_generic_runner`.

## Runner installation (`RunnerConfig`, `deploy_runner`)

`RunnerConfig` carries the `fastdeploy_runner_*` variables the former playbooks passed;
`None` means the role's default, derived from the other values as the role
derives it. Validation is the role's first task: a service name of
`[a-z0-9][a-z0-9_-]*`, steps, exactly one of `template` (a vendored runner
template) and `content` (the literal script), a script directory directly
below `libexec_root` and outside the FastDeploy site, plain user names, a
sudoers file directly in `/etc/sudoers.d` and mode `0750` or `0755`.

```python
from ops_deploy.services._echoport_runner import RunnerConfig, install_runner

cfg = RunnerConfig(
    service="paperless-backup",
    description="Paperless backup - same-host PostgreSQL + filesystem backup/restore",
    steps=("init", "dump_database", "upload", "result"),
    template="paperless_backup.py.j2",
    run_as="root",
)
install_runner(cfg, template_vars)  # inside a deploy; deploy_runner is the @deploy wrapper
```

The steps, in the role's order:

| # | Role task | Port |
|---|---|---|
| 2 | parent of the libexec root `root:root 0755`; every directory above it root-owned and writable only by root | the directories above the parent are read while planning (`stat`, no link followed); anything else refuses before any write; the parent is then made `root:root 0755` |
| 3 | libexec root and script directory `root:root 0755` | `files.directory` |
| 4 | the script, `root:<deploy group>` with the configured mode | `files.put` of the rendered template or the content |
| 5 | services root and service directory `root:root 0755` | `files.directory` |
| 6 | `config.json` (`root:root 0644`): `to_nice_json` of name, description, `deploy_script`, steps, plus a newline | byte-identical (`indent=4`, sorted keys, ASCII escapes) |
| 7 | sudoers: `fastdeploy ALL=(deploy) NOPASSWD:NOSETENV: <script> *`, plus `deploy ALL=(<run_as>) ...` with `run_as` | `helpers.users.sudoers_file`: staged, `visudo -cqf`, then moved in place |
| 8 | `commands.py syncservices` as the fastdeploy user in the site | the same command, but only when `config.json` changed or FastDeploy's stored service (`select data::text from service where name = ...` as `postgres`, read while planning) differs from it; a failed read syncs and reads again |
| 9 | remove the legacy copies (default `<service dir>/backup.py`) | after the sync, never the installed script |

On a host the role (or an earlier run) left in place, a run plans no
mutating operation.

## Runner templates (`render`)

`templates/` holds the role's `templates/*.py.j2` with the includes
`_action.py.j2`, `_backup_key.py.j2`, `_restore_scratch.py.j2`,
`_restore_scratch_local.py.j2`, `_restore_switch.py.j2`, `_hold_snapshot.py.j2`,
`_postgres_switch.py.j2`, `_staging_postgres_restore.py.j2`, `_work_dir.py.j2`,
`_sqlite_backup.py.j2`, `_sqlite_sidecar_copy.py.j2`, `_report.py.j2`,
`_remote_copy.py.j2`, `_remote_dump.py.j2`, `_object_check.py.j2`, `_file_trees.py.j2`,
`_termination.py.j2` and `_bucket_list.py.j2`; ops-deploy is their source
since ops-library was archived (2026-11-17), and later fixes (for example
the FastDeploy restore recovery below) change them here only. The ones in
`render.FORKED` had moved on before that: `unifi_backup.py.j2` and `minecraft_java_backup.py.j2`
moved on here after their registration moved to pyinfra (2026-11-09,
restores onto a fresh install, below), and
`villakunterbunt_staging_backup.py.j2` (2026-11-10: the restart of the
staging services is armed before the first stop and tries every service,
so a failed Django stop or start no longer leaves Next.js down), and
`marina_staging_backup.py.j2` (2026-12-06, below), and `backup.py.j2`
(2026-12-18, the local scratch restore, below). The copies in ops-deploy
are the ones used for deployment.

### Selecting a job (`ECHOPORT_ACTION`)

Every runner template reads the action through `_action.py.j2`. In the job's
`context.env`, omit `ECHOPORT_ACTION` for the default backup, or set it to the
exact string `backup` or `restore`; the marina and villakunterbunt runners
and the generic runner `echoport-backup` also take `restore-scratch` (below). An empty string, JSON null, another type,
another spelling (`RESTORE`) or an unknown action fails the job: the runner
reports the input error in `ECHOPORT_RESULT` before either flow starts. The
change reaches a host when its runner is registered again.

The Echoport, FastDeploy, Graphyard and Paperless runners also read a job whose
`context.env` is empty from `context` itself, and take a key missing there from
the process environment. For a manual backup in a shell that exports
`ECHOPORT_ACTION`, set the action to `backup` explicitly.

### Retention of external work directories

Runners using `_work_dir.py.j2` create private `locked-<runner prefix>...`
directories on the configured mount. Creation and pruning take a short-lived
exclusive flock on the work directory. Before releasing it, the creator locks
the new directory itself. A subsequent start removes an expired directory
only if it can acquire that lock. An open archive remains accessible even if
its directory timestamp is old. Exiting or killing the runner releases its
lock automatically. Normal end-of-run cleanup still happens immediately.

After updating the ops-control pin, re-register each affected runner (for
example, `just register-graphyard-backup`). Older runners ignore the new
prefix. New runners leave directories with the old prefixes alone because
there is no reliable way to tell whether an older job is still using one.
After draining older jobs, inspect and remove their abandoned directories
manually. Keep any explicitly retained recovery snapshots.

### Backup object keys for Minecraft Java, UniFi and Home Assistant

A nonempty `ECHOPORT_KEY_PREFIX` still selects `<prefix>.tar.gz` verbatim.
With an empty or omitted prefix, each runner writes
`<target>/at-<timestamp>/run-<run-id>.tar.gz` using the timestamp and run
ID from Echoport, each URL-escaped as one path component. Replaying the same
context replaces its object. A different timestamp keeps a separate generation
if an Echoport database restore reuses the numeric run ID. Callers that omit
the timestamp get `<target>/run-<run-id>.tar.gz` and must keep run IDs unique
for that target, including after database recovery. Without a run ID the runner creates a new
`<target>/backup-<uuid>.tar.gz` on each invocation.

Use the successful backup result's bucket, key and checksum for restore.
Restore reads `ECHOPORT_KEY` as supplied, including keys from older backups.

### Local SQLite online backups

Every local online backup attempt opens the existing source with SQLite
`mode=rw`. This includes committed WAL data and permits hot-journal recovery.
If the source disappears after validation or between retries, the runner
reports failure, removes its partial copy and skips upload. The shared
integrity check also requires an existing database. Re-register the affected runners
after updating the ops-deploy pin.

The Heis runner takes this backup on the remote host over SSH, with the same
arguments and `mode=rw`. Before it stops the unit it also requires a non-empty
database file (`test -f`, `test -s`): `readlink -f` accepts a missing one, and
without `mode=rw` `sqlite3` creates it and backs up an empty database. The
integrity check of the Heis and Villa Kunterbunt backups accepts only the exact
output `ok`. Until 2026-12-22 it searched the output for `ok`, which an error
naming an index such as `authtoken_token_key` contains too.
`tests/test_echoport_runner_heis_backup.py` covers both runners.

### Directories in a marina backup

A runner on `marina_staging_backup.py.j2` requires every directory its Echoport
target names (marina-production, nina-staging). If one is missing or its check
over SSH fails, the backup fails before the unit is stopped. Until 2026-12-22
the runner left the directory out and reported success with a database-only
archive. A target that names no directory (marina-staging,
durchreiche-production) stays database-only.

### How long a marina backup or restore stops the site

A runner on `marina_staging_backup.py.j2` stops the unit only while it copies
the database files and the directories. It starts the unit before it checks the
database, packs the archive and uploads it. Until 2026-12-29 the unit stayed
stopped until the upload was verified, so a store that hung kept the site down.

- The restart is armed before the stop, in a backup and in a restore: a stop
  that works on the host but whose reply is lost no longer leaves the unit
  stopped. In a restore nothing has changed at that point.
- A failed start is tried five times, 20 seconds apart. If all fail in a backup,
  the archive is still made and the start tried again after it; a unit that does
  not start then fails the run ("Backup succeeded but service restart failed").
- SSH notices a dead connection after a minute (`ServerAliveInterval=15`,
  `ServerAliveCountMax=4`), and no single command (SSH, scp, rsync, `mc`) runs
  longer than 600 seconds. A command that does is killed with its children and
  counts as failed (exit 124).
- At its runtime limit FastDeploy closes the runner's output, but the runner
  goes on. It ignores the closed output and still starts the unit. After a
  SIGTERM it starts the unit, too
  ([below](#a-run-that-is-ended-with-sigterm-_terminationpyj2)).

A restore that cannot verify the old database still leaves the unit stopped
(below). `villakunterbunt_staging_backup.py.j2` is not changed.
`tests/test_echoport_runner_marina_downtime.py` covers these cases.

### Dumps between the hosts (`_remote_dump.py.j2`)

The four PostgreSQL runners of homepage and python-podcast (production
database and staging) back up with `pg_dump` into the SSH connection, like the
Django Chat runner, so no dump lies on the source host. Until 2026-12-29 they
wrote `/tmp/echoport_<site>_dump_<time>.dump` there, readable by every account.
If removing it failed, the run still reported "Temporary files cleaned", and no
later run removed the file because its name held the time.

A restore uploads one file to staging, because `pg_restore` reads it there:
`/tmp/echoport_<site>_restore_from-<production|staging>.dump`, 0600 and owned
by postgres (the pinned key's guard writes it as postgres; these restores need
the guard on staging). Only a restore with python-podcast's private media,
which works only without the guard, uploads it 0644. Each runner has one
fixed name and FastDeploy runs one job per runner at a time. If the file cannot
be removed, the `cleanup` step says `WARNING: could not remove <host>:<path>`,
and the runner's next backup or restore removes it. The step's state stays
`success`, since Echoport would take a failed step for a failed backup.
The private media directories of python-podcast have random names (`mktemp -d`,
0700); the warning names one that stays, to be removed by hand.

The guard needs no new rule. `tests/test_echoport_runner_postgres_restore.py`
runs all four runners through it.

### Member names in an archive

Before a restore extracts an archive it checks every member. A `..` path
component is refused, and so is any name that resolves outside the extraction
directory. Two dots inside a name (`media/a..b.jpg`) are ordinary. Until
2026-12-22 most runners refused these too, and with them the whole archive;
archives made before then need no change and can be restored with a
re-registered runner. `tests/test_echoport_runner_archive_names.py` runs
`safe_extract_tarball` of every template that has it with such names and with
real escapes; the generic runner and GoToSocial extract with functions of their own.

### Directory trees in an archive (`_file_trees.py.j2`)

The FastDeploy, Weeknotes, Paperless, SnappyMail, Vaultwarden, Home Assistant,
Minecraft Java, Graphyard, Delve and UniFi runners copy whole directories with
`rsync` and check them against `manifest.sha256` on a restore.

- **Links out of the archive** (an absolute target, or `..` beyond the
  archive's root), FIFOs and devices are left out by a restore. The backup
  names them in a `WARNING` in its `upload` step and in its final message, the
  restore in `extract` and its final message. Everything else is restored.
  Because the restore mirrors directories, such a link is gone from the live
  directory afterwards; create it again by hand or with the next deploy. Until
  2026-12-29 one such link made the restore refuse the whole archive, after
  backups that reported success. Archives from before then are restorable with a
  re-registered runner.
- **Files that vanish during the copy.** A backup copies next to the running
  service. When `rsync` reports vanished files (exit status 24), the copy is
  repeated, up to five passes, until one meets none; the backup then ends with
  a `WARNING`. A name that stays listed but cannot be read (a damaged file
  system) therefore still fails the backup, and so does every other error, at
  once. Where the service is stopped (safety snapshot, restore) nothing may
  vanish, and status 24 is an error. Only the first of the two safety copies
  of Paperless and Home Assistant is made next to the running service. UniFi's
  backup stops the service, so there a vanished file is an error, too.
- **Restores and rollbacks compare by content.** Where the target already has
  files, `rsync` runs with `--checksum`: a damaged live file with the size and
  modification time of the restored one is replaced, too (until 2026-12-29 it
  stayed). A restore reads both sides once for that. The same goes for the
  second safety copy of Paperless and Home Assistant, taken with the services
  stopped. Backups are as quick as before. What Paperless has waiting in
  `consume` is still only added to, never replaced.
- **Not yet over SSH.** The marina and Villa Kunterbunt runners restore media
  directories into the filled live ones by size and modification time, and so
  does the way back of the [uploaded files](#uploaded-files-of-another-host-remote_files_backuppyj2):
  the pinned key's guard (Python and Rust) refuses the server options of
  `--checksum`. When live files may be damaged, run
  `find <live directory> -type f -exec touch {} +` on the host first. Then
  every file differs in its time and is written again. GoToSocial and Heis restore
  into a new directory and are not affected.
- The manifest lists regular files only. Names that end in a space or hold a
  line break or carriage return no longer fail the check.
- Home Assistant refuses an archive without `config` or `data` before it stops
  anything.

The other runners need nothing else of this. The generic runner leaves such links out
already; marina and GoToSocial copy with `rsync --safe-links`, so links out of
the copied directory never reach their archives; the rest archive database
dumps and single files. The Heis and Villa Kunterbunt runners still refuse an
archive with such a link.

`tests/test_echoport_runner_file_trees.py` runs backup and extraction of these
runners with real `rsync` and `tar`.

### A run that is ended with SIGTERM (`_termination.py.j2`)

SIGTERM (`kill <pid>` of the runner, a shutdown of the host) used to end a
runner at once and left a stopped service stopped. Now it fails the run like an
error, with `ended by SIGTERM` in the result:

- Before the first change, whatever the run stopped starts again.
- After it, the run rolls back like after a failed health check and starts the
  service. Where a runner has no automatic rollback, or it is disabled, that
  runner's rules for a failure apply.
- Once the restored state is confirmed, the run finishes and reports success.
- A second signal does not cut the rollback short. The rollback takes as long
  as one after an error; at a shutdown systemd may kill the runner before that.
- SIGKILL (the kernel out of memory, a lost host) cannot be handled. Each
  runner's section describes what a run leaves behind then.

Every runner that stops a service does this, also in the backups that stop one
(marina, UniFi). A Minecraft backup turns automatic saving on again. Particular
cases:

- Graphyard, ended while the InfluxDB restore runs: only the docker client ends
  with the runner, the restore in the container may go on. The runner writes
  nothing next to it: the units stay stopped, and the result names the safety
  snapshot.
- marina: the signal waits for the check of the old database and for the rename
  of the restored one. After the rename the site starts on the restored
  database.
- UniFi: a rollback returns MongoDB only
  ([below](#recovering-a-partial-unifi-restore)). The signal therefore waits
  until the data directory and the configuration are copied completely; UniFi
  then starts on the old database with the archive's files, as after a failed
  health check, and the result says what to reconcile.
- homepage and python-podcast on staging: the signal waits for the unit that
  switches the database.
- Delve has its own rule
  ([restore](delve.md#recovering-an-interrupted-echoport-restore)): after the
  first change it stays stopped.
- The Heis and Villa Kunterbunt runners do not handle SIGTERM.

At its runtime limit FastDeploy does not end a root runner; it closes the
runner's output. These runners ignore that and go on to their end. Before, the
next line they printed ended them, with the service possibly stopped.

A stop that reports a failure can still take effect. These runners start the
service again in that case, too; the generic runner and Home Assistant name a
service that does not start. Ctrl-C (SIGINT) works as before (described at each
runner).

`tests/test_echoport_runner_termination.py` and
`tests/test_echoport_runner_postgres_restore.py` send real signals.

### SQLite files copied from a remote host

The runners on `marina_staging_backup.py.j2` and
`villakunterbunt_staging_backup.py.j2` stop the unit, copy `<db>`, `<db>-wal`
and `<db>-shm` with `scp -f` and run `sqlite3 .backup` on the copy. `-wal`
holds committed transactions that are not in `<db>` yet. A copy without it
opens cleanly and passes the integrity check, so a file that is there but
cannot be copied must fail the run. Until 2026-12-22 any scp error for `-wal`
or `-shm` counted as "not found". Now `_sqlite_sidecar_copy.py.j2` skips a
file only when scp says that it does not exist (a cleanly closed database has
none); the exact rule is the one for the rollback journal below. Otherwise
the backup reports a failure that names the file, uploads nothing and starts
the unit again. Both templates copy `<db>-journal` by the same rule (the next
section; the Villa Kunterbunt template since 2026-12-22). Re-register the
affected runners after updating the ops-deploy pin.
`tests/test_echoport_runner_sqlite_wal.py` covers all three files for both
templates.

These two templates are the only ones that copy raw database files. The other
SQLite runners run `sqlite3 .backup` on the live path, where SQLite itself
finds the journal.

### A hot rollback journal

The runners on `marina_staging_backup.py.j2` (marina-staging,
marina-production, durchreiche-production) and on
`villakunterbunt_staging_backup.py.j2` back up a database that may be in
SQLite's rollback-journal mode, with the unit stopped. A writer that died in the middle
of a transaction leaves `<db>-journal`, and the database file may already
hold that transaction's pages. After the copy of `<db>` (and `-wal`/`-shm`)
the backup copies `<db>-journal` with `scp -f`, which the pinned guard
already allows for a missing file too; the copy is the existence check
(`test -e` also exits 1, silently, when the lookup fails, e.g. EACCES or
ELOOP). A journal that arrives sits next to the copy, so the local
`sqlite3 .backup` rolls the transaction back. Only exit 1 with scp's own
`scp: <db>-journal: No such file or directory` as the one line on stderr
(OpenSSH's own `** ` warning lines aside) means there is none. A guard
refusal or policy error (the guard exits 1 and says so on stderr), any other
lookup error, a lost connection, or a journal that does not arrive fails the
run (the unit is started again as before).
`tests/test_echoport_runner_rollback_journal.py` runs the rendered script
against a fake host with a database caught mid-transaction.

A restore must not leave the old journal either: SQLite would apply it to the
restored database. The next section describes how the runners move it aside;
the marina restore refuses to switch the database while a sidecar remains.

### Putting a restored database in place (`_restore_switch.py.j2`)

The generic runner and those for Vaultwarden, Home Assistant, Delve,
Graphyard and Echoport itself replace a SQLite database in this order, with
the service stopped:

1. Copy the archive's database next to the live one
   (`<db>.restore-<UTC stamp>`) and check the copy: not empty, read-only
   immutable `integrity_check`. It gets the mode and owner of the live one
   (`0600` where there is none); the archive's copy itself is `0644`. Until
   here the live files are untouched.
2. Rename the live database together with its `-wal`, `-shm` and `-journal`
   to `<db>.pre-restore-<UTC stamp>[-wal|-shm|-journal]`. Nothing is deleted.
3. Rename the copy into place.

If a later step fails, exactly the old files go back under their names. When
that fails as well, the service stays stopped, and the error in
`ECHOPORT_RESULT` names the paths to recover from. A service is started only
on a complete database. If there was none before the restore, the service
stays stopped after a failure, too, instead of starting on an empty one.

**After a successful restore the old files stay**, named in the runner's
output. They need as much space as the database did. Remove them by hand when
the restored service has proved itself; no backup or later restore does it.

What differs per runner:

- Generic: additional paths are switched and put back the same way, so a
  failure later on (ownership, start) returns the database and all paths.
  A directory that is itself a mount point cannot be renamed; its restore fails and the
  previous data is put back.
- Vaultwarden: the service stops before the safety snapshot, which holds
  attachments, sends, keys and configuration only. A damaged live database
  therefore no longer prevents a restore.
- Vaultwarden's saved settings (`data/config.json`, written by the admin panel)
  win over the environment file. Until 2026-12-29 they were not in the archive,
  and a restore left the host's file in force. Now a missing file is recorded
  (`saved_settings` in `manifest.json`), and the host's file always moves to
  `config.json.pre-restore-<UTC stamp>`. The archive's file takes its place
  (`0600`). If the archive has none, as in older ones, only the environment
  file counts, and the final message says so. A rollback puts the old file back.
  The final message also warns if the restored settings open the admin panel or registration.
- Vaultwarden and Echoport hold the snapshot outside the run directory, as
  `<work dir>/vaultwarden-recovery-<run>` and `echoport-recovery-<run>`, from
  before the first change until the restore or the rollback is complete. After
  a failed rollback or an interruption it stays there. A rollback also removes
  the files that only the restore created.
- Vaultwarden, interrupted with Ctrl-C (SIGINT): before the first change the
  service starts again, after it the service stays stopped.
- Home Assistant: the old databases (recorder, Zigbee and
  `homeassistant_backup_config_sqlite_databases`) move to
  `<site root>.pre-restore-databases-<UTC stamp>/` (mode 0700), beside the
  site, because the config rsync deletes what the archive does not have. The
  safety snapshot is brought up to date once the services are stopped. The
  databases of `homeassistant_backup_config_sqlite_databases` come with the
  config rsync, so the archive's copies are checked before the stop. Backups
  no longer copy `home-assistant_v2.db-journal` and `zigbee.db-journal` of the
  live files, and a restore ignores them in older archives.
  The Thread state (`homeassistant_backup_thread_state_path`) and a separate
  Matter directory lie outside the site: before the archive's copy goes in,
  each moves to `<path>.pre-restore-<UTC stamp>`. A rollback puts it back, with
  its modes, or removes what only the restore created. After a successful
  restore it is deleted together with the safety snapshot. Until 2026-12-29 the
  rollback reported "Rollback completed" and left the archive's Thread network
  in place.
- Delve and Graphyard take their safety snapshot with SQLite's backup, so
  they still refuse to restore over a damaged live database.
- Villa Kunterbunt: the runner works over SSH with commands the pinned guard
  already allows (`scp -f`/`-t` on `<db>.tmp`, `test -e`, and `mv` to a free name
  in the same data root). It checks the archive's database, uploads it, reads
  it back and compares the checksums, and only then moves the old files
  aside. A restored database that has to go again moves to
  `<db>.failed-restore-<UTC stamp>`. Media is copied in place: if that
  fails, the services start on the restored database and the run fails.
- Heis: the remote script moves the four files to
  `/home/heis/restore-safety/<restore id>/db.sqlite3*` and back. If the
  service does not stop for the rollback, nothing is moved; if the rollback
  fails, the services stay stopped. In both cases the watchdog timer, which
  would start them, is stopped.
- GoToSocial: `-journal` moves aside with the database, `-wal` and `-shm`.

`tests/test_echoport_runner_restore_switch.py` runs the rendered runners with
a leftover journal, a copy that breaks off, a failing rename and a failing
rollback.

### Putting a restored PostgreSQL database in place (`_postgres_switch.py.j2`)

The FastDeploy, Weeknotes and Paperless runners restore in this order:

1. Create `<db>_restore_<UTC stamp>` and load the dump into it. The first
   error ends the load (`pg_restore --exit-on-error`, `ON_ERROR_STOP`).
   FastDeploy's dump holds the backup run that wrote it, and any other run of
   that moment, as open. They get the current time as their end, or FastDeploy's
   deploy would refuse for good. History shows them as incomplete.
2. Check it: every table in `public` is readable as the application's role,
   and there is at least one row. Until here the service runs on the live
   database, and a failure only drops the new one.
3. Stop the service, then rename both databases in one transaction: the live
   one to `<db>_pre_restore_<UTC stamp>`, the new one to `<db>`. Remaining
   sessions are ended first.

If a later step fails, the service stops and the same renames run backwards.
When that fails as well, the service stays stopped, and the error in
`ECHOPORT_RESULT` names the old database and the held safety snapshot. The
snapshot holds files only; the old database is the database's copy.

**After a successful restore the old database stays**, named in the runner's
output. Drop it by hand when the restored service has proved itself; no
backup or later restore does it. A restore needs free space for a second copy
of the database.

Paperless takes its safety snapshot while the service still runs, brings it
up to date after the stop, and holds it as `<work dir>/paperless-recovery-<run>`
until the restore or the rollback is complete. The archive decides which of
`consume`, `export` and `logs` a restore writes to, and the snapshot holds
exactly those, whatever today's `include_*` settings are. What lies in `consume`
is not in Paperless yet, and the scanner can add to it at any time. Restore and
rollback therefore only add documents there. If another document has the name of
an archived one, the archived one is left out and a `WARNING` names it.
The consumer starts only after the restored state has passed its checks, so a
rollback cannot take away a document that it has just read.

A rollback of these runners and of the mail runners also removes the files
that only the restore created (a Traefik route, a unit, a sudoers file). After
a failure before the first change Paperless tries to start each of its
services, also when an earlier one fails, and the result names those that do
not run. An interrupt (Ctrl-C, SIGINT) is handled as
[for FastDeploy](#fastdeploy-restore-recovery).

Paperless keeps its installed units; only a missing one comes from the archive
([why](paperless.md#deployment-and-recovery)). The FastDeploy, Weeknotes, Graphyard, Minecraft Java,
Delve, UniFi and Vaultwarden (its drop-in) runners do bring back the archived unit, Home
Assistant and Echoport only with `restore_system_files`. None of these units names a mount today. After
restoring an archive that is older than the last deploy, deploy the service once more.

**On staging** (`_staging_postgres_restore.py.j2`, the four homepage and
python-podcast runners) the names are fixed, because the restore runs every
night: `<db>_restore` and `<db>_pre_restore`. One old database is kept; the
next restore drops it right before its own switch. The runner's SSH key cannot
rename a database. It starts `<site>-restore-switch.service`, which makes the
check and the renames, and after a failure
`<site>-restore-switch-back.service`; both come with
[`restore_scrub`](django_site.md#restore-switch). The destination's command
guard needs:

- `restore_databases`: `<db>_restore` and `<db>_pre_restore`, not `<db>`
  itself: nothing drops or creates the live database any more;
- `units`: the two switch units and the scrub unit.

Deploy the site and the guard policy before you register these runners. If a
unit is missing, the restore ends before it changes anything. A lock in
`/run/lock` allows one restore per site at a time, because two runners share
the names; the second one fails and changes nothing.

Private media (python-podcast, opt-in) is copied in place after the switch: if a
later step fails, the old database goes back, the copied media stays. The
command guard refuses this option, so it works only on a host without the guard.

**The mail runners** do not rename:

- PostfixAdmin shares its database with Postfix and Dovecot, which keep
  running. The runner writes all rows in one transaction, so any error
  leaves the old ones. The rollback also deletes the rows that only the
  restore added. An existing domain assignment gets the archive's `active`.
  Admins and assignments that the archive lacks stay, and a `WARNING` in the
  `restore_db` step and the final message names them: after a break-in, remove
  them by hand.
- SnappyMail has no database. Its archive must hold both data directories
  before anything stops. A backup fails without the PHP pool file and warns
  about a missing Traefik route.
- Both start nginx and PHP-FPM only on a complete state. After a failed
  rollback (also when only its health check fails) both units stay stopped, which takes down every site of this nginx, and
  the error names the held snapshot
  (`<work dir>/postfixadmin-recovery-<run>`, `snappymail-recovery-<run>`).
- After a failure before the first change, whatever ran before starts again,
  also a unit whose stop reported an error. The error names a unit that does
  not (`not running again: ...`). Ctrl-C (SIGINT) does the same; after the first
  change it leaves both units stopped and keeps the snapshot.

`tests/test_echoport_runner_postgres_restore.py` runs the rendered runners
against a throwaway PostgreSQL cluster: broken and empty dumps, open sessions,
failing switches, health checks and rollbacks. The commands for staging also
pass the Python command guard there.

`render.render_runner(template, variables)` renders one as Ansible's
`template` module did (`trim_blocks`, the final newline restored,
`StrictUndefined`), reproducing its `to_json`, `bool` and
`regex_replace` filters. `variables` are the resolved inputs; a
name the template reads with `default(...)` may be left out.
`render.render_text` renders a playbook's inline text (a task's `content:`)
the same way, including the old `quote` filter's behavior (`shlex.quote`).

### Generic SQLite and file restore

After download and checksum verification, `echoport-backup` extracts the
archive on its work mount. A manifest must match the requested target,
database source and filename, and set of registered additional paths.
Each registered path needs its own top-level archive name. Older archives
without a manifest use the registered basenames directly. Both formats
require all requested copies, including paths omitted by an older backup.
A directory restore can succeed with unsafe links omitted, including absolute
symlinks. The extraction step reports how many entries it skipped and names the first.
Each entry is checked against the staging tree as it stands when that entry
is extracted, so links from earlier entries cannot lead out of it.
An invalid manifest, or a skipped entry in an archive without a manifest, fails
the restore. Backup and restore both refuse a registration with repeated archive
names, or with an additional path that holds the database or one of its SQLite
sidecars. A database image must be nonempty and pass
SQLite's read-only, immutable integrity check. If verification fails, the
runner leaves the service, live data and SQLite sidecars untouched. After
that the database and paths are
[switched](#putting-a-restored-database-in-place-_restore_switchpyj2), and a
failure puts all of them back.
Files keep their archived mode, without setuid and setgid bits. Extraction
needs a Python with tarfile extraction filters (3.12, or a patched 3.11).

### Local scratch restore in the generic runner (`_restore_scratch_local.py.j2`)

Since 2026-12-18 the generic runner (`backup.py.j2`, root on the host of its
targets) takes `ECHOPORT_ACTION=restore-scratch` (Echoport `manage.py restore
<target> <run> --destination scratch [--keep-scratch]`) for database targets
without `backup_files`. It reads only the scratch fields of the request
(`ECHOPORT_RESTORE_SCRATCH_DB_PATH`, `ECHOPORT_RESTORE_KEEP_SCRATCH` `0`/`1`,
`ECHOPORT_RESTORE_DESTINATION=scratch`, `ECHOPORT_RESTORE_OWNER`), never the
poisoned `ECHOPORT_DB_PATH` and `ECHOPORT_SERVICE_NAME`, and refuses before
any write: a database path that is not plain or not under
`ALLOWED_BACKUP_ROOTS`, a restore ID that is not 1 to 12 digits, a request
with backup files, a restore owner that is not `user:group`, missing on the
host or root, a missing key or checksum, an existing scratch name.

Then, like the live restore, it downloads the archive, checks its SHA-256
against the run record, extracts it and checks the manifest (target, database
source and filename, no files); an archive without a manifest is refused. It creates
`<dir of the database>/.restore-scratch-<UTC stamp>-<restore id>` (`0700`)
and writes the archive's database into it, both as the restore owner
(`runuser -u <user> -g <group>`, `mkdir` without `-p`, the database written
by `python3 -I` to a new file opened `O_CREAT|O_EXCL|O_NOFOLLOW`, so a name
the owner placed there first fails instead of blocking; each step runs in its
own process group, killed and reaped after 30 minutes), never as root and with no `systemctl`. Root reads the copy
back through descriptors opened with `O_NOFOLLOW`: the dir must be the
owner's with mode `0700` and hold only the database, a regular file of the
owner (opened non-blocking, so a FIFO cannot stall the run) with exactly the
archived database's size (copied in 1 MiB chunks, at most that size plus one
byte). Verification: the copy's SHA-256 equals the archive's database,
`PRAGMA integrity_check` (read-only, immutable) prints `ok`, plus the table
count. Unless the request keeps the copy (and only after a passed
verification), the owner removes the dir (`rm -rf --`), which must then be
gone; a failed run always removes it. The result carries `destination`,
`scratch_path`, `kept`, `cleaned` and `verification` (`ok`,
`archive_sha256`, `db_sha256`, `integrity`, `tables`, `entries`). Every
successful backup now reports `capabilities: ["restore-scratch"]`.

A kept copy is removed by its owner (ops-control has the recipe for the work
app). `tests/test_echoport_runner_generic_restore_scratch.py` drives the
rendered runner with a real archive (live database unchanged, refusals before
any write, a differing copy, an extra entry and a symlinked database fail and
are removed, an existing scratch name is never removed).

### Uploaded files of another host (`remote_files_backup.py.j2`)

For uploads that have no backup because their service only gets a database
dump. The runner copies one or more directories with rsync, as the deploy user
over SSH; the service there keeps running. It needs no program on the other
host except rsync.

| Variable (`remote_files_backup_...`) | Meaning |
| --- | --- |
| `target` | the Echoport target, also the prefix in the bucket |
| `remote_user`, `host` | where the files are |
| `directories` | folder in the backup -> directory on the host, e.g. `{"media": "/home/club/site/media"}` |
| `work_dir`, `work_mount` | as for every runner |

- **Backup:** each run copies all files to the work dir, so it needs room for them there, and
  stores what the bucket does not have yet as
  `<target>/current/objects/<sha256>`. `<timestamp>/files.json` names the
  files, `<timestamp>/manifest.json` comes last (a manifest target for the
  [manifest gate](../backups.md#manifest-artifacts)). A directory without files fails the run, so does a link or
  another entry that is no regular file.
- **Stored files stay readable** (`_object_check.py.j2`): the bucket's listing
  shows a stored file's name and size, not whether its content is still right.
  Each run therefore reads a seventh of the stored files, by the day and the
  file's SHA-256, so a daily backup reads each one once a week. A file that is
  damaged or cannot be read is replaced with the one from the host, which the
  run has just copied and hashed; the final message has a `WARNING`, and older
  backups are whole again. If the host does not have the file any more and a
  kept backup names it, that backup cannot be restored: the run stores its own
  backup, then **fails** and names the affected ones, and those whose
  `files.json` cannot be read either. It does so once a week
  until retention has deleted them. A second copy of the bucket may still have
  the file, as `<target>/current/objects/<sha256>`.
- **Restore:** an Echoport restore never writes to the other host. It checks
  the manifest, the list and every file against their SHA-256 and puts them
  into the new directory `<work_dir>/restored-<restore id>` (files 0644,
  directories 0755, below the private work dir). Copy from there what you
  need, then delete it; nothing else does.
- **Guard:** the other host's `echoport_remote_command_guard` policy needs each
  directory as a `path_roots` entry with the files' owner. That entry also lets the key write
  there as that owner, which is the way back:
  `rsync -a --no-D <restored>/media/ root@<host>:<directory>/` (against damaged
  files there, [touch them first](#directory-trees-in-an-archive-_file_treespyj2)). It also gives
  the files and directories there the modes of the copy, 0644 and 0755: where
  the service uses others, note them before and set them again afterwards.
- **Retention** deletes old `<timestamp>` prefixes. Files that no backup names
  any more stay below `current/`.

### Live SQLite restore in the marina template

The runner checks the archived SQLite file on macmini with
`PRAGMA integrity_check` before stopping the unit. It requires a standalone
database and opens it without applying any sidecars. The live restore uses
the configured database, unit and owner. Live backup and restore invocations
for one registration share a lock on macmini and a second invocation fails
while the first holds it. During a live restore, other clients and maintenance
jobs must leave the database closed.

After the stop, the runner verifies the canonical paths of the database and
its rollback journal, WAL and SHM. It distinguishes missing files from
lookup failures using the guarded SCP copy. If any sidecar exists, SQLite on
the destination opens the old database under its service account and takes
a temporary snapshot. This lets SQLite recover a hot rollback journal or
checkpoint a WAL against the database that created it. The temporary
snapshot is then removed. The runner requires all three live sidecars to be
absent before uploading the checked image to `<db>.tmp`. It sets ownership
on the upload and atomically renames it over the live database.

An upload or ownership failure before the rename starts the old unit if the
old generation was verified. After an acknowledged rename, a later media
failure starts the unit with the restored database. The result still reports
the media failure. If sidecar absence cannot be verified, the old database
is missing before a failed switch, or the rename result is uncertain, the
unit stays stopped. For example, a persistent rollback journal that SQLite
leaves in place requires operator inspection. Before starting the unit,
confirm any outstanding restore command has ended and check the database
together with its sidecars. A live restore replaces the old database and
does not retain a rollback copy.

Install the destination's distribution `sqlite3` if needed. The existing
guard permits recovery when `echoport_remote_command_guard_policy` includes
an exact `sqlite_snapshots` entry for the database.

```yaml
sqlite_snapshots:
  - database: /home/marina/site/db.sqlite3
    owner: marina:marina
    temp_dir: /var/tmp/echoport-marina-restore.XXXXXX
```

In ops-control, set this entry in `inventories/prod/host_vars/marina.yml`
and `staging.yml` for their Marina registrations.
For Durchreiche on `production`, append an entry with
`/home/durchreiche/data/db.sqlite3`, `durchreiche:durchreiche` and the same
temporary directory template in `production.yml`, preserving the existing
GoToSocial entry. Update the no-snapshots assertion in ops-control's
`tests/test_marina_production_backup.py` to check the exact Marina entry.

Integrate ops-deploy before updating the ops-control pin. Run
`just pin-deploy-backup-key <host> 1` for the dry run and apply the relevant
guard policy before re-registering the corresponding backup runner on
macmini. Keep FastDeploy's existing live restore permissions. Verify a new
backup with the scratch restore or the read-only production restore check.
A live production drill requires separate authorization.

### FastDeploy restore recovery

`fastdeploy_backup.py.j2` serves `fastdeploy-backup` and
`weeknotes-home-backup`. The runner stops the configured writers and checks
each unit's `ActiveState` and `InactiveExitTimestampMonotonic` before taking
the safety snapshot, and again after it: a writer that left `inactive`
meanwhile (started, or failed after running) or started and stopped again
stops the restore before any data changes. The snapshot must contain
the services and runner directories and the environment file (a runner
directory that does not exist yet, as on a new machine, counts as empty); the
old database stays in PostgreSQL ([above](#putting-a-restored-postgresql-database-in-place-_postgres_switchpyj2)).
A stop or snapshot failure before data changes brings previously active
writers back. Rollback checks the stop and snapshot again before copying files.
It restarts previously active writers only after files, ownership and database
have been restored. An interrupt (Ctrl-C, SIGINT) before the first data change
starts the previously active writers again; after it (also during failure handling and rollback),
the runner stops all writers, also those it had already started on the
restored data, and keeps the snapshot. Restore and rollback both end the file
copy with `systemctl daemon-reload`, so the service starts with the unit file
that is in place.

On failure, the Echoport result includes the original error, rollback progress
for files and database, and the last known state of each writer (with automatic
rollback disabled: how far the restore of files and database got). If recovery is
incomplete, the result gives the private `fd-recovery-*` directory on the
encrypted work mount (created with the work directory's mount and owner
checks, kept from the first data change until a restore or rollback is
confirmed, also when the run is interrupted; an interrupted run usually emits no
result, so take the path from its earlier `safety_snapshot` step); with `fastdeploy_echoport_backup_create_safety_snapshot` disabled
there is none. Check each unit, finish restoring the files from that
directory, rename the old database back (the result names it), then restart
the writers and verify application health.
Remove the retained directory after verification. Normal stale-run cleanup
does not prune it. With `fastdeploy_echoport_backup_cleanup_safety_snapshot` disabled,
successful restores and successful rollbacks also leave a snapshot. Its path is in the
`safety_snapshot` step. Remove these snapshots manually to reclaim disk space.

## Object-store access (`access.minio_access`)

The port of `common/backup_minio_account.yml`. ops-control resolves the
target from `vars/backup_minio_accounts.yml` into a `MinioAccess`
(target, OS user, alias, store URL, retired aliases) and passes the access key
and secret. Every target is on RustFS with its own scoped account
(`store: rustfs`, `scoped` and `rustfs_account` true, the defaults; anything
else is refused): the MinIO store, where this created the account through
root's MinIO admin alias, and the shared alias with the MinIO root
credentials are removed with MinIO. The registrations install the
pinned `mc` (`ops_deploy.services._echoport.mc.install_mc`: `RELEASE.2025-08-13T08-35-41Z`,
linux-amd64, `/usr/local/bin/mc`, `root:root 0755`) before the access: a file
with the pinned sha256 is kept, anything else is downloaded and verified
before it replaces the file. While planning, a host without `mc` reads every
alias as missing.

- the access key must be the account user `bk-<sha256(target)[:17]>` and the
  secret must not be `CHANGEME` (the MinIO role's 32-to-40-character check
  went with the MinIO store);
- the runner user's `mc` alias is imported from a private file in a
  root-owned `0711` temporary directory when its stored URL, access key or
  secret differs (`mc alias import`; the credentials never reach argv), and
  the retired aliases are removed when present;
- the RustFS deploy creates the account, and the run proves it with
  `mc ls <alias>/backups/<target>/` as the runner user;
- a runner without an alias (`os_user` `none`, rclone) changes nothing here.

The registry's own refusals (an unmanaged entry, a target without its secret
or RustFS account) stay with ops-control's resolution.

## Work dir (`access.work_dir`)

The port of `common/backup_work_dir.yml` for runners that run as a non-root
user. The work dir must be a normalized path strictly below the mount
(default `/mnt/cryptdata`) and the owner must not be root. While planning,
the run refuses when the mount is not mounted or a path on the way is a link
or not a directory. Missing parents are created `root:root 0700` (existing
ones keep owner and mode, so the ACL mask stays); each parent gets the ACL
entry `user:<owner>:--x`; the work dir itself is `<owner>:<owner> 0700`.

## Known host (`access.known_host`)

The port of `common/deploy_known_host_ed25519.yml`: exactly one ed25519 key
for the name, either the inventory host's pin (used only when that host's
`ansible_host` is the name) or the controller's `ssh-keyscan -q -t ed25519`
(trust on first use; a scan that gives no answer within 60 s, or an
`ssh-keyscan` that cannot run, refuses cleanly). Anything else refuses while
planning. A pinned key is never put in place of another one: when the
file's `ssh-keygen -F` answer for the name holds an ed25519 key other than the
pin (a plain or hashed entry; `@revoked`/`@cert-authority` lines do not count),
the run refuses before writing, so a changed host key or a wrong pin stops the
registration instead of being overwritten. Compare the host's key with the
inventory pin and correct the file or the pin by hand. A scanned key (no pin)
still replaces the old one, as the include did. A `ssh-keygen -F` that fails
(exit status above 1, e.g. an unreadable file) refuses instead of counting as
"no entry", and a name must be lowercase (OpenSSH looks up the lowercased name and
`ssh-keygen -F` matches hashed entries case-sensitively, so another spelling
could miss a conflicting entry). The line is written as
`known_hosts` `state: present` writes it (an
entry of the same type replaced in place, anything else appended); the file
keeps its owner and mode. `known_hosts_entries` takes several names for one
file (the former production-db playbooks included the task twice): every key is
resolved first, then the names are applied in order, each to the file the
previous one left (the host's `ssh-keygen -F` answers are read once and moved
past a replaced line), and the result is written in one upload. With
several names, a file without a final newline that would change refuses (the
module would append to its last line, so the answers read once would not
describe the file); an unchanged one is left alone.

Unlike the include, the result keeps one copy of each name's key line and
drops those names' `# <name>:22 SSH-...` banner comments. Until 2026-10-22
the former register playbooks appended the controller's `ssh-keyscan` output again
(on 2026-11-10 deploy's known_hosts on macmini held 51 copies of staging's
line, 21 of production's and 70 banners), so the next `just register-one` of
a runner with these names removes the leftovers in the same upload. Only exact
(whitespace-normalized) copies of the wanted line go: hashed and multi-host
entries, other hosts and a different key of the same type stay; a file
without duplicates is unchanged. The former playbooks left existing duplicates
in place.

## Same-host root runners (`registration`)

`RunnerRegistration` is one register playbook of class A1 (snappymail,
delve, echoport-self, fastdeploy, homeassistant, weeknotes-home, paperless):
the runner's `RunnerConfig`, the target's `MinioAccess`, the playbook's
packages and its template variables, resolved. `register_runner(cfg,
secret_key=...)` runs the playbook's tasks in its order:

1. the packages (`ansible.builtin.package`: `apt`, no cache update);
2. the pinned `mc` (`_echoport.mc.install_mc`; no change when it has the pinned sha256);
3. `backup_minio_account.yml` (`access.minio_access`) with the target's
   scoped account (`secret_key`, never in an argument);
4. `fastdeploy_runner` (`install_runner`) with the rendered template.

The config refuses what the playbooks refuse or never do: a template that is
no vendored runner, or one without `_work_dir.py.j2` (their "Require a
runner that works on the external disk only"), a runner that does not run
as root with root's alias, a target without its scoped account (root's
shared `minio` alias is retired, so the playbook refuses that too), and
template variables that name another alias, `mc` or bucket than the access.
The include's first task, the ops-library version assert, is not ported:
the templates are vendored here. Variables named in `default_ipv4_variables`
(homeassistant's `homeassistant_backup_health_forwarded_for`) get the host's
`ansible_default_ipv4.address`, the source address of
`ip -4 route get 8.8.8.8` read while planning, and `192.168.0.1` without a
route, as the playbook's `default(...)`; the template sees
`ansible_default_ipv4` with that `address`, the only key it reads. Like the
playbook's gathered fact, a changed default route renders a changed runner
on the next run (design note §3.3 proposed a fixed config value checked
against the fact; reading the fact keeps the playbook's behaviour).

The Echoport target row is not written: the A1 rows are kept by hand
(weeknotes-home's comes from the `weeknotes_home` deploy). On a converged
host the deploy plans no mutating operation.

unifi-backup and minecraft-java-backup are A1 with their playbooks' own
steps:

- unifi's MongoDB login (`/etc/echoport-backups/unifi-mongodb.json`, a
  `CredentialFile` as below) with `check="mongodump"`, the playbook's
  "Validate MongoDB backup credentials and auth DB": `mongodump
  --archive=/dev/null --gzip` of the database with that login. The check
  (`credential_check_command`) gets the file's text on stdin and hands the
  password to mongodump on its stdin (mongodump asks for one when it gets
  `--username` without `--password`); the password is on no command line,
  where the playbook had it under `no_log`. It runs while planning when
  `python3` and `mongodump` are installed, so a refused login stops the run
  before any write, and as a read-only step right after the file, as the
  playbook runs it;
- minecraft's "Ensure mcrcon is installed": `required_files`
  (`RequiredFile`), a missing `/usr/local/bin/mcrcon` refuses while
  planning with the playbook's message (the `minecraft_java` deploy
  installs it).

### The unifi runner's MongoDB password (never on argv)

The rendered unifi runner reads the login from
`/etc/echoport-backups/unifi-mongodb.json` and never puts the password on a
command line (`ps`) or in a tool's environment. For every MongoDB call it
creates a private `0700` directory below its work dir (prefix
`locked-unifi_backup_mongo_auth_`, so one left by a killed run is pruned with the
run dirs) and removes it when the call returns:

- `mongodump` (backup, safety snapshot, the restore's health check) and
  `mongorestore` read the password from a `0600` `--config` file there
  (`password: "<...>"`); host, port, user and authentication database stay
  on argv;
- `mongosh` (the collection count and `dropDatabase`) gets a script on stdin
  (`--file /dev/stdin`) that authenticates against the authentication
  database first; it runs with a private `HOME` whose mongosh config disables
  logging and telemetry, and the script quits before authenticating when
  that config is not in effect. The drop must print a confirmation marker.

Tool output in an error is reported with the password replaced by `********`.

### Recovering a partial UniFi restore

A failed restore reports the MongoDB rollback outcome in the Echoport result.
Once MongoDB was replaced, the runner starts a previously active UniFi again
only after a successful MongoDB rollback; otherwise it does not start UniFi.
If the restore had already started UniFi and the rollback could not stop it,
it may still run: check `systemctl is-active` and stop it before manual
recovery.
Once data sync starts, rsync may have replaced or deleted files under the data
directory, including the keystore and `system.properties`. Once the separate
config/system copy starts, its destinations may also have changed. Stop UniFi
before manual repairs. Reconcile the reported components with a known-good
pre-restore filesystem backup, including files deleted by rsync. Exclude the
MongoDB data files from this filesystem repair.

If MongoDB rollback also failed, the result gives the database dump directory
inside a root-only `unifi-recovery-*` directory on the encrypted work mount.
With UniFi stopped, verify the dump and database name, then use the runner's
MongoDB credentials to drop the partial database and restore the dump with
`mongorestore --db=<database> --dir=<reported-directory>`. For a previously
empty database, confirm the target and drop the partial database to recover
the empty state. There is no dump in that case. After reconciling the files,
reload systemd if the unit changed, start UniFi and verify controller health.
If the restore had already started UniFi (a failed health check), the rollback
stops it first; a failing stop counts as a failed rollback and keeps the dump.
Remove the retained recovery directory after verification to reclaim its disk
space. Automatic cleanup skips it. If moving the dump fails, the result gives
the original scratch path and its retention period. Copy that dump to a private
directory on the encrypted mount immediately, before the next stale-run cleanup.
If the restore process was interrupted after it began replacing MongoDB, look
for `locked-unifi_restore_*/safety_db/<database>` (or, if the rollback had already
moved it, `unifi-recovery-*/<database>`) in the work directory and secure the
dump from the interrupted run before starting another run.

### Minecraft Java backups

The runner and the manual lifecycle helper share one lock per server directory
for backups and restores. The runner takes it before reading the service state
and releases it after copying the world, runtime directories and configuration.
If a backup or restore holds the lock, retry after it finishes. After updating
the ops-deploy pin, run `just register-one minecraft-java-backup` in ops-control.

For a running server, the runner sends `save-off` and waits for
`save-all flush` to confirm that the world reached disk. Once the world and
runtime directories have been copied, it sends `save-on` before it packs or
uploads the archive. It also attempts `save-on` if an RCON reply was lost or
a copy failed. A stopped server is backed up without RCON.

If the job reports “Auto-save unconfirmed”, act immediately. Send `save-on`
over RCON and confirm the server replies that automatic saving is enabled or
already on. If RCON is unavailable, restart the Minecraft service. Retry the
backup after saving has resumed.

The runner expects the modern vanilla English RCON replies, including “Saved
the game” for a completed flush. A `save-off` or `save-on` reply counts when it
ends with the confirmation (a late reply to an earlier command may precede it).
When the resume fails after an earlier failure, the job message names both. Older or modified servers with different
feedback fail this check. The flush timeout is 30 seconds, matching the
manual lifecycle default. A world that takes longer to flush will fail the
backup even if the server finishes writing afterward.

### Restores onto a fresh install (unifi, minecraft-java)

Both runners take a safety snapshot before a restore changes anything. On a
fresh install there was nothing to snapshot and the restore failed before any
change (Echoport restore runs 306 and 307 on 2026-11-09): `mongodump --db=unifi`
writes no dump directory for a database without collections, and the
Minecraft world directory does not exist. Now:

- unifi asks `mongosh` for the database's collection count first; with none
  the `safety_snapshot` step logs "Database unifi has no collections:
  nothing to snapshot (fresh install)" and the restore goes on, and a
  restore that fails after the database changed drops the database again
  (the empty state) instead of restoring a snapshot. A count that cannot be
  read, or a snapshot of a database with collections that fails, still
  fails the restore before any change;
- minecraft-java logs "World <name> not present: nothing to snapshot (fresh
  install, or a world this server does not have yet); runtime directories
  and config snapshotted" and goes on (the target is the archive's world, so
  this also covers restoring a world under a new name next to a live one); a
  restore that fails later removes the restored world and puts the
  snapshotted runtime directories and config back, then starts the server
  as the rollback with a world does. Any rollback now also removes the
  runtime directories and optional server files (`mods`, `ops.json`, ...)
  that did not exist before the restore (`absent.json` in the snapshot). A
  world target that exists but is no directory still fails before any
  change.

The Minecraft Java restore holds the server directory lock from before the
download through replacement, any rollback and restart. It validates and extracts the archive (including
`config/server.properties`) before stopping the server. The runner always runs
`systemctl stop`, which also waits for a stopping unit and cancels a pending
automatic restart. Only a unit systemd reports as not installed and inactive
(`LoadState=not-found`, `ActiveState=inactive`) counts as stopped when the stop fails; the archive can bring it.
Any other stop failure aborts before the safety copy. A failure before any file is replaced restarts the server only
if it was active.
Downtime includes the time to copy the world, runtime directories
and configuration. If the copy fails, the runner restarts a previously active
server before returning the error. Reserve space on the encrypted work mount
for the download, extracted archive and the complete local safety copy, plus
any copies retained from earlier runs.

If rollback fails, or automatic rollback is disabled and the restore fails
after it starts replacing files, the failure result names a private `minecraft_recovery_*`
directory under the configured work directory. Whenever files were replaced
without a confirmed restore or rollback (also without a safety snapshot), the
runner leaves the service stopped (also when a start succeeded but its port or RCON check
failed). An interrupted run that had started replacing files keeps that
directory as well and tries to stop the server (best effort; a failed stop and
the retained directory are printed on stderr). Download and extraction files are cleaned separately. As root, stop the service before manual recovery, use
`world/`, `config/`, `system/` and `absent.json` to restore the prior state,
then start and verify the server. Remove the retained directory after verifying
recovery. Stale-run pruning leaves these directories alone, including any
partial copy left by an interrupted process.

### Class B: the playbook's own target, credential and Nyxmon steps

The same-host root runners of class B (mail-db-backup, postfixadmin-backup,
graphyard-backup, vaultwarden-backup) are the same registration with the playbook's own steps
(all optional fields):

- `template_markers`: texts the vendored template must contain (the
  markers checked by the former playbooks);
- `credential_files` (`CredentialFile`): a file the former playbook wrote with
  `copy: content:` from a secret. `template` is the task's content text
  unchanged, `variables` the names it reads that hold no secret, `secrets`
  the names whose values `install_registration(..., credentials=...)`
  passes. The directory is made with the configured owner and mode (root
  `0700`), the file is written with `ops.secret_file` (root `0600`), after
  the object-store access as the former playbook wrote it. `render.render_text`
  renders it as Ansible rendered a module argument (the final newline kept,
  `to_json` with ASCII escapes);
- `target` (`RunnerTarget`, see below): after the runner, through
  `upsert_runner_target`, or `token_and_target` with
  `install_registration(..., token_user=...)` when it has a `ServiceToken`;
- `nyxmon` (`nyxmon.NyxmonScript`): last, graphyard's or vaultwarden's own
  Nyxmon check script (below).

A target with a token but no `token_user`, and credentials that are not
exactly the files' secrets, refuse while planning.

The kept scripts are the playbooks' texts with their Jinja values read from
`VALUES[...]` (the variable without the runner's prefix) and the issued
token from `SERVICE_TOKEN`; nothing else differs, and ops-control's
`tests/test_pyinfra_echoport_runners_classb.py` (vaultwarden's:
`tests/test_pyinfra_echoport_runners_vaultwarden.py`) compares them byte for
byte:

| `files/targets/` | Playbooks |
|---|---|
| `service_owned.py` | register-mail-db-backup, register-django-chat-staging-db-backup and register-ggs-lennestrasse-staging-db-backup (the same text) |
| `postfixadmin.py` | register-postfixadmin-backup (converges an existing row only) |
| `graphyard.py` | register-graphyard-backup (no reactivation guard) |
| `mastodon_production_db.py` | register-mastodon-production-db-backup (saves only when a field differs) |
| `marina_production.py` | register-marina-production-backup (saves only when a field differs; database path, files and owner) |
| `gotosocial.py` | register-gotosocial-backup (refuses a schedule that is not plain daily or within 10 minutes of another active daily target, and a row wired to another FastDeploy service) |
| `vaultwarden.py` | register-vaultwarden-backup: its converge task, then its token task under `if SERVICE_TOKEN:` (refuses an Echoport without `schedule_required` and a paused or disabled target; saves only when a field differs; `declaration_state: retired` disables the target and clears its schedule and token; `RunnerTarget` refuses a token with a declaration other than `present`) |

`target.target_script(name)` and `target.target_scripts()` read them.

## Playbook Nyxmon scripts (`nyxmon`)

graphyard's and vaultwarden's register playbooks upsert their Nyxmon backup
freshness check with a script of their own (`python3 -` as the `nyxmon`
user, the database and service name in the environment). They differ from
`nyxmon_site_checks` and `_nyxmon_json_metrics`: graphyard's re-enables a
disabled check only when another field differs; vaultwarden's checks
Nyxmon's columns first, refuses a disabled check while the target is present
(`ALLOW_REENABLE` lifts that) and disables it for `DECLARATION_STATE=retired`.
They are kept as `files/nyxmon/graphyard.py` and `files/nyxmon/vaultwarden.py`
and `files/runner_nyxmon.py` runs them with `python3 -I`:

- while planning, the playbook's `stat` of the database: without it nothing
  is planned and the deploy logs that it skips the step, as graphyard's
  former playbook did; with `require_database` (Vaultwarden's former playbook asserted the
  database) the deploy stops before any write;
- **check**: the script runs with `sqlite3.connect` opening the database read
  only; `unchanged` when it ends with `changed=false`, `pending` when it
  would write, `refused: <reason>` when it fails otherwise (the deploy then
  stops before any write);
- **apply**: only when the check did not say `unchanged`; the script runs as
  the former playbook ran it, then the check must say `unchanged`.

The script and its values (the check data, which may carry a monitor login
under a harmless name) travel on stdin, never in argv; only the playbook's
environment (database path, service name and `extra_environment`,
vaultwarden's `DECLARATION_STATE` and `ALLOW_REENABLE`) is in argv;
`extra_environment` refuses names that look like a secret or shadow the
others, and values with a newline. `NyxmonScript` also
refuses top-level value names that look like a secret. The read-only check replaces
`sqlite3.connect`, so `NyxmonScript` requires a script that opens its
database with `sqlite3.connect(...)`.

## Deploy-user runners (`registration`)

`DeployRunnerRegistration` is one register playbook of classes A2 (the
remote runners homepage-staging, python-podcast-staging, marina-staging,
homepage-production-db and python-podcast-production-db, which reach their
hosts over SSH as the deploy user) and A3 (homepage-media and
python-podcast-media, rclone from S3 to the backup store). The runner runs as
the deploy user: its sudoers file has the `fastdeploy -> deploy` line only.
`tasks` is the playbook's order of its parts, each exactly once:

| Task | Playbook | Port |
|---|---|---|
| `ssh_key` | `/home/deploy/.ssh` (`deploy 0700`), `id_ed25519` (`0600`, `no_log`) and `id_ed25519.pub` (`0644`) from `deploy_ssh_keys.yml` | `files.directory` and `ops.secret_file` with the secret as it is (`copy` adds nothing) |
| `known_hosts` | `deploy_known_host_ed25519.yml` per name, then "Ensure known_hosts ownership" (`deploy:deploy 0644`) | `access.known_hosts_entries`, then `files.file` |
| `mc` | "Ensure mc is installed" | `_echoport.mc.install_mc`: the pinned client, no change when its sha256 matches |
| `packages` | `ansible.builtin.package` | `apt.packages`, no cache update |
| `access` | `backup_minio_account.yml` | `access.minio_access`: the deploy user's alias of the scoped RustFS account; a media runner (`os_user` `none`) gets nothing here (the RustFS deploy owns its account) |
| `work_dir` | `backup_work_dir.yml` | `access.work_dir` |
| `credentials` | the media credentials directory (`root:deploy 0750`) and file (`root:deploy 0640`, `no_log`) | `files.directory` and `ops.secret_file`; the content is the playbook's `copy` content (`media_credentials`: four `to_json` values, the block's final newline); the directory must not be `/` or a top-level one |
| `runner` | `fastdeploy_runner` | `install_runner` |

`register_deploy_runner(cfg, secret_key=..., ssh_key=..., source=...)` takes
the target's account secret, the deploy key pair (`DeployKey`) exactly when
the former playbook installed it, and a media runner's source (`MediaSource`: the
bucket, which becomes the template's `<prefix>_source_bucket`, and the S3
credentials); a missing or extra one refuses. The config refuses what the
playbooks refuse or never do: a template that is no vendored runner or lacks
`_work_dir.py.j2`, a media template without `--no-check-dest` (their
"Require a media runner that works with a scoped MinIO account"), a `run_as`
rule, an access or work dir of another user, a target without its scoped
account, known hosts in another file, and template variables that
differ from what the registration provisions (`echoport_backup_*` as for A1,
and every `*_work_dir`, `*_work_mount`, `*_credentials_file`, `*_minio_url`
and `*_default_bucket`). A variable the registration leaves out is checked
with the template's `| default(...)`, which is what the runner then gets; one
without a default refuses. The source bucket variable must be one the template
reads, and the source bucket must be an S3 bucket name (the template writes it
into a Python string unescaped). Every refusal comes while
planning, before any write; the playbooks fail at their task instead, after
the earlier tasks wrote. On a converged host the plan has no mutating
operation. No Echoport row is
written: the rows stay managed by hand.

Class B part 2 (django-chat-staging-db, ggs-lennestrasse-staging-db,
mastodon-production-db, marina-production, gotosocial) are deploy-user
runners whose former playbooks wrote their Echoport targets. Their registration has
these fields as well:

- `target` (task `target`, after `runner` in each playbook's order): the
  playbook's own target script as for the same-host class B runners, with
  `register_deploy_runner(..., token_user=...)` for the token step;
- `ssh_key_public` false (django-chat, ggs-lennestrasse and mastodon; the
  other two install no key): those playbooks installed the private key only
  (`DeployKey(private=...)`, no `id_ed25519.pub`);
- `template_markers`: as for `RunnerRegistration`;
- `min_pg_restore_major` (task `pg_restore`, mastodon): the playbook's
  "Require a pg_restore that reads production's dumps", a read-only step
  after the packages (as the former playbook read the version after installing
  `postgresql-client`), failing when `pg_restore --version`'s PostgreSQL
  major is lower; a pg_restore that is already installed and too old
  refuses while planning when the packages are already installed (the
  package step cannot change it then), so a dry run shows it.

These two steps are the exceptions to "every refusal comes while planning"
and "no Echoport row is written" above: the pg_restore check runs after the
packages, and the target step writes the row as the former playbook did (only
when its check is not `unchanged`). gotosocial's, django-chat's and
ggs-lennestrasse's scripts saved on every run in the former playbook; the port saves
only when a field differs.

A target with a token but no `token_user`, or a public key given where the
former playbook installed none, refuses while planning; so does a target whose bucket
is not the access's. The config refuses a `pg_restore` task before
`packages` and a `target` task before `runner` (the playbooks' order).

heis-production and villakunterbunt-staging are class B deploy-user runners
whose templates predate the work dir on the external disk (no
`_work_dir.py.j2`). Their playbooks wrote the runner into FastDeploy's
services root (`services/<service>/backup.py`, `"deploy_script":
"backup.py"`, a sudoers rule for that path); the port installs it as every
other runner (`install_runner`: the libexec layout, then the old copy is
removed). Their registration has, in place of `work_dir`:

- `temp_dir` (task `temp_dir`, `TempDir`): the playbooks' temp dir
  (`/tmp/<service>`, `deploy:deploy 0755`), which the template reads as
  `echoport_backup_temp_dir` and uses when it exists (the system temp dir
  otherwise). A template that includes `_work_dir.py.j2` gets no temp dir.

Both write their target with the kept `remote_sqlite_site` script (the two
playbooks' scripts differ only in their values; it reactivates a paused
target and clears `service_name` and `restore_owner`, as they do).
heis-production also has

- `token_rotation` (task `token_rotation`, after `target`,
  `rotation.TokenRotation`): the playbook's monthly rotation of the
  target's token. `files/token_rotation/heis_production_backup/` keeps the
  playbook's three `copy` contents unchanged: the helper
  (`/usr/local/sbin/rotate-heis-production-backup-token`, root `0700`,
  written with `ops.secret_file` because it names the FastDeploy token
  user, the deploy's `token_user`), the oneshot service and the monthly
  timer (`root:root 0644`). systemd is reloaded only when a unit changed
  (the former playbook reloaded on every run); the timer is enabled and started.

### Cleanup beside a runner (`cleanup`)

The account of a runner cannot delete, and Echoport's retention deletes only successful backups by their date. What else has to go is the work of
the task `cleanup` (after `runner`), today only for [cast_tenants](cast_tenants.md#what-leaves-the-backups). `CleanupTimer`:

| Field | |
|---|---|
| `unit` | name of the service and the timer |
| `user`, `home`, `alias` | who runs it, with whose `mc` configuration: Echoport's user and the alias of its retention, which may delete in the bucket. Never root. The task creates no account and gives no right |
| `keep_days` | the same as `target_retention_days`, else the registration refuses |
| `at` | time of day, after Echoport's own cleanup |
| `watch` | other targets in which old backups are reported, never deleted |

It installs `cleanup.py`, `cleanup.json` and `lock` beside `backup.py`. The lock file comes before the runner, which takes it for every backup (variable
`<prefix>_lock_file`; it has to be this file). It is root's and readable for everybody, because the two run as different users.

### Staging restore scrub

The homepage and python-podcast production-DB runners restore production
into staging every night. With `<prefix>_restore_scrub_unit` set
(`homepage_prod_db_backup_restore_scrub_unit`,
`pp_prod_db_backup_restore_scrub_unit`; the django_site
[restore scrub](django_site.md#restore-scrub) unit on the restore host) the
restore runs `systemctl start <unit>` after the
[switch](#putting-a-restored-postgresql-database-in-place-_postgres_switchpyj2)
(and the opted-in private media) and before it starts the site again: step
`scrub_restored_data`. The unit also migrates the copy to the site's code, so
this step covers a failed migration, too. A failure fails the restore: the old database
goes back and the site starts on it (step `rollback`). The site's units also
require the scrub unit, so every start (this one, a reboot, a deploy, a
manual retry) scrubs and migrates first and stays down while that fails. The
destination's command guard must list the unit in its policy `units`. Empty
(the default): no explicit scrub step; the `Requires=` on the site's units
still applies when the site has `restore_scrub`. Coverage:
`tests/test_echoport_runner_restore_scrub.py`.

## Restore into a scratch destination (`_restore_scratch.py.j2`)

The vendored include `_restore_scratch.py.j2` (ops-library `echoport_backup`,
README "Restore into a scratch destination") gives `marina_staging_backup.py.j2`
(vendored) and the villakunterbunt fork the action
`ECHOPORT_ACTION=restore-scratch` (Echoport `manage.py restore <target> <run>
--destination scratch [--keep-scratch]`). It restores the archive into
`<root>/.restore-scratch-<UTC stamp>-<restore id>` next to the live data, with
the restore scratch key only (`-F <prefix>_scratch_ssh_config`,
`IdentityFile=<prefix>_scratch_ssh_key`, no agent, no connection sharing;
defaults `/home/deploy/.ssh/restore-scratch.config` and
`/home/deploy/.ssh/id_ed25519_restore_scratch`, which ops-control's
`just pin-deploy-backup-key` installs), after the guard has answered
`echoport-guard-mode` with `restore-scratch`. No `systemctl`, no live path, no
`--delete`. It downloads the whole scratch dir back, compares it with the
archive (every entry's path, type, size, SHA-256, link target; the database's
SHA-256; `PRAGMA integrity_check`) and removes it again (`rm -rf --` through the
guard) unless kept. Both runners' backups report `"capabilities":
["restore-scratch"]`; the villakunterbunt fork dispatches the action before it
parses the (then poisoned) service names. The live restore is unchanged.

The registrations need no new variables: the defaults name the scratch files.
`tests/test_echoport_runner_restore_scratch.py` drives the villakunterbunt
fork through the vendored guard's `--restore-scratch` mode on a temporary root
(live files byte for byte unchanged, every command inside the scratch dir, the
scratch dir gone); the archived ops-library test `tests/test_echoport_restore_scratch.py` covered
the same for the marina template.

## Playbook target scripts (`target`)

Several former register playbooks upserted their Echoport targets with a script of
their own, which differs from the shared upsert (`services._echoport`) in
scope, owned fields, save behaviour and refusals. A port keeps that script
(its values from `VALUES`, a newly issued token from `SERVICE_TOKEN`) in a
`RunnerTarget`; `files/runner_target.py` runs it inside Echoport's
`manage.py shell`:

- **check**: the script runs in a transaction that is always rolled back, so
  nothing it writes stays (its saves still run Echoport's validation). The
  rows of every model it writes to are read before its first write and again
  after the script. The answer is `unchanged` when they are the same apart
  from `auto_now` fields such as `updated_at` and no token is due, `pending`
  otherwise, and `refused: <reason>` when the script raises (for example
  "Refusing implicit reactivation") or exits with a status other than 0;
- **apply**: when a token is due and none arrives on stdin it answers
  `need-token` and runs nothing; otherwise it runs the script as the
  former playbook did.

`upsert_runner_target` (no token) and `token_and_target` (with a
`ServiceToken`, the inputs of `common/fastdeploy_service_token.yml`) run the
check while planning: a refusal stops the deploy before any write and
`unchanged` adds no operation. Otherwise the script runs once, after
`issueservicetoken` when a token is due (only then; the token goes through a
pipe on the host, the FastDeploy user name on stdin, and it must be exactly
one JWT line), and the check runs again and must say `unchanged` (without
`force_rotate`, which a forced rotation has just satisfied). A token is due when the first existing target
has none, or one that is undecodable, scoped to another service, without
`jti`, without expiry or inside the renewal window, or when `force_rotate` is
set (the decision of the shared upsert and of ops-control's
`files/fastdeploy/echoport_service_token_status.py`).

A check that fails instead of answering (Echoport broken, a migration
missing) follows the probe convention: the apply runs and refuses the way the
script does; a due token is then issued before the script runs, as the
former playbook issued it before its upsert. Only
ORM writes are watched; a script that writes through `connection.cursor()`
is not supported.

Where a former playbook's script saved on every run, the port saves only when a
field differs: a converged row keeps its `updated_at` and skips Echoport's
`full_clean` on that run. The script and its values reach the host in
`manage.py shell -c`'s argument, so `RunnerTarget` refuses value names that
look like a secret.

## The Daybook operations backup bridge (`daybook_operations`)

ops-library's `daybook_operations_api_backup` role (`tasks_from:
register_echoport`) registered a fixed-source bridge, not a
`fastdeploy_runner` script. `DaybookOperationsBackup` holds the role
variables ops-control's former playbook passed (with the target's `MinioAccess`)
and copies the role's asserts (fixed runner and policy paths, the access
must be the target's, renewal window below the token lifetime).
`install_daybook_operations_backup` (`register_daybook_operations_backup`
as a deploy) runs, in the role's order after the playbook's
`backup_minio_account.yml` (`access.minio_access`):

- `/usr/local/libexec` (`0755`), the upload dir (`0700`) and FastDeploy's
  service dir (`0755`), all `root:root`;
- the bridge `/usr/local/libexec/daybook-operations-backup` (`root:root
  0755`): `files/daybook_operations/echoport_runner.py`, the role's file
  byte for byte (its own limit and up to three attempts for the upload and
  the verify download, see the role's README);
- the policy `/etc/daybook-operations-backup.json` (`0600`) and
  `config.json` (`0644`) as `to_nice_json` writes them through `copy:
  content:` (no final newline);
- the sudoers rule (`fastdeploy` to `deploy` and `deploy` to `root`, only
  `--config *`), validated with `visudo` first;
- FastDeploy's `service` row, with the role's query, only when the stored
  data differs (read while planning). It follows the former role's behavior and does not run
  `syncservices`;
- the token and the Echoport target with the role's script
  (`files/targets/daybook_operations.py`, `token_and_target`). A new target
  gets `schedule` and status `active`; an existing one keeps its schedule
  and status unless `update_schedule` is set. The token user reaches
  `issueservicetoken` on stdin (the role passed it in argv).

`registered_schedule` reads, while planning, the schedule the target will
have after the run (the role's `daybook_operations_api_backup_registered_schedule`);
ops-control upserts its Nyxmon checks with it.
`tests/test_echoport_runner_daybook_operations.py` compares the files with
what the role wrote on macmini (2026-11-10), plans no mutating operation on
that host, and runs the target script against the stand-in model.

## The generic runner (`generic`)

Every path in a target's `ECHOPORT_BACKUP_FILES` is required. If a source
is missing, cannot be copied or is a symlink itself (which no restore puts
back), the backup step fails before packing or uploading. Within registered directories, links
outside the allowed roots are still skipped. Before re-registering the
runner, check each target's path list against its backup contract.

The former register playbook ran the `echoport_backup` role and then its
account include once per target. To update the generic runner in ops-control,
review `just pyinfra-check echoport_backup_runner`, then run
`just deploy-one echoport_backup_runner`. The runner picks
the `mc` alias by the first segment of the object key
(`MINIO_PREFIX_ALIASES`), so each target has its own scoped account on
RustFS and root alias. `GenericRunnerRegistration` holds the role's
`fastdeploy_runner` settings (`backup.py.j2`, run as root, sudoers file
`/etc/sudoers.d/echoport_backup`), one `MinioAccess` per target in the
playbook's loop order, and the template variables. It refuses a prefix alias
map that is not exactly the targets and their aliases in that order, a target
without its scoped account, and an `mc` path or bucket other than the
accesses'. `install_generic_registration` (`register_generic_runner` as a
deploy) runs, in the playbook's order:

- the role's `sqlite3` package (no cache update);
- the role's pinned `mc` (`_echoport.mc.install_mc`): kept when its sha256
  is the pinned one, else downloaded and verified before it replaces the file
  (`root:root 0755`, as `get_url` with the checksum);
- the runner (`install_runner`);
- per target, `access.minio_access`: root's alias and the proof of the
  target's RustFS account through it;
- beyond the playbook, per name in `scratch_targets` (each one of the
  runner's targets, default none), `_echoport.enable_scratch_restore`: sets
  `scratch_restore_enabled` on that Echoport target (`files/echoport_scratch_flag.py`,
  probe then apply as the echoport user). It refuses a target that is missing,
  served by another runner, without `db_path` or with `backup_files`, and an
  Echoport without the field; it never clears the flag (clear it in the Echoport admin before
  rolling the runner back).

Two differences from the playbook: a host without `mc` reads every alias as
missing while planning (the pinned client is installed before the aliases);
and the retired shared alias is looked up and removed once, with the first
target, not once per target. The role's own `minio_alias` include is not
ported: the former playbook passed it no credentials, so it never ran.
`tests/test_echoport_runner_generic.py` checks the rendered script against the
current sixteen-target fixture. It compares `config.json` and the sudoers
rule with the files recorded on macmini and checks that registering an
up-to-date host again plans no changes.

## Golden tests

- `tests/test_echoport_runner_golden.py`: every runner script of the 28
  former register playbooks that used these templates (plus one synthetic variant
  and the generic runner as it is rendered for macmini's sixteen targets,
  `echoport-backup-macmini`), rendered from
  `tests/fixtures/echoport_runner/inputs.json`, has the sha256 recorded in
  `tests/golden/echoport_runner/runner-sha256.json` (the scripts as hosts
  have them: first recorded from the retired role's output, re-recorded on
  2026-11-16 when their comments stopped naming Ansible), and `config.json` and the
  sudoers rule equal the recorded files for three settings. An intended
  change re-records them (`OPS_DEPLOY_UPDATE_GOLDEN=1`, see
  [Testing](../concepts/testing.md)).
- `tests/test_echoport_runner_registration.py`: the seven A1 runners render
  through `RunnerRegistration` to the same sha256 (homeassistant with the
  fixtures' address), a host the playbook left plans no mutating operation
  (homeassistant's address read from the fake host's route), and the runner
  the deploy uploads carries the host's address or the fallback.
- `tests/test_echoport_runner_deploy_registration.py`: the seven A2 and A3
  runners render through `DeployRunnerRegistration` to the same sha256 (the
  media source bucket from the fixtures' secret), a host the playbook left
  plans no mutating operation,
  the parts run in each playbook's order, two known hosts end as two
  `known_hosts` tasks leave the file (checked against the real `ssh-keygen`),
  and the credentials file is the playbooks' `copy` content.
- `tests/test_echoport_runner_temp_dir.py`: heis-production and
  villakunterbunt-staging render to the same sha256, a host the port left
  plans no mutating operation, the old copy in the services root is removed
  and the parts run in the playbooks' order, and heis's rotation helper is
  the playbook's `copy` content (`quote`, `to_json`) with systemd reloaded
  only when a unit changed.
- `tests/test_echoport_runner_unifi_minecraft.py`: unifi's login file and
  its mongodump check (run against a stand-in `mongodump` to show the
  password reaches only its stdin), minecraft's mcrcon refusal.
- `tests/test_echoport_runner_fresh_install.py`: the two runners' restores
  onto a fresh install, rendered from the fixtures and run with the host's
  commands replaced.
