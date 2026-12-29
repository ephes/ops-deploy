# Home Assistant

The Home Assistant port implements the original public `homeassistant_deploy`,
backup, restore, remove and trust-maintenance contracts. ops-control deploys
Home Assistant with it (`engine: pyinfra`); the owned native application matrix
was removed on 2026-11-16 (see below). The sections that
follow keep the record of how the port was built.

## Configuration ownership foundation

`services.homeassistant.configuration` models the original task ordering using
synthetic, in-memory inputs. It does not connect to a target, parse arbitrary user
YAML, write files or invoke Ansible. Later host integration must keep configuration
and credential bodies protected and retain actual backup and notification behavior.

- Management flags default off. Existing `configuration.yaml` and include files,
  including empty files, are preserved unless overwrite is enabled.
- Secrets management is independent of the overwrite flag. A changed managed
  secrets file still requires the original protected backup and mode0600.
- Only the exact old role-generated MET, system-monitor and discovery blocks
  are removed. MET removal has its original separate flag; other bytes remain
  untouched. Cleanup uses whether the file existed before the template task.
- The ordered edit records preserve separate original template/replacement
  tasks, backup requirements and replacement-only restart notifications. They
  are desired edits, not evidence that a file or service has changed. Bodies
  are hidden from repr and must never enter controller receipts.

The bound unmodified original task file and tests cover flag combinations,
new/existing/empty files, near-match preservation, task order and exact repeats.
This is source-level behavior proof only. Native application/API, real canaries,
venv recovery, backup/restore and removal qualification remain outstanding.

## Physical runtime input foundation

`HomeAssistantRuntimeConfig` follows original user/home/site/path derivations,
including independent explicit config/data/log/venv/unit overrides. Home Assistant
and Matter unit templates are unmodified original source, rendered with the
original whitespace behavior. Optional Matter dependencies, logging and original
Python/package guards are covered by source tests. The original default package
spec remains unpinned; actual selected private versions will be mapped explicitly.

The prepared components below implement UV, trust, Python environment/package
steps and the public normal deployment entry point. Ordinary private original
context binding and full application/lifecycle qualification remain open.
No physical no-op or application acceptance follows from template/input tests.

The prepared UV component pins uv 0.14.0 with complete Linux and Darwin
checksum defaults, the same release as the shared installer's Linux defaults. Its nested `uv` settings represent the resolved original include:
HA version/path/update/force settings are distinct from generic checksum/owner/
group settings. The original `homeassistant_uv_install_user` is inert in the
dependency role and gains no new ownership authority. Deprecated symlinks remain
disabled. `manage_uv=false` skips this entire component; an explicit `uv_path`
for later application commands remains independent of the install directory.
When enabled, it uses the existing checksum-verified installer and retains the
original final version/help checks, classified as read-only commands. Fake-host
tests cover current, outdated, update-disabled, forced, symlink and explicit
path/owner cases. Its original role gate runs before the shared installer:
with updates disabled, a broken existing UV is not silently replaced and must
fail its final functionality check; a missing UVX alone is not an original
replacement trigger. The shared installer's broader recovery behavior remains
unchanged for other callers. Real install,
ownership, interruption and healthy-repeat proof remains part of the forthcoming
native matrix, not a consequence of these synthetic command checks.

## Python replacement decisions in preparation

The prepared `python_state` module evaluates the original Home Assistant and
Matter replacement/install decisions without executing probes or changing a host.
Home Assistant replacement includes force, llama.cpp rebuild, missing or mismatched
Python, broken pip and legacy Matter contamination. Matter uses its separate
environment, pip and chip dependency checks. Unpinned application specifications
retain the original behavior: an existing binary does not implicitly upgrade.

Replacement preserves the original ordering: stop an existing Matter unit before
an existing Home Assistant unit when replacing the old Home Assistant environment,
even when Matter management is now disabled. Missing environments do not invent
existing-unit stop actions. A malformed interpreter response remains an error.
Tests check these decisions over all combinations of the predicates (the
expressions the role used, written out literally). This is not an executed
virtualenv or recovery proof;
prepared host probes, UV/security and environment/package composition are
described below. Service rollout and actual native recovery remain unfinished.

Prepared observation wiring runs the bounded original interpreter/package probes
as the declared service user, with bytecode disabled and status-only results.
It separates interpreter/pip/legacy-package inspection from application version
and Matter chip imports: an environment selected for replacement never runs the
old application's version/import commands first. Tests execute the actual encoded
helper using owned synthetic executables and a local identity stub. They prove
command sequencing and response validation, not actual Home Assistant or Matter
behavior, service-user privilege separation, or physical no-op on a target.
Existence follows the original `stat` behavior without following symlinks. A
dangling Python link therefore fails version inspection before replacement;
a failed application command retains the original empty-version/install
decision, including the lack of an implicit upgrade for an unpinned spec.

The prepared unit-trust adapter sends the unchanged original systemd/proc
inspection program and exact managed drop-in bytes. It preserves the original
unknown-drop-in, manager/environment trust, reload and running-process guards,
including the explicit missing-unit preflight option. Owned synthetic systemctl
and proc fixtures exercise its actual encoded command and verify that private
environment values never enter its status output. The separate prepared writer
creates the original root-owned 0755 drop-in directory and exact 0644 file,
returning only the file change for handler notification. Disabled management
leaves an existing drop-in untouched. Post-handler verification runs only for
managed certificates with desired state `started`; planning does not execute it,
and a failed running-process report fails without repair or fallback. Verification
uses a fresh direct command with suppressed output, rather than the planning
probe path; command/schema failures remain failed host operations. Synthetic
SDK controls prove ordering and notification selection, not real systemd trust
or completion of the separate UV system-certificate maintenance workflow.

The prepared account/layout component retains the original append-only dialout
membership, home/shell settings and ordered 0755 directory ownership; only the home
is 0750. Home Assistant writes its databases (recorder, GPS Timeline) and
`core.config_entries` 0644, and a restore leaves copies next to the site, so the home
closes all of them to other users of the host. The component returns
the exact static udev-rule dependency for the original deferred handler boundary;
reload-rules and tty trigger run only when that rule changed. Synthetic connector
checks cover current-rule suppression and unrelated group preservation. This is
not a public deploy entry point or a native udev/radio/system-account proof; full
validation, trust and package prerequisites must precede its eventual caller.


## Trust-floor component in preparation

The prepared `security` component copies the original `python_security_floor`
inspectors and controller policy. Nested `security` inputs carry the original
package floors, Requires-Python constraints, distrusted fingerprints, optional
managed-base binding and explicit policy overrides. The original HA/Matter
list of environments remains independently overridable. Missing interpreters
are skipped only during preflight; a dangling link counts as an existing path
and its failed inspection is not silently treated as absent.

Preflight inspects existing environments and, when enabled, the system CA
store before deployment writes. Constraint files limit package resolution and
do not install packages. The post-install read-only operation obtains fresh
reports at execution time and applies the same policy; it does not reuse a
planning report. Inspector programs import certifi/pip only, never Home Assistant,
and retain isolated Python execution with added bytecode suppression. These
checks cannot prove global zero I/O or physical-device behavior. Original policy
failures are not silently remediated, and explicit existing trust overrides are
not rewritten. The Python sequence is now composed below; outer caller sequencing and native
qualification remain unfinished. This component is not a deployment API.


The prepared interpreter component preserves `uv python find VERSION` followed
by installation only on a nonzero find result. The managed operation performs
fresh queries at execution and verifies availability after installation. Its
actual change result is intended for the original deferred HA/optional Matter
restart notifications. Later virtualenv observations must occur after this step:
installing a Python patch can retarget UV's minor-version link and make an
existing virtualenv current without rebuilding it. Cold-plan deferral is limited
to declared earlier user/UV creation prerequisites. Synthetic SDK tests establish
operation ordering and failure behavior, not real UV download or symlink changes.

The interpreter correction explicitly enters the configured service home inside
`runuser` before both UV lookup and installation. This intentionally prevents an
unrelated controller project's `.venv` from affecting discovery. It is a behavior
correction, not literal original working-directory parity: actual original
Ansible command/become probes kept a readable controller directory, used distinct
module temporary directories when the playbook directory was inaccessible, and
kept an accessible service home. The original role declares no `chdir`.

Lookup uses the reviewed protected connector/context transport. A successful UV
install followed by an unavailable interpreter yields a fixed failure callback,
so pyinfra completes the operation and marks the host failed. Failed operations
can have `executed=True`; this is not a zero-execution claim. Operation-local
progress preserves an earlier successful installation across an inherited SDK
retry, so HA and selected Matter still receive its restart notification. The
retry bookkeeping callback represents that earlier change, not another install;
planning and independent invocations do not share progress. Native repair proof
is still pending. The bounded current-only interpreter fixture retains the exact
cafbe negative implementation, original core801 identity, real UV and SDK
present/cold/repeat/failure/retry controls, without application phases. Final
Home Assistant qualification still requires both full application cases, remaining
fault/lifecycle contracts, and ordinary private source-context binding.


The prepared recursive environment-ownership component checks descendant
metadata, because the SDK directory operation only recurses when the root's
owner/group differs. It preserves the original role's `follow=true` behavior:
symlinks and existing targets participate, including linked directory contents
and intermediate links. Thus the scope includes UV interpreter targets reached
from the declared virtualenv; it is not confined to lexical descendants. No file
bodies or path listings are returned. Existing modes and modification times stay
unchanged, and already-correct ownership never invokes chown. Missing ancestors
are created with the original ownership/umask behavior. Only a root link is
resolved first; a missing root beneath a dangling ancestor retains the original
failure instead of creating that ancestor link's target. A link cycle or a root
resolving to `/` fails before repair; this is an early guard, not a claim that the
original module had identical partial-failure effects.

