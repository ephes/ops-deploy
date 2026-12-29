# Paperless deployment and recovery

## Paperless-ngx 3.6.2 upgrade (from 3.6.1)

Source review (2026-12-18): official release
[3.6.2](https://github.com/paperless-ngx/paperless-ngx/releases/tag/v3.6.2),
compared with the released 3.6.1 source and lock file. A bug-fix release.

The official `paperless-ngx-v3.6.2.tar.xz` SHA-256 is
`3a78744c5a2ac3480bb72963a40528ae340a5792aadd6b5b12f7f6648b81942a`
(downloaded release asset hashed locally, equal to the GitHub release asset
`digest`).

- **Database:** no new migration.
- **Search:** the search schema module, tantivy and whoosh-compat are
  unchanged (schema version 5, same fingerprint,
  `tests/fixtures/paperless/index-schema-3.6.2.json`). The release change is
  still a rebuild trigger of the deploy's index step, so the first 3.6.2
  deploy rebuilds the index once (stop, reindex, resume), which also stores
  3.6.2's page count of each document's latest version.
- **Settings and runtime:** `uv.lock` and `pyproject.toml` differ only in the
  project version; environment template, Python 3.14 and the psycopg
  versions stay.
- **Rollback to 3.6.1:** pin the previous ops-deploy revision (the 3.6.1
  contract) and deploy it; no database restore is needed, since no migration
  ran.

## Paperless-ngx 3.6.1 upgrade (from 3.5.1)

Source review (2026-12-15): official releases
[3.6.0](https://github.com/paperless-ngx/paperless-ngx/releases/tag/v3.6.0) and
[3.6.1](https://github.com/paperless-ngx/paperless-ngx/releases/tag/v3.6.1),
compared with the released 3.5.1 source and lock file.

The official `paperless-ngx-v3.6.1.tar.xz` SHA-256 is
`df4e292a3cbaf0fea77675f9172dea2f6534f74efa00baf180aea1bf4280327b`
(downloaded release asset hashed locally, equal to the GitHub release asset
`digest`).

- **Database:** one new migration, `documents.0031_ocrtemplate_ocrtemplatezone`
  (OCR templates; it only creates new tables). The existing `migrate` stage
  runs it with all units stopped, as since 3.5.1. Going back to 3.5.1 needs
  the database backup taken before the upgrade.
- **Search:** tantivy 0.27.0 (was 0.26.2) brings a new English stemmer, so
  upstream raised the index schema version to 5; the field descriptors, and
  with them the schema fingerprint, are unchanged
  (the 3.6.1 fixture, renamed for 3.6.2 since). The search-language
  mapping is identical. The version change makes the deploy's index check
  rebuild the index once (stop, reindex, resume).
- **Settings:** the environment template needs no change. 3.6.0 adds the
  optional `PAPERLESS_COOKIE_SECURE` and signs Redis cache entries.
- **Runtime:** psycopg/psycopg-c 3.3.8 (was 3.3.4), psycopg-pool 3.3.3
  unchanged; Django 5.2.20 in the lock (security
  release). The former final `fido2==1.1.3` install is gone: 3.6.1 requires
  `cryptography>=50`, fido2 1.1.3 allows only `cryptography<45`, so it
  downgraded cryptography, and `uv pip check` then requested the installs, a
  reindex and a restart on every deploy. fido2 now follows from django-allauth
  (`fido2>=1.1.2,<3`, resolved to 2.x), whose passkey code supports 2.x. The
  next deploy repairs a venv left in that state. Python 3.14 and uv 0.13.15
  remain suitable.
- **Rollback to 3.5.1:** as described for 3.5.1 below: restore the
  pre-upgrade archive with the units stopped (`use_importer=False`,
  `start_services=()`, `verify_http=False`), then pin the previous ops-deploy
  revision (the 3.5.1 contract) and deploy it.

For an upgrade in ops-control, take and verify a backup before reviewing the
deployment plan and applying it:

```bash
just backup paperless
just pyinfra-check paperless macmini
just deploy-one paperless macmini
```

## Paperless-ngx 3.5.1 upgrade (from 3.4.2, historical)

Source review (2026-11-23): official releases
[3.5.0](https://github.com/paperless-ngx/paperless-ngx/releases/tag/v3.5.0) and
[3.5.1](https://github.com/paperless-ngx/paperless-ngx/releases/tag/v3.5.1),
compared with the released 3.4.2 source and lock file.

The official `paperless-ngx-v3.5.1.tar.xz` SHA-256 is
`51fcc4e9ca436c46b3253fa84e90a5392625213ce09ce301cbcded679f2009cb`
(downloaded release asset hashed locally, equal to the GitHub release asset
`digest`; the same check reproduces the pinned 3.4.2 digest).

- **Database:** three new `documents` migrations, run by the existing
  `manage.py migrate` stage: `0028_replace_tag_tree_fields` drops the 13
  derived `tn_*` columns of `django-treenode` (tags become an adjacency list
  on the kept parent field; `django-treenode` leaves the dependencies),
  `0029_alter_workflowrun_type_alter_workflowtrigger_type` (new manual
  workflow trigger choice) and `0030_note_format` (`format` field, default
  `plain`). 0028 is not reversible by running 3.4.2 again: going back needs
  the database backup taken before the upgrade. No other app has a new
  migration; PostgreSQL stays at its version.
- **Search:** `src/documents/search` is byte-identical to 3.4.2, so schema
  version 4 and the schema fingerprint stay
  (`tests/fixtures/paperless/index-schema-3.5.1.json`); whoosh-compat 0.3.0
  and tantivy 0.26.2 are locked as before. The release change still triggers
  the deploy's index check and rebuild as for every release change.
- **Settings:** the environment template needs no change. 3.5 reads the same
  `PAPERLESS_*` names plus the optional `PAPERLESS_SESSION_CLEANUP_TASK_CRON`
  (new automatic session clearing). The changed `ALLOWED_HOSTS` default
  (only the `PAPERLESS_URL` host and `localhost` when `PAPERLESS_URL` is set
  and `PAPERLESS_ALLOWED_HOSTS` is not) does not apply: the template sets
  `PAPERLESS_ALLOWED_HOSTS` to the domain, `localhost` and `127.0.0.1`.
- **Runtime:** psycopg/psycopg-c 3.3.4 and psycopg-pool 3.3.3 unchanged;
  Django 5.2.18 in the lock. django-allauth
  65.21.1 still requires `fido2>=1.1.2,<3`, so the final `fido2==1.1.3`
  install stays valid. Python 3.14 and uv 0.13.15 remain suitable.
- Bulk edit and metadata operations now run asynchronously through Celery
  (`documents.bulk_operations`), which the existing worker unit runs.
- **OIDC/social login:** `PAPERLESS_SOCIAL_ACCOUNT_MFA_TRUSTED_AMR` now
  defaults to `mfa` (3.5.0 "Fix default MFA trusted AMR setting"; in 3.4.2
  the `"mfa"` literal landed in the separator argument, so no value was
  trusted). A provider that sends `amr=mfa` then skips Paperless's own second
  factor. The template sets no social-login settings; a deployment that adds
  OIDC should check this default against its sign-in policy.
- **Running processes:** a release change stops the Paperless units right
  after the release switch, before packages change under them ("Stop
  Paperless units for the release change"). Independently, every `migrate`
  run is one command `<stop> && manage.py migrate`: it stops every loaded
  Paperless unit (from systemd's `LoadState`/`ActiveState`; only a
  `not-found` and `inactive` unit is skipped) and migrates only when each one
  reports `inactive` or `failed`, so neither an interrupted earlier run nor
  ignored errors let migrations run beside live processes. The rollout then
  restarts all four (a release change or a migration is a restart trigger).
  Without this the 3.4.2 web and Celery processes would run against a schema
  whose tag columns 0028 has dropped.
- **Rollback to 3.4.2:** this module accepts only the 3.5.1 contract, and the
  3.4.2 runtime cannot start (or reindex) on the migrated schema, nor 3.5.1 on
  the 3.4.2 one. Order: check that the pre-upgrade archive exists and
  completed; stop the four units; restore that archive with
  `deploy_paperless_restore` with `archive` set to that file (not `latest`),
  `use_importer=False` (the SQL dump and raw data, not the exporter, so the
  database is exactly the 3.4.2 one), `start_services=()` and
  `verify_http=False` (database, data and
  media; the restore does not touch the code); then pin the previous
  ops-deploy revision (the 3.4.2 contract) with the 3.4.2 release and deploy
  it. That deploy finds no pending migration, reindexes on the matching
  schema and starts the units.

For an upgrade in ops-control, take and verify a backup before reviewing the
deployment plan and applying it:

```bash
just backup paperless
just pyinfra-check paperless macmini
just deploy-one paperless macmini
```

## Paperless-ngx 3.4.2 upgrade (from 3.2.1, historical)

Source review: official releases [3.3.0](https://github.com/paperless-ngx/paperless-ngx/releases/tag/v3.3.0),
[3.3.1](https://github.com/paperless-ngx/paperless-ngx/releases/tag/v3.3.1),
[3.3.2](https://github.com/paperless-ngx/paperless-ngx/releases/tag/v3.3.2),
[3.3.3](https://github.com/paperless-ngx/paperless-ngx/releases/tag/v3.3.3),
[3.3.4](https://github.com/paperless-ngx/paperless-ngx/releases/tag/v3.3.4),
[3.4.0](https://github.com/paperless-ngx/paperless-ngx/releases/tag/v3.4.0),
[3.4.1](https://github.com/paperless-ngx/paperless-ngx/releases/tag/v3.4.1) and
[3.4.2](https://github.com/paperless-ngx/paperless-ngx/releases/tag/v3.4.2),
plus the released source and dependency metadata. No host qualification or deployment
has been performed for this upgrade.

The official `paperless-ngx-v3.4.2.tar.xz` SHA-256 is
`599be82cd8fc184436b757f9b193101fb71a90bf0facf5695dcda43152fffc85`.
It was verified by downloading the release asset and hashing its bytes against
GitHub's release asset `digest` (release API `/repos/paperless-ngx/paperless-ngx/releases/tags/v3.4.2`).

- **Database:** run the existing `manage.py migrate` stage. New application
  migrations since 3.2.1 are `paperless.0017_applicationconfiguration_llm_embedding_api_key`
  (nullable embedding key), `paperless.0018_applicationconfiguration_barcode_store_values`
  (nullable barcode storage toggle) and `documents.0027_documentbarcode`
  (barcode table with document foreign key, page, value and format). There is no
  database-engine version increase; the deployment keeps PostgreSQL 17.
- **Search:** schema version changes from 2 to 4, adding stored barcode JSON and
  indexing only live root documents with effective version content. Rebuild the
  index after migration with all four Paperless units stopped. The typed deploy
  counts only `deleted_at IS NULL AND root_document_id IS NULL`, validates the
  new schema fingerprint, and retries indexes carrying `.rebuilding`. The
  former Ansible role rebuilt unconditionally with those units paused.
  The new fingerprint was generated from unmodified released `_fields.py` and
  `_schema.py` with whoosh-compat 0.3.0 and Tantivy 0.26.0, without starting Django.
- **Runtime:** upstream still requires Python >=3.11; deployed Python 3.14 and
  uv 0.13.5 remain suitable. The release ships compiled UI assets, so the
  pyinfra deploy needs no Node/pnpm or frontend build. No new Node floor is
  declared by these release notes. Python dependencies change through the
  release's editable `[postgres]` install, including Django 5.2.18+, allauth
  65.20, guardian 3.5.2+, turbohtml replacing bleach, and psycopg-pool 3.3.3
  (psycopg and psycopg-c remain 3.3.4). The runtime probe follows that pool pin.
  3.3.4 includes dependency security fixes for certifi, Pillow and aiohttp;
  3.4.0 and 3.4.2 include further dependency security fixes.
- **System dependencies:** 3.4 switches PDF thumbnails to Poppler and drops
  ImageMagick. The pyinfra deploy retains `poppler-utils` and stops requesting
  `imagemagick`. Existing host packages stay installed. Ghostscript is
  still required for OCRmyPDF; keep it and the existing OCR dependencies.
- **Environment:** removed (without replacement aliases)
  `PAPERLESS_CONVERT_BINARY`, `PAPERLESS_CONVERT_MEMORY_LIMIT`,
  `PAPERLESS_CONVERT_TMPDIR`, `PAPERLESS_GS_BINARY`. Neither managed environment
  emits these. New optional variables are `PAPERLESS_AI_LLM_EMBEDDING_API_KEY`,
  `PAPERLESS_AI_LLM_EXTRA_PARAMS`, `PAPERLESS_CONSUMER_STORE_BARCODE_VALUES`,
  and `PAPERLESS_SOCIAL_ACCOUNT_MFA_TRUSTED_AMR`; none is needed by this install.
  Trusted OIDC `amr=mfa` can bypass local second-factor prompting in 3.4;
  review the trusted-AMR setting before enabling OIDC. JSON settings now validate
  expected types and invalid `PAPERLESS_URL` hostnames fail configuration.
- **Rollback:** take and verify a full database/media/config backup before the
  upgrade. To return to 3.2.1, restore its pre-upgrade
  database/media/config backup and matching code/dependencies, then rebuild the
  old search index. Do not merely point the symlink at old code after migration.

The pyinfra API for this upgrade selected the checksum-bound 3.4.2 release
and removed the obsolete ImageMagick environment settings.
Historical native qualification below applies to 3.2.1 and the 3.0.4-to-3.2.1
upgrade only. Neither it nor the original inventory adoption qualifies 3.4.2.

The typed configuration retains the eight original role templates, with the
removed ImageMagick settings deleted. `tests/golden/paperless` records their
renders (equal to the role's when recorded) for three cases: defaults,
authenticated Redis, and a custom service account/storage root. Bash parsing of the resulting
environment is also tested. These local checks do not qualify systemd, database,
scanner or application behavior on Linux. The runtime remains pinned to the
declared 3.4.2 release and Python 3.14.

Paperless's uv dependency pins uv 0.14.0 with its checksums through
`PaperlessUvConfig`; the independent shared `UvInstallConfig` default
selects the same release. Callers may supply that dependency's original version,
checksum, owner/group, update/force and deprecated compatibility-link settings.
Its install directory must match `PaperlessConfig.uv_install_dir`; the original
`uv_binary` setting selects every Paperless environment/package command. The
private adapter retains generic `uv_*` inventory names and the role-level
`paperless_uv_install_dir` precedence. Keeping both on one release avoids a downgrade of the shared
`/usr/local/bin/uv` (the first owned typed attempt demonstrated 0.13.5 to 0.13.4).

Prerequisite package admission reuses the existing installed-package/`Provides`
lookup, matching Ansible's treatment of virtual packages. An installed provider
avoids a redundant install; a genuinely missing package still queues installation.

Readiness retains the original final HTTP200 requirement. The release redirects
`/api/` to its schema UI; the Paperless-specific check admits only that one
same-origin `/api/schema/view/` destination and requires its actual final200.
Unexpected redirects, loops and failed final responses refuse. Each of ten
attempts has a ten-second deadline, with six seconds between attempts. It reads
no response body, supplies no credentials, and leaves the shared no-redirect
HTTP helper unchanged. The owned actual response was302 with `Location:
schema/view/`, resolving to `/api/schema/view/` and final200; inventory adoption
remains separate.

The approved search-index change replaces unconditional Ansible reindexing with
explicit release/package/migration/force triggers and bounded checks of index
metadata, schema/language sentinels and the live-document SQL count. The source
manager filters soft-deleted rows; 3.4.2 additionally indexes only root
documents. The count uses `deleted_at IS NULL AND root_document_id IS NULL`.
The earlier owned application/schema and soft-delete cases passed for 3.2.1;
3.4.2 root/version/deleted-row behavior has local SQL regression coverage only. The schema fingerprint
now matches the exact release field descriptors using its locked whoosh-compat
0.3.0 types in an isolated local source oracle. That oracle loads only the two
schema modules without the application/backend package initializer; it is not
full application or Linux native qualification. The metadata helper reads `meta.json` and `.index_settings.json`, each capped
at 1 MiB, and checks for the `.rebuilding` interrupted-rebuild marker, without opening the search backend
or reading document names, IDs or content. Invalid metadata requests repair;
unsafe/unreadable paths refuse rather than starting it.

Tantivy's segment counts subtract `deletes.num_deleted_docs` from `max_doc`.
Equal counts do not prove content freshness or segment-body integrity. The
integration also triggers on schema/language changes and retains the explicit
`force_reindex` option. Concurrent ingestion may produce a
count mismatch and additional reindexing. The prepared managed helper stops all
configured Paperless units and attempts to resume every previously running unit
after success or an ordinary failure. A stop, reindex or resume failure remains
nonzero. Local simulated command tests cover these failures and ordinary retry;
historical 3.2.1 owned systemd/application failure, prior-state resumption and
ordinary retry also passed. Abrupt
process or host loss cannot guarantee resumption. Application command output is
discarded to avoid logging document metadata. The helper retains the original
role's lack of a separate reindex timeout.

If the entire configured `data/index` directory is missing, the managed reindex
child creates only that leaf as the Paperless service user after stopping the
units. It pins existing ancestors with directory descriptors and refuses symbolic
links, non-directories or missing parents. Existing directories receive no
ownership, mode or timestamp write. It then executes the unchanged upstream
management command. This repairs a demonstrated upstream/original-role gap:
`wipe_index()` iterates a missing directory and fails before rebuilding. The
original role remains unchanged. The new owned case removes the entire index,
checks the exact old helper's failure, then requires normal typed recovery and a
strict healthy repeat. Both 3.2.1 qualification matrices passed that recovery;
the old helper's retained failure changes only its expected system-check root
timestamps and is never called a zero-mutation phase.

The prepared count command uses one fixed `COUNT(*)` with the release's
soft-delete and root-document predicates, a read-only PostgreSQL transaction
and a 30-second statement timeout. It returns only the aggregate and refuses query errors or
unexpected output. Historical 3.2.1 owned application schema/manager parity and soft-delete
convergence passed in both matrices. The changed 3.4.2 count is not host-qualified.

The former Ansible role rebuilt
on every deployment. Historical 3.2.1 application, OCR/SFTP and recovery qualification
passed; inventory adoption remains pending. No production document or index
contents were inspected.

## Deployment and recovery

`external_storage_root` is `0750`: other users of the host cannot reach the documents
below it. The scanner account writes to `consume` through its bind mount in the SFTP
chroot, which bypasses that directory; the chroot is therefore `root:<scanner_group> 0750`.
`consume` stays `0775`, because Paperless reads the files of the scanner account as "other".

All four units have `RequiresMountsFor=<external_storage_root>`: they start after the storage and
not without it. The scanner's bind mount is optional at boot (`nofail`). The directory under it
belongs to root (`0755`), so without the storage an upload fails at the scanner instead of staying
unseen on the system disk. The deploy looks at that directory, and corrects it, in a private mount
namespace; the mounted inbox is not touched. With `scanner_bind_mount_enabled: false` the inbox is a
plain directory of the scanner account, as before.

No restore replaces an installed unit, neither the Echoport runner nor `files/restore.sh`: an archive
from before 2026-12-29 has units without `RequiresMountsFor`. Only a missing unit comes from the
archive; deploy Paperless afterwards then.

Existing Python trust floors are checked before dependencies change. The
deployment reuses the uv, Redis and PostgreSQL implementations (PostgreSQL 17
by default; a caller passes the host's major in `PostgresInstallConfig`, which
`postgres_install` checks against the host's cluster), then installs
the role's prerequisite packages without upgrading installed versions. Callers
using shared Redis supply its independently declared password through
`shared_redis_password`; inequality refuses before any operation. Dependency
ports and authentication must match the application configuration.
If the declared database role needs its login/password repaired, Django probes
wait for that managed prerequisite instead of attempting authentication with
the old role state during planning.

The archive checksum and the versioned release are checked independently of the
historical install marker. A missing or broken Python 3.14 environment requests
repair. The packages follow the release's `uv.lock`, see [below](#python-packages).
Healthy environments
are neither recreated nor recursively chowned; only ownership mismatches in
the installed venv are changed. Ownership traversal pins ancestor and directory
descriptors so a renamed service-owned directory cannot redirect a root write.
Every ancestor of `site_root/.venv` must be a real directory, not a symlink;
for example, `/home -> /var/home` refuses ownership inspection rather than
being treated as a broken environment and recreated. This stricter path
admission differs from the original recursive ownership operation.
The OCR patch runs as the service user. No Python patch-version upgrade is requested.

A present interpreter, including uv's normal symlink, still passes the original
trust preflight before any dependency write. An existing unexecutable interpreter
therefore fails that preflight; it is not silently cleared to bypass the check.
Missing interpreters can enter the explicit environment recovery path.

Release extraction validates the exact archive in a private staging directory
before replacing a broken versioned release or legacy current directory. A
healthy current symlink remains untouched. The original OCR compatibility
replacement changes only its exact old program fragment; an upstream file
without that fragment is left unchanged. NLTK datasets retain their original
creates-only gates. Static assets inspect public installed program files,
preserve the original compiled-frontend precedence, and run collectstatic only
when those assets or their declared dependencies change. The frontend overlay
uses the original recursive remote-copy semantics: only its root has a fixed0755
mode; identical children retain their metadata, while changed/missing files use
source modes and missing subtrees preserve source metadata. Inspection does not
invent a recursive executable-bit requirement. These checks may update
access metadata and do not claim global zero I/O.

Migrations check actual pending schema work with `migrate --check --plan
--skip-checks`. Only that status command skips Django system checks: Paperless
system checks create and delete write-test files in data/media/consume roots.
Actual managed migrations retain every original system check. Administrator checks select only
the declared identities and flags. Existing password/email values are left
alone; strict missing-user failure can follow prior creation/promotions, as in
the original role. Management programs travel via protected stdin and application
output is suppressed. An explicit blocking stdin bootstrap avoids Django's
interactive-console race, and apply steps must emit their completion marker.
Owned old-command controls changed four roots' mtime/ctime; the corrected status
command kept all captured metadata exact. Healthy ordinary/fish/recovery repeats
also preserved entire captured state. This does not claim global zero I/O or
exclude natural effects outside the declared projection.

Scanner passwords use libcrypt comparison and protected chpasswd stdin only
when different; empty passwords remain unmanaged. A mounted SFTP inbox is not
chowned to scanner before restoring consume ownership. Bind identity and the
owned fstab entry are checked independently, with no healthy remount. A failed
mount after updating fstab is a real partial change. The recursive default ACL
check follows the original setfacl test/mask semantics and reads filesystem
metadata, not document bodies; it retains the original traversal latency limit.
SSH candidate syntax is validated before publication, then the combined global
configuration before a changed-file restart. Combined-validation failure may
therefore leave a published drop-in but never restarts SSH. The optional
Ghostscript AppArmor reload retains the original ignored-failure behavior; such
a failure is not evidence of a successful reload.

The scanner drop-in (`/etc/ssh/sshd_config.d/sftp-scanner.conf`) appends the
Brother scanner's full former algorithm lists (`+` lists, including the SHA-1
key exchanges, CBC ciphers, `hmac-md5` and `ssh-rsa`) to OpenSSH's defaults;
sshd drops entries its defaults already have. `KexAlgorithms`, `Ciphers`,
`MACs` and `HostKeyAlgorithms` are not allowed in a `Match` block, so they
apply to every login on the host. The client's order picks the algorithm, so
modern OpenSSH clients still get the post-quantum hybrid (sntrup761 on Ubuntu
24.04's OpenSSH 9.6; ML-KEM where both sides have 9.9 or later) and, for
ciphers that need a separate MAC, an ETM MAC. The scanner keeps every
algorithm it had as long as the host's OpenSSH still implements it, also
after an upgrade that drops some from the defaults (10.0 removed
finite-field Diffie-Hellman from sshd's); a build without one of them fails
the candidate's `sshd -t`. Before
2026-12-10 the drop-in replaced the lists, which removed the post-quantum key
exchange for all logins on macmini (ops-meta
`reviews/ssh-algorithmen-20261210.md`).

The four exact original units are loaded before a managed reindex. Normal
rollout starts/enables them and restarts only for declared relevant changes.
Static-file repair does not request a restart, matching the original role.
Migrations do since the 3.5.1 contract: `migrate` stops all four units first
(see "Paperless-ngx 3.5.1 upgrade (from 3.4.2, historical)"), so the
rollout restarts them; a reindex still performs its explicitly managed
stop/resume.
The Traefik route retains the original template and watcher behavior. Final
health checks require all four units active and the loopback `/api/` response
to follow only the validated same-origin schema-UI redirect and terminate at
HTTP200.

## Python packages

The environment holds exactly what the release's `uv.lock` names for Linux with the
`postgres` extra, plus gunicorn: the units run gunicorn, the release locks another web
server. Its version and hash are in `python_runtime.py`. The application is not
installed as a package (the release sets `package = false`); every command runs it from
the release's `src` directory.

Each deploy asks `uv sync --dry-run` what it would change. Anything besides gunicorn
(another version, a package that is not in the lock, a missing one) makes the deploy:

1. copy the environment to `.venv.previous` (about 1.6 GB, replaces the copy before),
2. stop the four units,
3. run `uv sync --frozen` and fail if `uv sync --check` still finds a difference,
4. install gunicorn.

The rollout then starts the units. Paperless is offline from step 2 until then, which
includes the downloads and one rebuild of the search index. A deploy that fails in between
leaves the units stopped; run it again. The copy stays the one from before the first
attempt.

Before selecting another release, check that its `uv.lock` has at least the certifi (and
pip, if it is there) of `SECURITY_FLOORS` in `services/_python_security`. The deploy
verifies this only after the installation, with the units stopped. The lock of 3.6.2 has
certifi 2026.11.20 and no pip.

`force_reinstall` installs every package again. An environment that uv cannot repair (a
package with broken metadata) is rebuilt by the next deploy after `.venv` was renamed.

### Way back

The package change itself touches neither the database nor the documents. To return to
the environment before it, as root on the host:

```bash
cd /home/paperless/site
systemctl stop paperless paperless-worker paperless-scheduler paperless-consumer
mv .venv .venv.failed && mv .venv.previous .venv
systemctl start paperless paperless-worker paperless-scheduler paperless-consumer
```

Pin an ops-deploy revision from before this rule (2026-12-29) before the next deploy;
the current one installs the lock again. After a release change with migrations the
database has to go back too, as described with that upgrade. Any locked environment can
also be built anew: deploy the revision that selects that release.

## Owned qualification and inventory adoption

Current run40777068134 at9ac completed50 typed phases (47 healthy and3 expected
faults); upgrade-only run40788020395 at02d completed50 (48 healthy and2 expected
faults), including the actual3.0.4-to-3.2.1 upgrade with12 managed operations and
zero uploads. Each leg has26 healthy zero-managed/zero-upload repeats with102
successful operations and entire captured public/private state equality. The two
declared synthetic scanner-password rotation/restoration phases intentionally
change private state. Original Ansible and the failing old index helper are
separate observations, never no-op claims.

Real PostgreSQL17, Redis, four systemd units, expected schema redirect/final200,
synthetic SFTP/OCR/authenticated search, SQL/soft-delete/schema/language/count,
index failure/resume/retry, Python/release/package/static recovery, yescrypt,
recursive ACL and bind recovery passed. Current covers missing/unexecutable
Python; upgrade covers wrong Python and missing supporting distributions. Both
runs collected complete evidence and cleaned their owned resources with exits0.
Their825/849 installed noneditable resource maps matched their immutable sources.
The final905-resource composition preserves all873 separately qualified peer
resources and all32 Paperless resources from these runs; no peer-only native
replay is claimed.

The concrete native fixture (removed on 2026-11-16, last at
[`f7e62e5`](https://github.com/ephes/ops-deploy/tree/f7e62e5b5c2e6b043a0a14825c5dbe83588d643d/tests/integration/paperless):
it ran Ansible to install the original role as its baseline) used disposable public GitHub Ubuntu24 x86 VMs with systemd Docker userspaces
sharing each VM's kernel. It is not KVM, a physical scanner/encrypted-device proof,
or production qualification. Original bootstrap needed explicitly recorded
package-cache/index-directory and lost-SSH-handler fixture recovery; there is no
pristine original-bootstrap success claim. Every earlier failure is retained,
including the first upgrade deadline124 with unknown interrupted effects.
The separate macmini inventory adoption completed on2026-10-29 using the exact
905-resource artifact: normal EV-first default deployment111 successful
operations,4 managed changes/2 uploads, then explicit repeat110 successful
operations with0 managed changes/0 uploads. Only the original UV manager0.13.4→
0.13.5, Redis cache, missing constraints file and exact route preload-line removal
changed; package versions, application/index state and service PIDs stayed strict.
The original runner expected5 managed changes and stopped after successful first
because PostgreSQL's later cache operation reported no change. That failed
assertion is retained; the first was never replayed. The separately adjudicated
repeat passed strict whole protected-state checks and released the owned mutex.

Only named operational paths, two index metadata files and read-only aggregate
SQL count were observed; no document bodies/names or application index opener.
Raw private bodies remained remote; ephemeral comparison keys/values stayed in
process RAM. Separate first/repeat keys do not prove cross-process private-body
equality, though all persisted operational fields matched and the desired route/
constraints were rebound. Loopback HTTPS status is certificate-unverified and
there is no global zero-I/O claim. Direct legacy entrypoint retirement
remains tracked separately; deployment does not qualify backup, restore or
removal, which are ported below ([Backup and restore](#backup-and-restore),
[Removal](#removal)).

## Backup and restore

`ops_deploy.services.paperless` also ports `paperless_backup` and
`paperless_restore`. Pyinfra can restore archives written by the former backup role.

| Function | Config | Role |
|---|---|---|
| `deploy_paperless_backup` | `PaperlessBackupConfig(host_name=...)` | `paperless_backup` |
| `deploy_paperless_restore` | `PaperlessRestoreConfig(host_name=...)` | `paperless_restore` |

The fields are the roles' variables without the `paperless_backup_` or
`paperless_restore_` prefix (the restore's shared paths without `paperless_`:
`site_root`, `site_owner`, `media_path`, ...). The exporter/importer
passphrase and the PostgreSQL passwords are `SecretStr` fields; they reach the
host on the script's stdin only and the database tools as a passfile the
PostgreSQL account writes itself, below one private directory per run that
is always removed. `PaperlessRestoreConfig.safety_backup`
holds the backup settings the role's safety snapshot starts from (the
inventory's `paperless_backup_*` values); `safety_config` applies the role's
overrides.

**Backup.** One host script: required paths (manage.py directory,
virtualenv, `.env`, media, data, and logs/consume/export when included), the
backup root (parent `0755`, root `root_mode`), older archives restricted,
`<root>/<prefix>-<timestamp>/` with its subdirectories (`database/` owned by
the dump account; the snapshot stays root's while root writes into it and
gets the role's owners and modes at the end), the disk check (15 % headroom), `manage.py --version`,
`document_exporter` into `exporter/` (passphrase on its stdin), `pg_dump` as
the PostgreSQL account, the directories (`rsync -a`), config, unit, Traefik
and SSH files, `metadata.yml`, `manifest.sha256` and the archive, written to a
private temp file and renamed into place. The archive is fetched into
`~/backups/paperless` (`0700`, the copy `0600`).

With checksums enabled, the backup hashes every regular payload file, including
nested files named `manifest.sha256`. A listing, sort or checksum failure stops
the backup before packing. Restore checks the entries recorded in the archive's
root manifest and refuses a malformed line or a NUL byte in it. Older archives
can omit nested files of that name.

**Restore.** One host script in the role's phases:

1. Validate: pick `latest` (the newest `*.tar.*` in the search root) or a
   name below it, unpack it under a fresh `<staging>/<archive>-<timestamp>`
   (a staging root that is not root's directory is refused), require
   exactly one directory, `metadata.yml` with the required fields, the host
   match, `manifest.sha256`, the storage plan (media and data always,
   consume/export/logs by their metadata flags), the external root, the
   database dump and, with `use_importer`, the exporter artefact; warn when
   the backup's Paperless version differs from the installed one.
2. Prepare: the disk check (snapshot size × 1.5 on the site root); with
   `dry_run`, stop here. Then the safety snapshot
   `<backup root>/pre-restore-<timestamp>` (`files/backup.sh` with the role's
   overrides: no exporter, no archive, checksums, peer authentication; it
   stays root's, since a rollback installs its files).
3. Restore: stop the services, drop and create the database, then
   `document_importer` (a failure falls back to the raw snapshot) or the SQL
   dump with the role's ownership and privilege reconciliation plus the
   directories (`rsync -a --checksum --delete`); config files, the Traefik route
   and the SSH snippet; units that are missing on the host; `daemon-reload`. A route that differs is written only
   while no Traefik transaction holds its lock: a lock held before the
   services stop refuses the restore, one taken later leaves the route and
   fails the restore after it finished.
4. Verify: start the services, wait until each is active, the PostgreSQL
   connection test and the HTTP health check. A failure restores the safety
   snapshot raw (no importer, no checks) and fails.

The staging directory goes after a success, a dry run or a completed
rollback; the safety snapshot goes after a success (`safety_backup_cleanup`)
and stays after a rollback unless `cleanup_after_rollback`. A failure before
verification leaves the services stopped and the safety snapshot in place, as
with the role. Deliberate differences are listed in the module docstring:
archive names only (no absolute paths, directories or controller upload),
`metadata.yml` read line by line, the Traefik lock check, `files.get` for the
fetch.

Tests: `tests/test_paperless_backup_restore.py` (planned settings, and both
scripts end to end with a fake `manage.py`, `pg_dump`/`psql` and stubbed
`systemctl`).

## Removal

`remove_paperless(PaperlessRemoveConfig(confirm=True, ...))` ports the
`paperless_remove` role at ops-library `44a532b`. Without
`confirm` it fails before any host probe. Every field has the role's default
(`paperless_` dropped); destructive flags are opt-in as in the role, and
`home_path`, `site_root`, `remove_virtualenv` and `remove_current_symlink`
derive from `username` and `remove_site_root` as the role's templated defaults
do. System roots, traversals and a root account are refused.

The role's order:

1. stop and disable each of the four units (`systemd` semantics, failures
   ignored), remove their unit files and reload systemd (`remove_service_units`);
2. the Traefik route (behind the transaction guard) and the scanner's sshd
   drop-in;
3. `site_root`, its `.venv`, `paperless-ngx` link and `.env`, the temp
   directory, then the selected storage subdirectories (`media`, `data`,
   `consume`, `export`, `backup`, `tmp`) of `external_storage_root`;
4. with `remove_sftp_chroot`: unmount the scanner inbox when it is a mount
   point, delete its `/etc/fstab` bind line (not in the role, see below), then
   remove the chroot;
5. `userdel` of the Paperless user (`-r` when `remove_site_root`), its group,
   `userdel` of the scanner user (`-r` when `remove_sftp_chroot`); a failing
   `userdel` stops the removal;
6. `DROP DATABASE`/`DROP ROLE` as `postgres_become_user` on the local socket
   (the role's modules get no host or port), only for what exists; an
   unreadable state fails.

Like the role, the storage root itself and every Echoport archive stay (and
the scanner group, unless `userdel` of the scanner user removes it as its
private group, as on Ubuntu), and neither sshd nor Traefik is reloaded.

Unlike the role, the removal deletes the scanner inbox's own `/etc/fstab` bind
line, the one the deploy writes: `<external_storage_root>/consume
<sftp_chroot_dir>/inbox none bind,nofail 0 0` (on macmini
`/mnt/cryptdata/paperless/consume /srv/sftp-scanner/inbox none bind,nofail 0 0`),
or the same line without `nofail`, as deploys wrote it until the end of 2026;
that one, left behind after its directories are gone, would send the next
boot to systemd's maintenance prompt. The step runs with `remove_sftp_chroot` (the recipe sets it),
right after the unmount; the plan lists it as `Remove the /etc/fstab line
of <inbox>` only while the line is there, so a repeat plans nothing. A helper
matches the line by its fields (comment and spacing ignored): a line that
differs in any other field (more options, another source or target, other dump/pass
numbers) and commented-out lines stay, and every other line is kept byte for
byte. `/etc/fstab` is rewritten atomically with its owner and mode; a symlinked,
oversized or undecodable fstab fails the plan before any change. Without
`remove_sftp_chroot` neither the mount nor the line is touched. The former `paperless_remove` role left the line in place.