Owned local Colima ARM/Linux primitive tests exercise real descendant ownership
repair, hardlinks, dangling links, existing external targets, link chains and
strict full-metadata repeats. The test container has no network or host mounts,
a read-only root filesystem and a bounded temporary filesystem; its owned image
and container are removed afterward. These are typed filesystem primitive tests,
not execution of the complete original Ansible role or native Home Assistant,
Matter, radio or inventory qualification. Full deployment sequencing and native application/lifecycle proof remain
unfinished.

### Prepared virtualenv replacement

The unexported environment component resolves the selected interpreter and reads
Python/pip/legacy-package state again at execution, after the requested Python
installation. It preserves Matter-before-HA stopping for an existing HA
environment, including an old Matter unit when Matter management is disabled.
The missing-Python case preserves the original no-stop path. Removal handles
files, links and directories; creation uses the original service user, HOME,
site working directory, implicit HA `.venv` and explicit Matter destination.
Cold plans with a known pending creation prerequisite expose an unresolved
creation row; execution always performs the real observation. A failed creation
after stopping/removal remains failed with those partial effects, with no
automatic restart or invented rollback. SDK sequencing tests use synthetic
facts; real HA/Matter replacement and recovery remain in the future native
matrix. Prepared package and record/link/ownership composition is described
below; the complete deployment entry point remains unfinished.

The caller passes the actual preceding `install_python` operation as
`python_install` to `prepare_environment`. A planned Python installation thus
makes environment planning explicitly unresolved even when user and UV already
exist; it is not misclassified as an unavailable prerequisite. Execution still
fails before any stop/removal if the requested interpreter remains unavailable.

### Prepared application installation

The separate unexported application component observes application presence and
version after environment preparation. It binds the preceding environment
operation during planning so a soon-to-be-replaced HA/chip environment is not
imported. Execution queries fresh post-rebuild state. Original force, legacy HA
rebuild, missing binary, explicit `==` drift and Matter chip-import repair
predicates are the ones the policy tests cover. Existing unpinned
applications are not implicitly upgraded. The command preserves original
service-user/HOME/site, shell-style package-spec argv parsing without a shell,
and security constraints; invalid quoting fails before registering effects.
No application-specific command timeout is added: the original package install
tasks have none, while the owned qualification runner has its separate finite
job deadline. Install failure remains failure, with no service restart/rollback
from this component. Extras and record/ownership composition are described
below; outer service-handler wiring remains unfinished. These SDK tests do not
qualify real HA/Matter application installation or recovery.

### Prepared extra-package resolution and notification

The original nonempty extra-package list runs `uv pip install` on every normal
invocation. The typed component preserves that command as **declared managed
execution**, including when UV only audits already-current packages. It is not
marked read-only and is not counted as a zero-managed SDK repeat. This avoids a
hidden `uv --check` planning query: owned UV research observed initial lock and
interpreter-cache metadata writes from check mode. The component invokes no UV
command during planning; the actual command and any cache/lock effects are part
of execution. It preserves each spec as one argv argument, original constraints
before specs, service user/HOME/site and no added application-specific timeout.

Deferred HA restart notification uses the original successful-output expression
`Installed|Updated|Uninstalled|Prepared|Built`, not merely the SDK managed-row
flag. A current audit therefore executes without requesting a restart. Failure
remains failed with any actual partial effects; premature notification access
is rejected by OperationMeta. SDK tests and the bound original Jinja expression
cover this distinction.

Because a current audit requests no restart, a run that stopped after the
install (for example at `Validate upgraded Home Assistant configuration`) would
leave the old process running against the new files. The deploy therefore also
restarts Home Assistant when its main process started before the newest
`*.dist-info` in the virtualenv (`process_age.py`, probed at registration, so a
dry run lists the restart). A stopped unit or a missing virtualenv is not
stale. Packages Home Assistant installs at runtime count as well: such a host
restarts once on its next deploy.

Exact native UV/application/cache behavior and full
deployment/handler composition remain pending. Do not advertise this component
as global physical no-I/O or completed HA deployment qualification.

### Prepared Python-runtime composition

The unexported composition now orders requested-Python installation, HA
replacement, convenience link, version record, recursive ownership, main
application and extra-package resolution before optional separate Matter
storage/log/chip directories, environment, record, ownership and application.
Matter's second pre-install ownership check runs only when its application
actually needs installation, after its chip/version observation. That embedded
recursive check retains the original task's lack of a timeout, unlike the
separate 300-second ownership rows. It shares the application operation: a failed
or hung check is reported under application installation, and prior ownership
effects are not rolled back. Known earlier
operation dependencies defer cold planning probes; real execution rechecks each
state. This component still requires the outer original validation, trust,
account/UV/constraint prerequisites and final configuration/security/service
flush logic; it is not the completed deployment entry point.

Returned notification callbacks use completed operations: original Python,
ownership and application changes notify HA (and managed Matter); HA extras
use only their original successful-output expression. Version record or
convenience-link changes alone do not invent a restart notification. No service
restart happens inside this component. SDK cold/current, selected/unselected
Matter, record-only repair, changed/audit-only extras and failed-install tests
prove sequencing with synthetic responses and real SDK file operations. Native
application/venv/filesystem behavior and hardware remain unqualified.

### Prepared service units and handler boundaries

The unit component writes the byte-bound original HA and optional Matter
templates as root-owned 0644 files. It returns actual change dependencies and
does not reload or restart immediately. The separate desired-state component
keeps HA-before-Matter ordering, explicit started/stopped/restarted/reloaded
states and enablement. As in the original `service.yml`, every selected service
requests a daemon reload even when already current. This is declared managed
execution, not a zero-managed repeat.

The handler component retains reload-before-HA-before-Matter order, each original
restart-on-change switch and the original handler's `enabled: true` (even when
the desired-state setting disables that service). Its caller must supply only
notifications pending at that particular original flush boundary; reusing old
true callbacks would incorrectly repeat a restart. Config flows and final
Matter/trust verification still need the outer deployment's multiple boundaries.
No full deployment API is exported yet. Actual SDK tests cover current/missing
units, explicit states, flags and a failed unit metadata install with its prior
upload preserved; these synthetic connector tests are not native service proof.

## Prepared configuration rendering

The configuration renderer copies the original configuration, secrets and six
stock include templates byte for byte, retaining whitespace, comments, ordering
and the original interpolation rules. Configuration values retain role defaults;
the default SQLite URL follows the declared config path, independently of the
data path. Explicit database URLs and already-resolved UniFi/optional example
credentials use protected values. Every rendered body is returned as `SecretStr`,
including configuration and includes; consumers must keep unwrapped bytes in
protected stdin or host-local memory, never a durable controller receipt.

This component does not resolve the host's UniFi credential, parse or normalize
user YAML, write files, create backups, or notify a handler. Physical template
versus replace symlink behavior and named backup semantics are handled by the
separate host-local primitive below. Source/template tests are not native application proof.

### Prepared physical configuration primitive

The host-local file primitive accepts one protected template or replacement
task at a time. Templates replace a leaf symlink, retain its target, repair
declared ownership/mode, and make the original PID/time-named backup on content
changes or link replacement. Replacement tasks follow the leaf link, retain
its identity, preserve target metadata with the original atomic-move EPERM
tolerance, and back up beside the original path
only when the exact expression changes the body. Missing parents are not made;
missing replacement files fail. A matching regular file is not rewritten.

Only fixed status/effect flags and exception class names leave this helper.
`effects_started` distinguishes an attempted apply from a completed backup,
body write or metadata change: failures can leave a partial backup or newly
written body, so a failed operation is not evidence of zero effects. Ordinary
retry converges remaining metadata/content work. Current/rendered bytes, their
digests and backup filenames are not emitted. No global filesystem-I/O claim
is made; reading a file may update access time.

This primitive has local synthetic filesystem/original-Ansible controls only.
The configuration task composition below wires these primitives and UniFi
resolution. Full deployment and native Ubuntu/application/inventory qualification
remain pending.

The temporary-file attribute copy keeps the original ordering and EPERM-only
best effort behavior. A replacement has no explicit owner/mode arguments, so
it does not add a mandatory repair after that tolerated error. Other metadata
errors remain failures. The paired injected-error oracle uses actual Ansible
`atomic_move`; it is not proof of a real unprivileged foreign-owner scenario.

### Prepared host-local UniFi secret resolution

The managed secrets task now has a host-local source path: a nonempty explicit
value wins unchanged; otherwise only the selected file or variable source is
used. File reads tolerate the original read failure and trim decoded content.
Explicit and variable values retain whitespace. A missing value fails only the
managed secrets operation; there is no automatic fallback to another source.

The controller prepares two protected template halves around a unique temporary
marker, removes that marker, and sends the halves with protected source inputs.
The effective file-sourced credential is inserted only on the host. It is never
returned, hashed into a receipt, or placed in a process argument. Original
quoting and optional commented-example interpolation remain unchanged. Probe
mode may read the declared source file but does not write the destination.
The configuration composition below skips the unmanaged-secrets branch entirely.
Full deployment ordering remains pending outer composition; this is not native
or inventory credential qualification.

An owned original-Ansible control also confirmed surrogate-escaped non-UTF-8
file bytes survive the original slurp/template path. The protected host helper
keeps that byte behavior instead of silently replacing or rejecting those bytes.
This is a compatibility observation, not a claim that the result is valid YAML.

### Prepared configuration task composition

`configure_files` orders the managed secrets task, initial configuration stat,
guarded template, exact legacy/obsolete replacements, then initial include stats
and the six stock includes. Original pre-template existence controls replacement
eligibility; overwrite does not cause a newly created file to be treated as
preexisting. Existing includes are left alone when overwrite is false, including
a broken leaf link, matching the original stat guard. Only actual replacement
changes request the later Home Assistant restart; template writes do not.

The actual SDK regenerates each operation for execution. When a known pending
prerequisite or predecessor makes current contents obsolete for planning, the
plan reports a pending write and execution re-inspects the resulting file. It
does not call execution callbacks while planning or claim the pending row is
read-only. Metadata baseline operations are explicitly read-only. Unmanaged
configuration, includes and secrets cause no body or credential probes.

Owned local SDK tests cover fresh creation, whole-metadata repeat equality
(excluding access time), overwrite/replacement ordering and notifications,
read-only planning, initial broken links and cold prerequisite deferral. A
preexisting invalid replacement path fails during planning before writes. A
separate fault introduced after planning proves an earlier secrets write remains
when execution later fails; there is no automatic rollback or zero-effect claim.
These are controller-local filesystem/SDK controls, not Linux application proof.
The final deploy API and non-stock template aliases remain part of outer source
completion; no inventory engine is switched by this prepared component.

## Prepared ingress component

The shipped Traefik template retains the original router names, TLS empty-map
versus certResolver behavior, header values, ordered middleware/entrypoint lists
and local-address fallback. The HTTPS router always runs `homeassistant-headers`
first (a `middlewares` list naming it does not repeat it), since that middleware
deletes the client-sent identity, client-address and path-prefix headers
([Traefik: edge request-header hygiene](../traefik.md#edge-request-header-hygiene)). The backend defaults to the original application
port `10020`, matching the application configuration renderer. A missing IPv4 fact uses `192.168.178.50`; an explicit
empty value is not silently replaced. The original future `traefik_mode` field
still has no implementation effect.

The writer creates the root-owned 0755 dynamic directory and exact 0644
`homeassistant.yml`, returning only the file result for the original notification.
The default handler is informational because Traefik watches its configuration;
no restart or reload is invented. Disabled ingress does not read or change the
existing route. An exact protected rendered body can be supplied for an alternate
template; resolving that operator template and any selected external handler
remains the outer caller's responsibility. This is not yet a complete private
override binding. Source-bound render/default and SDK write controls are not
native routing, certificate or application readiness qualification.

## Prepared Matter, OTBR and Wyoming flow component

The three simple config flows inspect only the configured
`.storage/core.config_entries` file on the target. Original first-domain URL
selection and exact Wyoming host/port matching are retained; unrelated registry
fields and entries are not exported. A current entry needs no API request.
Planning only inspects the registry; execution rechecks it before the managed
flow. Missing configuration is represented as pending work, not a new admission
barrier. Malformed/unreadable storage fails with a fixed diagnostic.

Needed flows preserve readiness GET, forwarded headers, timeout/retry settings,
optional Matter port wait, start/submit requests and `already_configured` handling.
Readiness is shared in RAM within one host/role invocation; the outer deploy must
reset it after the original Custom Conversation handler flush. Original URI safe
GET redirects, separate per-request cookie jars, gzip/JSON handling, user agent
and URL/default-NETRC authentication precedence are retained. Credentials and
responses stay in host memory; input travels through protected stdin, and only
fixed phase/status/request-attempt counts return. Counts describe explicit
readiness/start/submit attempts, not internal redirect or auth-challenge hops.
No result file is written. The configured security `system_python` runs both
inspection and execution. A process-local wall-clock deadline covers the whole
helper, including redirects, auth retries and response reads; it stops with a
fixed phase/attempt report before the controller's additional grace expires.
Socket timeout is not misrepresented as a whole-request deadline. External
termination or transport loss can still leave effects unobserved and must not
be reported as zero changes.

An observed original Ansible defect is distinguished from intended flow handling:
a first `already_configured` result skips submission but leaves a registered
skipped result, causing the final guard/message to fail. The prepared component
accepts that explicit result as intended by the original skip branch. It still
fails HTTP 200 without a parsed flow ID or explicit `already_configured` result;
a submitted flow must finish with `create_entry` or `already_configured`.
Failed configuration request
attempts can have remote effects: receipts must retain the attempted count and
phase, never claim atomic rollback or zero effects from a failed response.

Controller-local synthetic HTTP/registry and actual SDK controls exercise
planning without API calls, shared readiness, first/repeat behavior and fault
classification. They do not qualify real HA onboarding/config flows, TLS, radios
or native deployment. Area/pipeline/bridge management and active canaries remain
separate work; this component does not replace or disable them.

## Prepared area-registry protocol component

The area helper preserves original ID-first selection (no name fallback when an
ID is supplied), last duplicate lookup, alias normalization and only the declared
alias/temperature/humidity fields. Unlisted areas and fields are left alone.
Repeated desired entries retain the original snapshot comparison order; a later
unresolvable entry can fail after an earlier update. Failure reports keep the
attempted and acknowledged update counts rather than implying rollback.

The original service virtualenv/interpreter and user are selected. API URL
rewriting retains the original localhost-substring/default-IPv4 rule with the
explicit application port. WebSocket TLS uses aiohttp defaults independently of
HTTP readiness settings. Tokens, area bodies/IDs and responses stay in host RAM;
protected stdin carries configuration and fixed status/counts return without a
result file. Inspection sends authentication and a list request, never an area
update. Application re-reads the list before applying declared changes. The
configured API timeout bounds the whole exchange, including unmatched messages
and stalled peers; an expired or failed update may already have remote effects.

This is a protocol component, not a complete deployment API. The outer deploy
still must compose original HTTP readiness, selected enable flags, service-user
prerequisites and execution-only managed updates. Owned loopback tests run both
the captured original script and the new helper against synthetic registries,
including partial failures, and exercise real WebSocket transport. The dev-only
aiohttp 3.14.5 dependency matches the selected HA release; it does not install or
upgrade any inventory application. Actual HA API, service-user execution and
native deployment qualification remain pending.

## Prepared pipeline protocol component

The pipeline helper handles already-resolved desired definitions through the
original list/create/update/set-preferred WebSocket calls. Unlike area selection,
a missing pipeline ID falls back to the first matching name. Creates append the
returned record to the comparison snapshot; updates retain the original cached
record, including the original behavior for duplicate desired declarations.
Unlisted pipelines are preserved. Omitted wake-word and local-intent fields
inherit existing values, and updates preserve existing acknowledgement media.
Without a preferred declaration, the current preferred pipeline is left unchanged.

Inspection only authenticates and lists. It reports the first needed mutation,
not a complete operation count or simulated ID for a future create. Application
re-reads the list, applies in order and retains attempted/acknowledged mutation
counts through create/update/preferred failures. Tokens and pipeline bodies/IDs
remain in host memory; no result file is created. The configured API timeout
bounds the whole exchange. Failed sends or responses may already have effects.

This host protocol component still needs the original registry auto-detection,
desired-definition preparation, validation, readiness and managed controller
composition. The separate existing-pipeline STT/TTS path is not replaced by the
list/create interface. Owned real WebSocket/original-inline-script comparisons
exercise these protocol semantics, not complete role prerequisites, live HA
application behavior or native deployment.

The separate voice protocol now has its own `get`/conditional `update` path. It
re-reads one declared pipeline and changes only enabled STT/TTS engine, language
and voice selections. Conversation, name/language, wake-word, local-intent,
acknowledgement and preferred selection stay intact; this path never creates a
pipeline. Owned original-inline comparisons cover both flags, current state and
failed-after-effect updates. The original storage-based target/engine resolution
and STT entity wait (TTS explicitly skips that wait) are still required outer
work; these protocol tests do not stand in for those prerequisites.

The prepared host-local state reader now selects desired definitions and the
standalone voice target from only the three named storage files. It preserves
first exact Wyoming host/port and entity selection, undefined-versus-empty engine
semantics, boolean conversion, preferred-target/language fallbacks and original
entity-file existence requirements. Explicit built-in conversation selection
still requires its active canary outside check mode. The root-context reader
returns only selected operational fields over suppressed output into a masked
controller value; complete registry bodies remain on the host. It performs no
API requests or storage writes. Original HTTP readiness, enabled outer stages,
STT wait and service-user protocol composition are still unfinished. These
owned storage/expression controls are not native or inventory qualification.

## Prepared built-in conversation execution

The original `llama_cpp_provision.py` is packaged byte-for-byte. Its managed-entry
ownership checks, local-intent fallback before retirement/key rotation, no-tools
configuration and real active response canary remain intact. The controller
installs the same service-owned helper and supplies its original configuration
through protected stdin as the service user. No token, registry body, prompt or
canary response is logged. Only a masked entity ID and completion/change flags
remain in invocation memory for later pipeline wiring.

Selected execution is explicitly managed, including a healthy unchanged canary.
The helper's `changed:false` is a separate application report, not a claim of zero
API activity or zero managed operations. Dry registration never invokes the
helper. Failures preserve the original helper's sanitized operator diagnostic, clear
previous canary success and report possible partial effects;
they do not invent a zero-effect result. The finite controller deadline can stop
waiting without proving remote quiescence, so timeout is a failed, uncertain run.

Owned controls include all 17 original synthetic transport-boundary tests,
real loopback HTTP/WebSocket healthy/auth/error canaries, and actual pyinfra
plan/execution controls with a synthetic helper. They do not exercise a real HA
model/provider or qualify native deployment. Original legacy-component discovery,
one-time clean-environment migration, readiness/handler resets and full outer
selection still need composition; this helper is not the full deployment API.


### Shared API readiness boundaries (prepared)

The original authenticated `/api/` status GET can run independently of a config
flow. It retains initial-plus-retry behavior, proxy/TLS/redirect handling and the
invocation-local ready cache; it opens no registry and sends no configuration
POST. Readiness executes only in the operation phase, with protected payloads and
fixed status output. It is classified read-only for managed configuration; HTTP
logging and background service activity are not claimed physically immutable.
The SDK still records executed callback operations as changed, separate from
this read-only classification.

After each original handler flush, `reset_api_readiness` must be registered at
that exact execution boundary. Resetting the Python field while registering the
whole deployment is too early: the earlier readiness operation can set it true
again before the later request. Actual local-connector controls reproduce that
wrong ordering (one GET) and the corrected boundary (two GETs), with no requests
in either dry-plan variant. The outer deployment still supplies original flags
and the handler flush; this component is not whole-service/native qualification.


### Legacy conversation migration (prepared)

Before the built-in conversation path upgrades Python, the original preparation
observes the named `custom_components/custom_conversation` entry with `lstat`,
searches only the configured virtualenv's `lib` metadata for real directory
names matching `litellm*.dist-info`, and selects the `custom_conversation` domain
from the named `core.config_entries` registry. The new host-local component
returns only presence/rebuild/retirement booleans and a skipped-metadata count;
no entry ID, registry body, package name or error path leaves the helper. The
controller command has a finite 90-second timeout. No package import or API call
is made by this observation. Reading metadata/registry bytes can update atime.

The search preserves original `find` behavior: descendant directory links are
not followed, hidden candidates are skipped but hidden parents are traversed,
and inaccessible/non-directory library metadata is skipped with a count rather
than invented complete-observation certainty or a new refusal. Actual original
Ansible seven-task controls match eight owned cases, including a dangling
component, package-directory symlink and non-directory `lib`.

The outer role must retain the initial rebuild flag, call the real original
retirement helper when selected, then remove the exact component path before
Python replacement. The removal handles a file, directory or dangling link,
without following its root link; actual local-connector first/repeat controls
preserve the unrelated link target. These components do not yet compose the full
retirement/upgrade sequence or prove native application and inventory behavior.


### Custom Conversation protocol (prepared)

The optional Custom Conversation component uses the upstream 1.7.0 config
flow, owned credential/model comparison, options normalization and real
conversation canary. Nine protocol functions remain AST-identical to the captured
original helper. A reconfigure flow uses the domain handler plus `entry_id`;
options repair preserves the operator's agents, ignored intents and Langfuse
values. Empty instructions restore the exact version-bound component default.
Multiple entries are rejected before any API mutation even when disabling, as
in the original outer task; disabling one entry makes the original DELETE.

All runtime settings, credentials and canary text travel in protected stdin,
not task environment or command arguments. The host reads only the named
`core.config_entries`; registry/model response bodies and credentials are not
exported. The selected entity is returned to protected controller process RAM
for later pipeline composition. There is no target result file. Error reports
retain source-owned step/status/hints and exception classes, suppress upstream
response details and count attempted mutations. The controller retains phase,
attempt count and partial-effect status in its invocation result and exposes
those fixed fields with a sanitized failure diagnostic. Failure or timeout can leave
partial effects; the controller timeout does not prove remote quiescence.

REST/WebSocket timeouts use the shared `HomeAssistantApiConfig.timeout`, matching
original `homeassistant_api_timeout`. The separate controller deadline defaults
to 3,600 seconds and is configurable. This is a deliberate finite supervision
limit on the originally unbounded command: a sufficiently slow sequence of
otherwise permitted retries can hit it. It is not claimed to encompass every
retry combination or unsolicited WebSocket stream; that outcome fails with
uncertain remote activity rather than inventing quiescence or an automatic retry.

The API URL's scheme, port and path prefix, forwarded headers and original
aiohttp certificate verification are preserved. This helper does not adopt a
`validate_certs:false` override from another integration. A successful unchanged
configuration still performs the real `conversation/process` canary and is a
managed operation; helper `changed:false` is not zero API activity. Registration
and dry planning do not run it. The outer role still needs to supply the original
enabled-or-existing selection, readiness, component installation and handler
flush ordering before this is a complete deployment path.

Owned controls exercise real loopback HTTP/WebSocket creation, reconfiguration,
options, removal, healthy and failed canaries, duplicates and malformed input;
actual pyinfra local-connector controls cover plan/execution, invalid reports
and timeout uncertainty. These synthetic controls do not qualify a real HA
model/provider, native application deployment or inventory adoption.


### Optional Custom Conversation installation (prepared)

The installation component uses the qualified upstream 1.7.0 release/checksum and retains the
operator URL override, parent ownership/modes and version-plus-checksum stamp.
An already matching archive makes no network request; owner/mode drift alone is
reconciled. A transfer is staged and checksum-verified before atomic replacement,
so bad HTTP or checksum results retain the old archive. The declared original
get_url transport defaults include proxy environment, verified TLS, gzip,
challenge-based URL Basic/Digest credentials and host-local netrc; URLs and
credentials stay in protected stdin/remote RAM. No Ansible runtime is invoked.

Only a missing/unreadable/mismatched trimmed stamp selects component reinstall.
The exact component root is removed without following a root symlink, then GNU
tar extracts the original named subtree with strip-components=2 and declared
owner/group arguments. GNU tar ignores ownership flags during extraction, so the
component then follows the original per-listed-member/top-folder `lchown` pass;
it does not recursively walk unrelated paths or follow member symlinks. Ordinary
archive modes and timestamps retain the original post-ownership semantics. The final 0644
stamp contains version and SHA plus a newline. Matching stamps deliberately
skip content verification, as the original role does. Only successful extraction
or stamp changes notify a later HA handler; downloading an archive or fixing
parent metadata alone does not. For an existing archive symlink, ownership applies
to the link itself. On Linux, the typed metadata step omits Ansible's temporary
chmod-and-restore of the link target, preserving its final mode without that
unnecessary target write; symlink permissions are not settable there.

Removal/extraction remains non-atomic to match the original task sequence. An
extraction failure can remove the old component despite a failed operation
report; temporary download staging also causes filesystem activity even when
verification fails. No rollback or zero-effect result is invented. Observation
reads the named archive/stamp, with possible atime updates; it does not walk user
data. Helper requests retain the original ten-second socket timeout, while the
controller adds a configurable 900-second command limit. A controller timeout is
not proof of remote process quiescence.

Owned Linux userspace controls exercise real GNU tar root-file/directory/link
cases, archive metadata and strict content/inode/mtime/ctime repeats. Synthetic
HTTP controls prove checksum failure preservation, metadata-only/current cases,
gzip and original auth behavior. These are filesystem/protocol component
proofs, not native HA/model/radio or live inventory qualification; full outer
optional selection/readiness/handler composition remains pending.


### Area execution composition (prepared)

The selected area task group now registers the original cached HTTP readiness
before an execution-time WebSocket inspection. Planning makes no API call, even
before the application virtualenv exists, and keeps an unresolved managed row;
it does not pretend that row is proven unchanged. Execution applies only actual
owned-field drift. A converged repeat still reads API state but sends no area
update. The original enablement and service-start/handler ordering belong to the
full deployment composition, which remains pending.

Only fixed success/change/attempt counters leave the helper. Unknown or malformed
apply results clear prior inspection success and retain partial-effects/remote-
activity uncertainty; no area names, registry bodies or response errors appear in
controller diagnostics. Inspection failures are emitted through an SDK command
callback so pyinfra completes failure accounting for that host and permits other
hosts in the batch to finish; they do not escape the command generator. Owned
real loopback API and LocalConnector controls prove
plan silence, readiness ordering, first update, zero-managed repeat and actual
write-before-error retention. These are component tests, not live HA or device
qualification.


### Pipeline execution composition (prepared)

List and standalone voice selection now run in a separate read-only operation
before protocol work. Only the named storage files are read in the original root
context; selected operational fields remain protected controller/host process
memory. Current invocation canary results supply automatic conversation IDs.
The custom-conversation fallback retains its original warning; an enabled
built-in automatic agent still requires its successful active canary. No
registry or API call occurs while planning, and unresolved operation rows are
not reported as proven unchanged.

A list then performs original cached readiness and service-user API inspection,
applying only pending changes. Standalone voice first compares its stored target
and enabled fields; a matching target skips readiness and WebSocket calls.
Needed standalone changes retain the original service-user STT registry wait
(initial attempt plus retries), while TTS provider IDs do not need an entity-
registry wait. Preparation and service-user readability are distinct. The wait
reads only the selected registry, does not import HA, and returns fixed status
and attempt counts rather than entity IDs or bodies. Its finite controller
ceiling covers configured delays plus a grace period; timeout does not prove
remote quiescence.

API inspection/apply preserves fixed counter validation and host-specific SDK
failure accounting. Unknown failures clear prior success; an acknowledged error
after a configuration request may retain real partial changes. No automatic
rollback, restart or response-body export is added. Owned synthetic named files,
loopback HTTP/WebSocket and real LocalConnector tests exercise list/create/
preferred and voice first/repeat, no-API converged voice, missing STT, auth and
partial response faults. Full outer role selection, native application and
inventory adoption remain pending.

Pipeline result, readiness and conversation objects belong to one host invocation.
Create them inside each host's deploy function; reusing a pipeline result on a
different host fails during registration, before target inspection or execution.
Inspect transport loss is reported through a failed SDK callback, so the failed
host is accounted for and unrelated hosts can continue. Owned controls cover
separate-host selections and successful service-user STT wait before updates.

### First deploy on an empty machine

A deploy that calls the API (areas, integrations, conversation, pipelines) needs a token the instance
knows. Right after the services are started, it reads `.storage/auth`. Without any long-lived access
token there, it stops with "it is a new instance without any long-lived access token" and calls
nothing: each call with an unknown token counts as a failed login, and Home Assistant would ban the
machine's own address (`ip_bans.yaml`). The application, its configuration and the pinned assets are in
place by then, and the queued restarts and udev handlers have run. What needs the API is missing, and
Custom Conversation's component if it is enabled. Restore the data (or create the owner and a token by
hand) and deploy again; that deploy does the rest. A dry run lists the check without a change.

### Normal deployment composition (prepared)

`HomeAssistantDeployConfig` and `deploy_homeassistant`, exported from
`ops_deploy.services.homeassistant`, now compose the original normal role's components.
This source is awaiting full owned application qualification and is not yet
selected by private service metadata. It does not qualify hardware, Thread/radio
state, model services or backup/restore/remove.

The configuration combines `runtime`, file ownership `configuration`, rendered
`values`, `unifi`, `secret_examples`, `ingress` and `api` with the original selected
area/integration/conversation/pipeline branches. Declared pipeline and area JSON
are `SecretStr` values; selected runtime IDs remain in invocation memory.
`values.app_port` supplies omitted API/ingress defaults, and the configured Matter
port supplies the omitted integration URL. An omitted default IPv4 in API or ingress derives from the other component,
matching the original single default-route fact; explicit overrides remain unchanged.
Explicit endpoints remain unchanged.
The default package remains the original unpinned `homeassistant`; an actual
inventory pin is not silently supplied by this public API. Built-in conversation
retains the original pinned Core >=2026.10.2 requirement and active canary.

The deployment preserves environment/unit/system trust admission, the existing
UV prerequisite, packages/account/layout/UV/constraints, legacy retirement before
Python replacement, security verification, configuration, units/ingress/service
state, areas and three simple flows. Custom component installation and built-in
conversation each retain their original handler flush/readiness-reset boundary.
Only notifications pending at a boundary can restart services; later flushes do
not reuse earlier callbacks. Matter import checks and running trust verification
remain after the final applicable handlers. Application checks execute as the
service user and retain raw output only transiently, reporting fixed failure
messages. Their controller ceiling is 3600 seconds; timeout does not prove remote
quiescence or zero effects.

Planning reads the original named metadata prerequisites/selection, without
calling an application API or a conversation model. The legacy metadata search
remains scoped to the configured virtualenv/lib; custom selection returns only
the named registry's domain count. No unrelated registry body or entry ID is
exported. New installation prerequisites defer dependent Python/configuration
inspection until execution; raw plan rows can therefore remain unresolved.

Normal repeat is deliberately **not** described as zero managed work: the original
apt refresh, extra-package resolution, desired-state daemon reload and selected
conversation canary remain actual operations. Read-only status marking describes
managed configuration ownership, not global I/O or background service effects.

### Dry run (`--dry`)

A dry run (`just pyinfra-check homeassistant macmini` in ops-control) lists an
operation as a change only when execution would change something; a converged
host plans no change. Execution is unchanged, including the always-run work above.

- **Deferral only while a prerequisite is planned.** The Python, virtualenv,
  ownership, application, extras, configuration and Custom Conversation
  inspections run while planning, the same read-only host checks execution runs.
  They are deferred (listed as unresolved changes) only while the account or a
  layout directory is planned to change; the Python steps also while a UV
  installation is planned. `pyinfra -y` (no planning) keeps the unconditional
  deferral, so an apply registers exactly as before.
- **Configuration.** The `configuration.yaml` replacements and the
  `secrets.yaml`/`configuration.yaml` templates are checked on the host. While
  planning a template sends only the SHA-256 of the rendered body
  (`content_sha256`, on protected stdin); the host compares it with the file
  and answers only `changed`. No body, credential or digest is printed or
  logged, and a digest payload cannot be written. The stock `secrets.yaml`
  route (no task renderer) composes the body on the host from its protected
  parts, so its planning check sends the same protected payload execution does.
- **Extra packages.** A read-only metadata probe
  (`files/extra_packages_observe.py`, as the service user with the HA
  virtualenv's Python) reports whether the installed packages satisfy every
  spec, its dependencies (markers and extras) and the `--constraint` files. Only
  then is the install planned as no change; anything it cannot decide (an
  option among the specs or constraint arguments, a failed probe) is a change.
  It is also a change while the interpreter, environment, ownership, HA
  application or constraint file is planned to change.
- **Package-list refresh and daemon reload.** The system-package step plans
  only missing packages and the desired-state step only start/enable changes;
  execution still runs `apt-get update` and the desired-state
  `systemctl daemon-reload` first. pyinfra's apt check does not resolve virtual
  packages (the former role's Ansible apt task did), so the system-package list names real
  packages only: `libfreetype-dev` instead of `libfreetype6-dev`, which on
  Ubuntu 24.04 is only provided by `libfreetype-dev` and would otherwise plan an
  install on every run.
- **Read-only checks** (UV verification, environment trust floors, the
  `check_config`/import/LiteLLM validations, API readiness waits and resets,
  pipeline selection and STT waits, running-trust verification, the Traefik
  notice) are listed without a change; they still run while executing.
- **Conditional.** The area registry, the built-in and Custom Conversation
  provisioning and the pipeline reconciliation need the live API (and, for
  conversations, the model canary), which planning never calls: they are
  listed under "Conditional Change". Handlers (systemd reload, Home Assistant
  and Matter restarts, udev reload/trigger) are listed as conditional only when
  one of their triggers is planned to change; an unchanged Matter unit,
  runtime and configuration plan no Matter restart at all.

Notification callbacks (`PythonRuntimeChanges`, `ConfigurationChanges`,
`UnitChanges`, `CustomComponentChanges`, `extra_packages_changed`) report the
planned result before an operation has executed and the completed result after.
A rebuilt virtualenv rewrites its version record although the plan, which sees
the current record, lists the record as unchanged; the rebuild itself is listed.

## Prepared owned application matrix

The owned native fixture (removed on 2026-11-16, see below; last at
[`f7e62e5`](https://github.com/ephes/ops-deploy/tree/f7e62e5b5c2e6b043a0a14825c5dbe83588d643d/tests/integration/homeassistant))
used a disposable public GitHub Ubuntu24 systemd container, sharing its VM kernel.
It was prepared source, not an application or inventory qualification. The
matrix compared the unchanged original role with real installed typed HA 2026.10.2,
a declared2026.10.1 upgrade, Python3.14.8 and Matter8.1.2. Synthetic loopback model,
Wyoming and OTBR peers exercise actual application APIs without hardware or a
real model-provider request. Existing-host prerequisites and every fault/reset
remain explicit; ordinary refresh/reload/canary operations are not called zero
managed work. See the fixture README for privacy, resource and cleanup boundaries.

### Original gathered network input

Prepared inventory composition uses `network_inputs.resolve_target_network`
before deployment to obtain the original kernel route source for
`ip -4 route get 8.8.8.8`. This lookup sends no packet and changes no routes.
Only the original first matching line's `src` fills missing API/ingress facts;
explicit caller values remain unchanged. Missing commands/routes retain absent
facts and do not prove readiness or substitute the SSH/Tailscale address.
The first frozen native fixture supplied its actual guest address explicitly;
that result does not qualify this later target-fact composition by implication.

## Original constraint argument overrides

`runtime.python_security_constraint_argv` preserves the original list passed to
extra-package installs. When omitted it derives from the security-floor flag and
constraints path. `runtime.python_security_constraint_args` preserves the original
command-string suffix for Home Assistant and Matter installs; when omitted it
quotes and joins the effective argv list. Explicit empty overrides remain empty,
and independent overrides remain independent. These inputs do not disable the
separate constraints-file write, security preflight or post-install checks.
Application specifications and the suffix are parsed together with shell-style
quoting, then executed as quoted argv without evaluating shell substitutions.
`tests/test_homeassistant_constraint_overrides.py` keeps the resulting argv
as a golden file; this adds no native or inventory evidence.

The full prepared deployment also forwards `include_files` to the existing
configuration component. Its original six-file default, explicit empty list,
subset and order are retained. Selected stock templates use their original
packaged bytes. Arbitrary controller-template lookup remains a separate original
override gap; this list forwarding does not claim that lookup is implemented.

## Prepared standalone trust maintenance

`trust_maintenance.maintain_homeassistant_trust` implements the original separate
`uv_system_certs.yml` task sequence. It requires enabled management and an existing
acceptable unit, checks the system trust store, writes only the managed drop-in,
restarts with daemon reload only when that file changed, waits for the configured
health URL (HTTP200, certificate validation disabled, original retry/delay), and
verifies the running service. It does not run normal package/configuration tasks.
Health and final running checks execute even when the drop-in is already current;
planning performs only the original unit/store admission. URL/credential/body data
stay protected, and only logical request counts/status leave the health helper.
This is source preparation; owned systemd/native qualification and private command
binding remain separate work. No production restart is performed merely for proof.

The normal integration readiness retry also treats malformed HTTP responses as
failed URI attempts and retries them within the original count. The whole
operation deadline still exits immediately. An owned malformed-status-then200
control reproduces the earlier premature failure and verifies recovery; it
performs no configuration POST and adds no native application evidence.

## Selected Traefik notification

`ingress.reload_handler` defaults to the original `reload traefik config` notice.
It accepts the six original role handler names: `reload systemd`,
`restart homeassistant`, `restart matter server`, `reload udev rules`,
`trigger udev`, and `reload traefik config`. Bare names and the original
`homeassistant_deploy : ` or `local.ops_library.homeassistant_deploy : ` prefixes
select the same handler. A changed route queues it at the existing handler flush;
normal and selected notifications run that handler once at that boundary.
Matter's explicitly selected restart depends on its restart flag, independently
of normal Matter management. Each udev handler remains separately selectable
and respects the udev enable flag. An unknown selector fails immediately after
a changed route, before service-state tasks; an unchanged or disabled route
does not resolve it. This source preparation adds no inventory/native evidence.

## Protected include bodies and lookup timing

`include_rendered` maps selected include names to `SecretStr` bodies supplied
by the controller. An explicit body may replace a stock template or provide a
custom include; names without a body retain the packaged-template lookup. Only
names in `include_files` are looked up; unused mapping entries are ignored so a
controller may reuse one body mapping with different include selections. The
full deployment forwards this mapping to the configuration component.
Resolution happens after the original initial-existence/overwrite guard, so an
existing skipped include does not need an available source template. A selected
missing source still fails when the task needs it. Existing backup, permissions,
replacement notifications and repeat behavior are retained; bodies remain in
protected stdin and are not logged. This is the protected body boundary, with
owned local-file evidence. General private controller-template search/rendering
and native qualification remain separate work.


## Prepared removal

`services.homeassistant.remove.remove_homeassistant` accepts
`HomeAssistantRemoveConfig`. It requires `confirm_removal=True` before any target
probe and a Linux target. All twelve selection flags default to true:
`remove_service`, `remove_traefik`, `remove_udev_rule`,
`remove_matter_ota_provider`, `remove_virtualenv`,
`remove_config_dir`, `remove_data_dir`, `remove_logs_dir`, `remove_bin_dir`,
`remove_site_dir`, `remove_user` and `remove_group`.

The user, group and service name independently default to `homeassistant`. Home
follows the user; site follows home; config/data/logs/bin and both virtualenv paths
follow site. The unit path follows the service name. Explicit paths are retained;
root and traversal paths are refused. The route and udev paths keep the original
fixed defaults. Tests check that the removal defaults are the paths the deploy
writes (the group, which does not follow the user here, excepted).

For the normal systemd unit created by this role, service removal disables before
stopping. A disable failure skips stop; either service failure permits the later
unit removal and daemon reload, matching the original ignored task. The failed
pyinfra operation remains visible in results. Missing/invalid service inspection
also remains a visible ignored failure. The probe retains the original permanent
`is-enabled` interpretation, including static/generated/transient and the special
runtime/indirect/alias cases. SysV fallback and systemd bus-error recovery are not
qualified by this prepared entry point.

Paths are removed in the original order: unit and daemon reload, route, udev rule,
`chip-ota-provider-app` (`matter_server_ota_provider_path`), virtualenv and
compatibility link, then config/data/logs/bin/site. A selected leaf
file, directory or symlink is removed without following the leaf symlink or
creating a renamed backup. Removing site also removes its contents, even if an
individual child flag is false. User removal invokes `userdel -r` when
`remove_site_dir` is true, otherwise `userdel`; failures are fatal and stop group
removal. The group is last. Apart from the OTA provider binary, Matter and OTBR
are outside this removal role.

The route file below `/etc/traefik/dynamic` is removed only while no Traefik
transaction holds its host lock, like every other route writer there.

Tests execute only owned temporary filesystem paths and fake service/account
commands, with separate confirmation, each-flag, ordering, ignored-failure and
repeat checks. An additional controller oracle exercised the actual installed
Ansible systemd module against an owned fake `systemctl` and confirmed successful,
disable-failure and stop-failure ordering. No real service/account removal has
run. Private registration, installed CLI binding and disposable native lifecycle
qualification remain outstanding; this source does not authorize inventory
removal.


## Matter OTA provider (`chip-ota-provider-app`)

With `manage_matter_server`, the deployment installs `chip-ota-provider-app`
(`ota_provider.py`). python-matter-server starts it without a path, from the
`matter-server` unit's `PATH` (which includes `/usr/local/bin`), when Home
Assistant installs a Matter device firmware update. The official container image
ships it; a native install did not, and updates failed with
`FileNotFoundError: 'chip-ota-provider-app'`.

| Field | Default |
| --- | --- |
| `matter_server_ota_provider_version` | `2025.9.0`, the release python-matter-server's Dockerfile pins |
| `matter_server_ota_provider_url_template` | `https://github.com/home-assistant-libs/matter-linux-ota-provider/releases/download/{version}/chip-ota-provider-app-{arch}` |
| `matter_server_ota_provider_checksums` | `x86-64`: `4550df7a…0144e`, `aarch64`: `e068ab6c…aa7e` (sha256) |
| `matter_server_ota_provider_path` | `/usr/local/bin/chip-ota-provider-app` (root:root 0755); only that name in `/usr/local/bin`, `/usr/bin` or `/bin` (the unit's `PATH`) is accepted |

`uname -m` selects the asset (`x86_64`/`amd64` -> `x86-64`, `aarch64`/`arm64` ->
`aarch64`); a host without a pinned checksum fails before any change. A file
with the pinned checksum is kept (only owner and mode are reconciled), so a repeat
run and a dry run change nothing. Otherwise the asset is downloaded into a
private temporary directory, checked with `sha256sum -c`, installed next to the
destination and renamed over it (`mv -T`, so a symlink is replaced, not
followed): a failed download or wrong checksum leaves the old file in place. A
directory at the path is refused. Nothing restarts: the server starts the program per update.

A non-default version needs its own checksums (the model refuses the default
ones). To raise it, take the sha256 of both release assets, set version and
checksums together.

## Matter Bluetooth commissioning (`matter_server_bluetooth_adapter`)

`matter_server_bluetooth_adapter` (default `None`) is the id of the host's
Bluetooth adapter (`0` for `hci0`). When set, the Matter unit starts
`matter-server` with `--bluetooth-adapter <id>`, so the server can commission
a factory-new device itself over BLE (the Matter dashboard's "Commission new
Thread device" / "Commission new WiFi device"), without a phone app. A change
rewrites the unit and restarts the Matter server once. `None` renders the unit
exactly as before (golden unchanged). The service user needs D-Bus access to
BlueZ (the same access Home Assistant's own Bluetooth integration uses).

Thread commissioning also needs the Thread operational dataset in the server.
python-matter-server keeps it only in memory (`set_thread_dataset`), so after
every restart it has to be set again before a BLE Thread commissioning; the
deploy does not do this.

## GPS Timeline and Location Timeline Card

Home Assistant's recorder keeps every entity for the same, global
`purge_keep_days` (10 days on macmini), so it cannot keep years of location
history without keeping years of everything else (on macmini the 613 MB
recorder database is dominated by plug sensors and Fritz!Box device trackers,
while location is about 0.35 MB per 10 days). The custom integration
[GPS Timeline](https://github.com/iamyacin/gps-timeline) records chosen
`person`/`device_tracker` entities into its own SQLite database, and the
[Location Timeline Card](https://github.com/iamyacin/timeline_card) (a fork of
`konewka17/timeline_card` that adds `history_source: gps_timeline`) shows it.

All are optional and off by default (`HomeAssistantDeployConfig.gps_timeline`,
`.timeline_card` and `.apexcharts_card`, `enabled: true` to install; the
Ansible role's `homeassistant_gps_timeline_enabled` and
`homeassistant_timeline_card_enabled`; the ApexCharts card is pyinfra only).
The [ApexCharts card](https://github.com/RomRider/apexcharts-card) draws
history graphs (series from states or attributes, e.g. a thermostat's
setpoint) in dashboards. Since 3.0.0 a card without `layout` uses the
`modern` layout and shows its header with the series states; `layout:
classic` keeps the 2.x look (see upstream's "Migrating from v2"). The
dashboard configuration is not part of the deploy:

| | Pin | sha256 | Installed as |
|---|---|---|---|
| GPS Timeline | tag `0.1.3` (commit `ec10e5a5379d221b470d560229b04eaae3e1fd38`), `https://github.com/iamyacin/gps-timeline/archive/refs/tags/0.1.3.tar.gz` | `1b0347e53e4be580019341d3a2e0af43db27639baac8b1b9caa263c875f09da8` | `config/custom_components/gps_timeline/` (only that subtree of the archive), archive kept in `site/downloads/` |
| Location Timeline Card | release `v2.0.6`, `https://github.com/iamyacin/timeline_card/releases/download/v2.0.6/timeline_card.js` (3,111,406 bytes) | `e955e967be35e6bc24a5473d79f973ff4f62f33585f7a8d235135659fa287ab0` | `config/www/timeline_card.js` |
| ApexCharts card | release `v3.2.0`, `https://github.com/RomRider/apexcharts-card/releases/download/v3.2.0/apexcharts-card.js` (1,791,770 bytes) | `9ecb31ae74bc6d91e0e0457574c920c9aacae019d3ad215935e3d4fa8d2c44d9` | `config/www/apexcharts-card.js` |

A small helper (`files/pinned_assets.py`, run with the system Python) does the
work on the host:

- Every download goes to a temporary file next to its destination and replaces
  it only after the sha256 matches; a mismatch fails the deploy and leaves the
  installed version alone. An already matching file is not downloaded again.
- The integration is extracted from the archive's
  `gps-timeline-<version>/custom_components/gps_timeline/` (regular files and
  directories only; links or paths outside it refuse the archive) into a
  staging directory below `custom_components`, gets the local fixes listed for
  that archive's sha256 in `GPS_TIMELINE_PATCHES` (exact text replacements with
  an expected count; a count that differs fails the deploy and keeps the
  installed version), then the stamp `.ops-pinned-version` (`<version>
  <sha256>`, plus ` patch:<digest>` when fixes apply), owner `homeassistant`, 0755/0644,
  and then replaces the old component directory as a whole; when that swap
  fails the old directory is put back (should even that fail, it stays as
  `custom_components/.ops-ha-old-*`, which Home Assistant ignores). A matching
  stamp makes a repeat a no-op. The former Ansible role wrote the same stamp, so either
  tool sees the other's install as current.
- Local fix (since 2026-12-03, `0.1.0-beta.3`): config entries whose
  optional places/activity entity is unset store `None`, and
  `entry.data.get(key, "").lower()` then raised `AttributeError` on every
  entity registry update (`_find_entry_for_entity`), so a renamed entity was
  not followed. Upstream fixed `__init__.py` in 0.1.0; for `0.1.2` and `0.1.3` the fix
  reads `(entry.data.get(CONF_ENTITY_ID) or "").lower()` only in
  `services.py` (`_find_entry`). On a version bump the fix falls away with
  the old sha256, so check upstream again.
- The cards are `timeline_card.js` and `apexcharts-card.js` (owner `homeassistant`, 0644) in `www/`
  (owner `homeassistant`, 0755). The file name stays the same across upgrades;
  the dashboard resource carries the version (`/local/timeline_card.js?v=2.0.6`,
  `/local/apexcharts-card.js?v=3.2.0`); resources are registered in the UI
  (or its websocket API), not by the deploy.
- Home Assistant restarts (through the normal pending restart) only when the
  integration or the card changed. It serves `/local` only when `www/` existed
  at startup; the first install's restart covers that.

The integration is configured in the UI (config flow, no YAML and no pip
requirements; it needs Home Assistant 2026.11.0 or newer). Nothing here writes
`configuration.yaml`, `automations.yaml` or `scripts.yaml`, `overwrite_config`
stays off, and the recorder keeps its 10 days. The integration's data, the
SQLite (WAL) database `config/gps_timeline/gps_timeline.db`, is never deleted
or written by the deploy; the [backup](#backup-and-restore) copies it with
`sqlite3 .backup`.

After the first deploy the owner sets it up once in the UI:

1. Settings → Devices & services → Add integration → GPS Timeline, entity
   `person.jochen_wersdorfer`, maximum accuracy left at the default 100 m.
2. Developer tools → Actions: `gps_timeline.backfill` with
   `entity_id: person.jochen_wersdorfer`. This imports what the recorder still
   holds (10 days), so it has to run before the oldest days are purged.
3. Settings → Dashboards → Resources → add `/local/timeline_card.js?v=2.0.6`
   as a JavaScript module.
4. A card `type: custom:location-timeline-card` with
   `entities: [person.jochen_wersdorfer]` and `history_source: gps_timeline`
   (card v2 needs Home Assistant 2026.10 or newer and no longer loads with
   `entity: <one id>`).

Upgrade: change version and sha256 together (a version without its sha256 is
refused); for the card also bump `?v=` in the dashboard resource. Card 2.0
moved per-entity options into `entities` and dropped `colors`,
`map_appearance`, `map_tile_url` and `update_interval` (upstream
`upgrading-from-v1.md`). After deploying 2.0.x over 1.x, a UI step is
required: in every dashboard card replace a scalar `entity: <id>` with an
`entities:` list (`- entity: <id>`), move a top-level `places_entity` onto
the `entities` entry of the tracker it belongs to (`places_entity:
<sensor>`; check each sensor's tracked entity, since 1.x matched Places v2
sensors by tracker, not by list order), and
set the resource to `?v=<version>`.
Until then the card shows an error instead of the map. GitHub tag
archives are usually but not guaranteed byte-stable: if the archive's hash
drifts for the same tag, compare its contents with the tag's commit instead of
loosening the pin.

Tests run the helper on synthetic archives (install, repeat, upgrade, checksum
mismatch, unsafe members, metadata drift, a missing account) and the real
pyinfra operations twice on the local connector: the first run installs and
asks for a restart, the second changes nothing and asks for none. Neither
upstream artifact nor a real Home Assistant was used.

## Backup and restore

`services.homeassistant.deploy_homeassistant_backup` (`HomeAssistantBackupConfig`)
and `deploy_homeassistant_restore` (`HomeAssistantRestoreConfig`) port the
`homeassistant_backup` and `homeassistant_restore` roles with their defaults.
Each runs as one bash script on the host (`files/backup.sh`, `files/restore.sh`),
so the roles' block/always/rescue structure keeps its meaning.

The manual commands `just backup homeassistant` and `just restore homeassistant`
share an exclusive host lock at `/run/ops-deploy-homeassistant.lock`. A competing run exits immediately.
Retry after the backup finishes copying live files or the restore finishes
verification, any rollback and cleanup. Packing and fetching a snapshot can
continue after the lock is released. Restore dry runs use their own staging
directories and can validate archives while the lock is held. The Echoport
runner uses the same live sources without taking this lock. Schedule Echoport
backups and restores outside manual runs that copy or change live files.

A backup is `<root>/<prefix>-<timestamp>` (default `/opt/backups/homeassistant`,
`root:root 0700`) with `config/` (the recorder database as a `sqlite3 .backup`
copy, three attempts with `.timeout 30000`; the live file and its `-wal`, `-shm`
and `-journal` sidecars are excluded from the rsync; the same for each database
in `config_sqlite_databases`, paths below the config directory, by default GPS
Timeline's `gps_timeline/gps_timeline.db`, excluded anchored to its path and
skipped while it does not exist), `data/`, `logs/`, the Thread state (`/var/lib/thread`) and the Matter
storage and chip factory directories when they lie outside the data directory,
the unit as `homeassistant.service`, the route as `homeassistant.traefik.yml`,
`metadata.yml` and `manifest.sha256`. It is packed as `<dir>.tar.gz` (`0600`)
with the directory as its only top-level entry and fetched to
`~/backups/homeassistant` (`0700`). Existing archives in the root are tightened
to `0600`. Home Assistant keeps running, as with the role. `required_mount`,
`retain_count` and `retain_days` work as for the other lifecycle ports
([local backups](../concepts/local-backups.md)).

Backup requires both the config and data source directories. Missing optional
logs, Thread and separate Matter directories are omitted. Matter storage below
data travels in the data tree. The snapshot records the names of copied trees
that were empty in the top-level `empty-directories` file. Restore synchronizes
a populated tree or an explicitly recorded empty tree with `--delete`. An
absent tree or an empty directory in an older archive leaves the corresponding
destination contents alone, including during rollback. Restore creates missing
config, data and log directories for the services. If a tree selected for copying overlaps
an existing destination to preserve, preflight stops before touching services. The `extra_paths` metadata lists
configured paths and supplies no evidence that a source was present.

With checksums enabled, the backup hashes every regular payload file, including
nested files named `manifest.sha256`. A listing, sort or checksum failure stops
the backup before packing. Restore checks the entries recorded in the archive's
root manifest and refuses a malformed line or a NUL byte in it. Older archives
can omit nested files of that name.

A restore accepts a named archive or `latest`. The latter selects the newest
non-hidden regular `*.tar.gz` file directly in the search root by modification time,
skipping symlinks. Ties go to the last filename in byte order. With
`check_disk_space` enabled (default), it checks that staging has room for the
uncompressed archive contents before extracting into
`<staging_dir>/<archive>-<timestamp>.<random suffix>`. It requires exactly one snapshot
directory with `config/` and `data/` (logs and the Thread/Matter directories
selected for restore are optional; each present one a real directory, not a symlink), the metadata fields
`timestamp`, `host`, `config_path` and `data_path`, a matching backup host
(`enforce_host_match`) and a valid checksum manifest. After extraction the
site filesystem must still have `disk_space_multiplier` times the archive
content size free (default 2). A dry run stops there. The staging directory must be a plain directory (never a
link) and each run extracts into a new subdirectory. For a live restore the script
records which managed units are active or starting (including automatic restarts), then stops
Home Assistant, the managed Matter server and the managed Thread agent before
copying any state. If a unit is deactivating, retry once it has stopped or
restarted. A managed unit that systemd could not start again (masked, a broken unit
file, or running although the file is gone) ends the restore at this point. The interruption includes the time to copy the site to
`<site>.pre-restore-<timestamp>` and the Thread/Matter directories selected for copying
and system files to its `.extra` sibling. If a stop or safety copy fails, the
script leaves live files in place and resumes previously running services.
Only a complete safety copy can be used for automatic rollback.
The restore rsyncs `config`, `data` (both required)
and `logs` and the included Thread/Matter directories back with `--checksum --delete`,
optionally restores the unit and route (`restore_system_files`, default off), fixes
the site's ownership, starts the services in the role's order and waits for each
to become active, with an optional HTTP health check (`verify_http`, default off).
Comparing file contents also catches changes with the same size and timestamp.
The extra reads can prolong downtime for large trees.
The staging directory always goes; the safety snapshot goes after success.
Because `config` is restored with `--delete`, a database's stale `-wal`/`-shm`
files go with it, and restoring an archive taken before GPS Timeline was
installed removes `config/gps_timeline`.

Deliberate differences from the roles:

- `metadata.yml` is valid YAML. The former role rendered its `extra_paths` list onto the
  key's line (`extra_paths:  - name: "thread"`), which no YAML parser reads, so the
  role's own restore cannot parse its archives. The restore here checks the fields
  and the host line by line and can restore archives from the former role.
- The former role rolled back only after a failed verification and only the site. Here a
  failure while the files are copied rolls back too, the rollback also puts back
  the Thread/Matter directories, unit and route the restore overwrote (removing
  what did not exist before), works without the unit, and restarts only services
  that were active or starting before the restore (a Matter server that was
  stopped is stopped again after Home Assistant pulled it in). If a rollback step
  fails, recovery continues and the output identifies the path or service to repair.
  If Home Assistant, the Matter server or the Thread agent refuses to stop, the
  rollback copies no state back (neither the site nor a Thread/Matter directory),
  since the running unit may still write there; it still restores unit and route
  and starts the units, and reports the skipped paths. Recover them by hand from
  the kept snapshots. The rollback compares file contents
  (`rsync --checksum`), so a changed file with the old size and mtime is put back too.
  Both safety snapshot paths are printed and retained. With `cleanup_after_rollback`
  enabled they are removed only after file recovery and confirmation that each
  required unit is active.
- The backup leaves the live database's `-wal`/`-shm`/`-journal` files out next
  to the `.backup` copy (the role copies them, which can pair the copy with a
  newer write-ahead log).
- The role resets an existing `homeassistant` account's shell to
  `/usr/sbin/nologin` (the deploy sets `/bin/bash` again). Here the restore only
  creates a missing account, and a dry run changes no account.
- A missing archive is not uploaded from the controller cache; copy it to the
  search root first. Only archive names below the search root are accepted, not
  absolute paths.
- A restored route waits for no Traefik transaction, like every route writer. So
  does the deploy's route write (stock or selected template), when it changes the
  route.

Tests check the planned settings with the fake connector and run both scripts end
to end in a temporary tree (GNU tools, as on the Linux targets): backup contents
and archive layout, restore and service order, a role-written archive, rollback
after a failed health check (with a locked route, a failed auxiliary start, a unit
that refuses to stop and a same-size changed file), dry run, host mismatch and a
bad checksum. No real Home
Assistant backup or restore has run with this code.

## Protected lazy controller-template callbacks

`HomeAssistantDeployConfig.with_template_renderers(include=..., ingress=...)`
returns a copy with private controller callbacks. Their context is absent from
config repr, model fields and serialization, and survives ordinary model copies
such as target network fact resolution. The original config remains unchanged.

The include callback receives the selected filename only after the original
initial existence/overwrite guard. Its protected `SecretStr` result is cached for
that selected task across plan/execution regeneration, keeping a single original
render result rather than changing generated metadata between phases. Disabled
include management and skipped existing files never invoke it. Explicit
`include_rendered` entries take precedence; absent callback/map entries still use
the packaged stock renderer. Ingress accepts a protected zero-argument callback,
invoked only when enabled; explicit `ingress_rendered` still wins.

Owned filesystem checks cover guard timing, one selected render, exact protected
bytes, explicit-body precedence and no body in logs. Full composer checks verify
lazy forwarding and serialization isolation. The private controller must supply
its original Ansible action and effective variable/fact context; these public
callbacks do not load inventory, templates, secrets or a new rendering provider.
Native qualification and private registration remain separate.


## Protected transport and privilege inheritance

Home Assistant's direct protected inspection/protocol calls use
`transport.run_protected_command`. The helper follows pyinfra's fact argument
resolution: explicit connector overrides, current operation, deploy context, host
data, then config. It retains sudo/su identity, environment, shell, PTY and timeout
settings. An explicit false sudo override remains false. Each caller keeps its
existing command, protected stdin, timeout and result/error interpretation.

Both input and output printing stay disabled even when verbose fact logging is
selected; the helper does not toggle shared state output settings. Unsupported
connector overrides, including attempts to enable body printing, fail before the
connector. It uses the already selected host connector and does not substitute
an SSH identity or modify inventory. Native regular operations continue through
pyinfra's standard executor.

Actual SDK config/host/deploy/operation precedence and a full decorated
operation-to-security-reader-to-fake-connector chain are covered without running
SSH, sudo or host changes. The exact previous reader reproduced a missing sudo
argument under a sudo-enabled config; the repaired reader forwards that setting.
Existing protocol failure tests now give their controlled connectors a real SDK
host context. These controls qualify source forwarding and privacy; nonroot
inventory execution still requires separate native/CLI qualification.

The revised owned run passed original bootstrap but exposed an auto-restarting
Matter prerequisite. The single owned diagnostic identified a missing
`libnl-route-3.so.200`; the fixture image now declares Ubuntu `libnl-route-3-200`
as pre-existing OS state. Original role and production resources are unchanged;
this does not establish any live host's package provenance. A bounded original
CHIP resolver/CDLL oracle records installed dependency identity before readiness.
The frozen entry now returns to the original current/upgrade matrix, requiring
this native-load proof and bounded Matter readiness/startup evidence before any
selected or typed phase. The matrix requires stable Matter PID/restart
count and port readiness before selected phases, retaining all strict snapshot
comparisons. Neither the diagnostic source nor local tests constitute native
application or inventory qualification.


## Qualified interpreter correction and next application candidate

Owned run41151886038 qualified the exact84168 interpreter correction: explicit
service-home UV discovery, completed SDK failure accounting, cold install and
repeat, and preservation of install change history after a successful retry.
The original command oracle shows that Ansible does not always choose HOME; the
explicit service-home cwd is an intentional correction. Successful owned cleanup
and all972 installed resource bytes were verified. No application phase ran.

The next composed matrix preserves current public peer resources, later original
context/override/lifecycle helpers and the exact native-qualified interpreter.
Its original role source is immutableb43028a9483bd23dfaef9bd41123fbaa217c2e19,
with the four STT/TTS prefix-regex corrections and live entity registry readiness.
The bounded original-only repair passed in run41161928127; the matching typed
repair retains original task/selection controls. Full44 current/upgrade application qualification,
remaining faults/lifecycles and ordinary private binding remain open.

### Live Assist registry selection

Automatic Wyoming STT/TTS selection now reads enabled entities through the
authenticated live registry, retaining entry, platform and domain matching.
Home Assistant delays persistence, so saved entity files are not readiness
evidence. The original role and typed path use the same read-only protocol
helper; selected identifiers and credentials remain in protected process memory.
Explicit current standalone settings still require no API call. Automatic
settings perform a read-only lookup even when the selected pipeline is current.
STT readiness keeps the configured retry/delay limits and excludes disabled
entities. Planning performs no application query. This source repair does not
qualify the remaining native matrix phases or the separate observed HA restart.

Entry identity retains the original precedence: the preceding Wyoming flow ID,
then the saved config-entry host/port/domain match. The supported live entry API
does not expose endpoint data. Missing both identity sources remains the original
unresolved-selection failure; no title or unrelated-entry guess is introduced.
Live entity readiness fixes the demonstrated stale entity-store failure, without
claiming that every saved identity is authoritative for an external concurrent edit.

Automatic discovery reuses the existing cached API readiness before its live
query and the configured retry/delay budget for matching enabled entities. The
WebSocket connection honors the existing certificate-validation setting.


The next full current/upgrade candidate preserves the Reader7c resources and
finite OTBR flag correction139 along with typed live readinessbe452. Its original
b430 role passed owned original00→01 with enabled live engines, unchanged HA PID,
no restart and successful cleanup. That bounded result ran no typed phases and
does not resolve the previous upgrade34 PID/readiness failure. Final shared
artifact/native and ordinary private wrapper qualification remain required.


The owned49af full matrix reached phase32 in both cases but failed phase 34 after
a process-ID change during the expected missing-STT fault. The frozen322f
current-only diagnostic preserved the exact00→34 history and collects bounded
systemd/cgroup/PID1-manager metadata without reading application/model/audio
bodies or changing limits/readiness. It stops before35 and does not qualify the
remaining phases, actual inventory or the ordinary private caller.


That run41166332402 observed HA application exit100 near303seconds, an automatic
systemd restart and no observed cgroup OOM events. HA 2026.10.2 source stages new
HTTP YAML settings as a five-minute trial; without explicit user confirmation it
restarts into stable settings. Actual original-class controls reproduce this
behavior, but the failed run did not capture HTTP state. A new current-only
diagnostic therefore performs unchanged original00/bootstrap/onboarding and one
read-only `http/config` projection, then stops before original01/peers/typed work.
Only fixed slot/error enums and boolean status/port comparisons are retained,
never HTTP settings or private digests. No promotion, wait or readiness change is
authorized by this source preparation; confirmed existing-host baseline versus
incomplete fixture onboarding remains a separate decision after observation.

The read-only39f run41169358743 then observed pending10020 with a rollback deadline
and stable/default8123, without selected/typed work or promotion. The restored
full matrix completes only that known synthetic existing-host setup: API200 and
user/token onboarding, exact original schema/source validation and whole pending
configuration equality, one explicit original confirmation, then stable10020/no
pending/no deadline. Unexpected states fail before the write; later failures keep
attempt accounting. All comparisons stay in RAM and only finite status is retained.
Both current/upgrade keep the full fault matrix, strict comparisons and limits.
This fixture-only operator action changes no production deployment behavior; the
1063-resource candidate also preserves the published6ed Notifier peers.


### Custom Conversation compatibility repair

The default 1.7.0 release removes obsolete HA LLM API references that prevent
1.6.1 options forms from opening on HA 2026.10. Known version-only 1.6.1 overrides
retain the old checksum; explicit version/checksum/URL overrides still win.
Both releases share the verified default instructions text; unknown versions
with empty instructions retain the existing refusal, while explicit instructions
keep their custom-version path. The 1.7.0 helper leaves absent ignored-intent lists
to the actual form schema default and preserves explicit empty/operator lists.
Legacy/custom versions keep their original submission behavior. Real options
flows and canaries, partial-effect reporting and timeouts remain unchanged.

The prior d825 full matrix remains failed at 35 after successful HTTP baseline
confirmation and phase 34 recovery. Paired original classes/forms and full-module
imports prove this source repair; final Linux real-HTTP canary, full matrix and
ordinary private/inventory qualification remain separate requirements.

For the exact official 1.7.0 archive, the public installer applies the same
`ignored-intent-names-v1` helper as the original role. Only the ignored-intent
selector accepts custom names, preserving the full exclusion policy for intents
that are not registered yet. Candidate archive/source hashes are checked before
replacing an installed tree. Patch identity and desired file hash join the stamp;
installed patch drift selects normal reinstall, while a correct repeat performs
no extraction, patch or restart. Explicit old/custom archive pairs are unchanged.


### Prepared selected original task callbacks

The separate normal-context source preparation extends protected rendering to
configuration, secrets, includes, HA/Matter units, udev, the UV trust drop-in and
Traefik. Direct stock callers retain their existing branches. Selected custom
templates use the protected file operation and its actual changed result, so
reload/restart notifications continue to depend on completed writes. Existing
include/configuration guards still precede template evaluation.

The normal controller receives the actual SDK planning/execution stage. Original
UniFi/stat/include task inputs are captured at their declared prewrite boundaries;
a later execution or early udev render cannot reuse planning facts. Custom
includes are rendered afresh in execution rather than cached across those stages.
Original stat checksums and body-derived values remain in protected RAM only.

Custom UV trust templates use the original command task's template lookup and
mode-specific expected digest. Attaching task callbacks with managed UV trust
requires the paired digest callback before operations are registered. Task
callbacks supersede legacy include/ingress callbacks and cannot be combined with
explicit rendered bodies. Both trust checks force non-PTY transport, and original
preflight lookup failures expose a fixed error. Only the protected digest travels over stdin;
the original host check program remains byte-identical, with its existing
missing/mismatched-drop-in refusals. Stock callers continue using the stock digest.
This callback preparation is not part of the frozen compatibility native
full-matrix run and is not yet independently reviewed or qualified for adoption.

## Golden host files

`tests/test_homeassistant_golden.py` keeps the files this deploy writes to a
host byte for byte under `tests/golden/homeassistant`: both units,
`configuration.yaml`, `secrets.yaml`, the six include files, the Traefik
route, the uv system-certificates drop-in and the udev rule, recorded from
synthetic inputs when they still equalled the retired `homeassistant_deploy`
role's output. A change to one rewrites that file on the next deploy (and
restarts Home Assistant or Matter); record an intended change with
`OPS_DEPLOY_UPDATE_GOLDEN=1` and review the diff. The prepared Assist pipeline
definitions (`golden/homeassistant/pipelines`) and the uv install argv
(`golden/homeassistant/install-argv.json`) are kept the same way. The owned
application matrix (`tests/integration/homeassistant`) bootstrapped its guest
with the original role and alternated role and typed runs; it was removed on
2026-11-16 with the last Ansible use in ops-deploy. A matrix that bootstraps
with the typed deploy instead has not been built.
