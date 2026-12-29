# Mail backend

`MailBackendConfig` / `deploy_mail_backend` provision the original Postfix,
Dovecot, OpenDKIM, SQL maps, Sieve and vmail role. PostgreSQL must be installed
and running with its existing local postgres administrative connection. The
narrow mail foundation creates only a missing login role/database and preserves
existing database/schema ownership and grants. It conditionally reconciles the
requested SCRAM credential and preserves a matching verifier. As in the original
role, the mail login receives any missing CONNECT/CREATE/TEMPORARY database
privilege and SELECT on every relation in schema `public`, including relations of
other applications in that database (such as PostfixAdmin's administrator
tables); existing privileges are never revoked.

Pass `SecretValues` keys `postgres_password` and `relay_password`, and
`initial_user_password` when `initial_user` is set. Each must be nonempty and
free of CR, LF and NUL. `postgres_password` must also contain no whitespace,
`\` or `#` and must not start with `'`: the packaged `dovecot-sql.conf.ext`
writes it unquoted into libpq's connect string (`connect = host=… password=…`),
where whitespace ends the value, a backslash escapes the next character and a
leading `'` starts a quoted value, and Dovecot's config reader cuts the line at
a `#`. The deploy refuses such a password before touching the host and without
printing it. The rule is deliberately broader than what breaks a login (for
example a `#` after a quote, or non-ASCII whitespace, can still work), so a
working password can be refused and then needs rotating first. Set `domains`,
`hostname`, TLS certificate/key paths and
mail storage paths explicitly for your environment. The default `schema_mode`
is the legacy role schema; `postfixadmin` uses the existing upstream application
schema. The API does not install or bootstrap the PostfixAdmin application.
In legacy mode both sides of a `postfixadmin_domain_aliases` mapping must be
hosted `domains`, and `forward_aliases` are refused (they need the PostfixAdmin
schema, as the role asserted). The packaged SQL maps name no port, so only
`postgres_port` 5432 is accepted. When declarations overlap (initial self-alias,
required aliases, forwards, domain-alias expansion), the last one in that order
wins, as the role's sequential writes did, and each address is written once. Dovecot always listens on implicit-TLS IMAPS (993) with
`ssl = required`; `tls_enabled` toggles Postfix TLS only, as in the role.

Ordinary domains, initial mailbox and declared aliases are insert/conditional
update operations. Existing hashes, SQL timestamps and unowned rows remain
unchanged when current. There is no catalog pruning. PostfixAdmin's `ALL`
pseudo-domain and `domain_admins` mappings belong to the web application. Existing
DKIM keys remain unchanged; only missing declared keys are generated. Sieve
compiles only when missing, changed or not newer than its script (as after a restore from an archive with whole
seconds; Dovecot would try to compile it at each delivery and cannot write there). Map-only changes retain reload semantics.

The six role-owned SQL SELECT definitions are compared through PostgreSQL's own
parser using unique, connection-local temporary views in a bounded transaction.
**Check/dry-run also performs these transient PostgreSQL catalog validation
writes**, followed by rollback/close. They are not read-only or physical-zero
work. No persistent candidates/cache objects are created; permanent OID, owner,
ACL and row contents are retained when current. TEMP permission failure refuses
validation rather than changing grants for the probe.

Dovecot validation expands referenced files (`doveconf -n -x`) so missing TLS
material is rejected before any daemon restart. Expanded output stays captured
in memory and is never logged.

Initial-mailbox management supports the selected `SHA512-CRYPT` scheme; other
selectors are refused during typed preparation rather than silently ignored.
The initial mailbox accepts qualified SHA512-CRYPT verifiers before interpreting
Dovecot's mismatch status. Malformed, unsupported, tool-failure or timeout state
refuses password/row mutation. Valid matching hashes retain their original bytes.
The native Dovecot interface receives the stored verifier as a subprocess
argument; plaintext remains on stdin and captured diagnostics never emit either.

`local_delivery_clients` is a separate port-25 local-destination-only access
contract. It does not grant the outbound relay permission of `mynetworks`.
Submission requires TLS/authentication and retains sender/login binding.
Postfix answers `VRFY` with 502 (`disable_vrfy_command = yes`, fixed in
`main.cf`, not a variable): no client needs it, and it would let whoever
reaches port 25 test addresses one by one.

These APIs translate the existing role variables and packaged templates. Package
operations ensure presence; an installed package is not opportunistically upgraded.
There is no remove/restore lifecycle in these deploy functions.

Configuration and credential mutations remember restart/reload intent before the
first known write in a root-owned 0600 service-specific marker under
`/var/lib/ops-deploy/mail-core`. Validation failure can leave changed files on
disk while the running daemon still uses its old configuration. A later ordinary
deploy revalidates and performs the owed restart even when file bytes already
match. Markers clear only after all owned validation and service health checks
succeed. This is recovery of restart intent, not transactional rollback.
Unknown credential/tool state refuses mutation; it never means “change password.”
Existing unrelated daemons, mail/queue contents and current CA trust remain owned
by their existing services. Plaintext credentials use protected stdin, never argv
or environment; fixed diagnostics do not disclose secrets or stored verifiers.


## DKIM signed header fields

`opendkim.conf` sets `SignHeaders` to libopendkim's default list (OpenDKIM
2.11: From, Reply-To, Subject, Date, To, Cc, Resent-Date, Resent-From,
Resent-Sender, Resent-To, Resent-Cc, In-Reply-To, References and the seven
List-* fields of RFC 2369/2919; that is RFC 6376 section 5.4.1's list plus
Resent-Sender) plus `List-Unsubscribe-Post`. RFC 8058 section 4 requires a valid
DKIM signature over both `List-Unsubscribe` and `List-Unsubscribe-Post` for
one-click unsubscribe; the default list signs only the first. Each field is
signed when the message carries it, so ordinary mail keeps exactly the fields
it was signed with before (Message-ID, MIME-Version, Content-Type and Sender
remain unsigned, as with the default list). An explicit `SignHeaders` replaces
the default list instead of extending it, which is why the line repeats every
default field. `OversignHeaders` stays `From`: an oversigned field enters `h=`
even when the message lacks it, so oversigning List-* would break the
signature of any post a mailing list relays with its own List-* fields.

`tests/test_mail_backend_opendkim.py` checks the rendered line on every run.
Its signing test is skipped unless `MAIL_BACKEND_OPENDKIM_DOCKER_CONTAINER`
holds the full ID of a running container named
`ops-deploy-mail-backend-opendkim-20261209`, labelled
`ops-deploy.fixture=mail-backend-opendkim`, with `--network none`, not
privileged, no added capabilities and no mounts, ports or devices. Build and
start it (any Docker host; the image needs the network once for `apt`):

```bash
printf 'FROM ubuntu:24.04\nRUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends opendkim opendkim-tools openssl miltertest python3-dkim && rm -rf /var/lib/apt/lists/*\n' \
  | docker build -t ops-deploy-mail-backend-opendkim:20261209 -
docker run -d --init --network none --name ops-deploy-mail-backend-opendkim-20261209 \
  --label ops-deploy.fixture=mail-backend-opendkim ops-deploy-mail-backend-opendkim:20261209 sleep infinity
MAIL_BACKEND_OPENDKIM_DOCKER_CONTAINER=$(docker inspect -f '{{.Id}}' ops-deploy-mail-backend-opendkim-20261209) \
  uv run pytest tests/test_mail_backend_opendkim.py
```

The test makes a throwaway 2048-bit key below `/srv` in the container (OpenDKIM
refuses keys below the world-writable `/tmp`), runs the milter twice, once on
the rendered `opendkim.conf` and once on the same file without its
`SignHeaders` line, each with only its paths, socket, PID file and daemon
handling moved, and drives it with `miltertest`. dkimpy verifies every
signature against that key. It asserts that the baseline signs
`List-Unsubscribe` but not `List-Unsubscribe-Post` (the gap), that the rendered
configuration signs each of the two exactly once in a newsletter message, and
that a Django error mail and a control message carrying every default field get
the same `h=` from both configurations. Run on 2026-12-09 with Ubuntu 24.04's
`2.11.0~beta2-9build4`, the package installed on the backend.

## Dovecot and the clock at boot

Dovecot kills its processes and restarts when the clock jumps backwards
(macmini, 2026-11-16: two boots with a backwards jump while
`systemd-timesyncd` could not reach its server). The deploy writes
`/etc/systemd/system/dovecot.service.d/10-time-sync.conf` with
`ExecStartPre=-/usr/bin/timeout <dovecot_time_sync_wait_seconds>
/usr/lib/systemd/systemd-time-wait-sync`: at each start Dovecot waits until the
kernel clock is synchronised, at most that long, and then starts anyway (the
`-` ignores the timeout). `systemd-time-wait-sync.service` itself has no start
timeout, so the drop-in does not order Dovecot after it. On a synchronised
host the wait returns at once. A changed drop-in only reloads systemd: whenever the deploy
writes or removes the file, and whenever systemd's loaded unit is not the
wanted one (`systemctl show -p DropInPaths -p
ExecStartPre dovecot.service` must list this drop-in and, with the wait on,
the wanted `timeout` line; without the wait it must not list the drop-in; a
failed probe also reloads). So a reload an earlier run owed is done too; with
the wait off, a wait an administrator configured in another drop-in does not
count as this one; it takes effect at Dovecot's next start. The deploy stops
if the wait binary is not an executable regular file. Tests: `tests/test_mail_backend_dovecot_time_sync.py`.

## Dovecot and the mailboxes' filesystem

`/etc/systemd/system/dovecot.service.d/10-mail-storage.conf` holds
`RequiresMountsFor=<vmail_path>`: Dovecot starts after the filesystem with the
mailboxes and does not start without it, for example when an optional
(`nofail`) disk is missing at boot. Postfix runs on and keeps the mail in its
queue until Dovecot is back. Where `vmail_path` is on the root filesystem the
line changes nothing. A changed drop-in only reloads systemd, also when an
earlier run still owes the reload; Dovecot is not restarted. Tests:
`tests/test_mail_backend_dovecot_storage.py`.

## Rspamd learns from the user (IMAPSieve)

`spam_learning_enabled` (default `false`) lets Rspamd's Bayes classifier learn
from what users do in their mail clients. A message copied or moved into
`spam_junk_mailbox` (also an IMAP `APPEND` there) is learned as spam; one moved
out of it is learned as ham, unless it goes to a mailbox in
`spam_learning_ignore_mailboxes` (default `Trash` and `Deleted Messages`:
deleting a message out of Junk says nothing about it; a copy within Junk is
never ham). Add other trash or spam folders there too, such as the
`[Gmail]/Trash` and `[Gmail]/Spam` folders of a Gmail import: moving spam
from Junk into them would otherwise teach Rspamd that it is ham. These names
may contain brackets; the Junk name must be a plain name. Delivery into Junk by
`spam_to_junk_enabled` (LMTP) does not count: only IMAP actions do.

The deploy writes `/etc/dovecot/conf.d/95-spam-learning.conf` (the `imap_sieve`
plugin for IMAP, `sieve_imapsieve` and `sieve_extprograms`, the two IMAPSieve
rules), two global Sieve scripts in `spam_learning_sieve_dir` (default
`/etc/dovecot/sieve/learn`, root-owned and precompiled with `sievec`: Dovecot
runs them as the mail user, who cannot write a compiled copy there) and the
pipe program `rspamd-learn` in `spam_learning_bin_dir` (default
`/usr/local/lib/dovecot/sieve-pipe`). The `pipe` extension is enabled only for
global scripts (`sieve_global_extensions`), so users' own Sieve scripts cannot
run programs. `sievec` compiles every script as a personal one and does not
know those extensions, so the deploy compiles the two scripts with a throwaway
configuration (a temporary file that includes `/etc/dovecot/dovecot.conf` and
adds `vnd.dovecot.pipe` and `vnd.dovecot.environment` to `sieve_extensions`).
Dovecot itself never reads it. `rspamd-learn` sends the message to the Rspamd controller at
`spam_learning_controller` (default `127.0.0.1:11334`) with `rspamc learn_spam`
or `learn_ham`; the controller accepts learning without a password from its
`secure_ip` addresses (Rspamd's default: loopback). A fixed outcome
(`learned`, `already-learned`, `skipped` when Bayes already rates the message
that class with high confidence and Rspamd's learn condition declines it,
`failed (exit N)`) goes to syslog under the tag
`rspamd-learn`, never rspamc's own output, which can name the message; a
failed learn never fails the user's move.
Learning a message again as the other class makes Rspamd unlearn the first one.

Any change to these files restarts Dovecot with the rest of its configuration,
validated by `doveconf -n`. Each of the four text files carries the line
`# Managed by ops-deploy: mail_backend spam_learning`. With learning enabled,
an existing file at one of these paths without that line stops the deploy
before anything changes, and so does a compiled script (`.svbin`) without
its source; with it disabled (the default), the deploy removes
only files with that line (and the compiled copies of such scripts) and
leaves everything else, also an IMAPSieve setup of the administrator's own.
With learning enabled, the Junk and ignored mailbox names must be plain names
(letters, digits, space, `.`, `_`, `/`, `-`). With `spam_to_junk_enabled`, the Junk
mailbox name may not contain `"` or `\`.

## Local tests of the mail host scripts

The nspawn harness in `tests/integration/mail_core/` runs the mail stack
against real Postfix, Dovecot and Rspamd; it runs only as a manual GitHub
workflow. These tests run with the ordinary suite, without Docker or a host,
and leave the host scripts' bytes untouched:

- `tests/test_mail_postfix_scripts.py`: `_mail_postfix/files/mail_postfix_maps.py`
  (map source lines, duplicate keys, check/apply against a fake `postmap` on
  `PATH`, a refused symlinked source, the restart marker written before
  compiling and only under `/var/lib/ops-deploy/mail-core`) and
  `mail_postfix_health.py` (the master PID and `/proc/<pid>/exe` check).
- `tests/test_mail_spam_controller.py`: `mail_spam/files/mail_spam_controller.py`
  with `check`/`encrypt` patched (existing file, path and password validation,
  a verifying hash kept, a new one only when none verifies). Failures print
  only the fixed "protected details withheld" line.
- `tests/test_mailgun_http_archive_host.py`: the relay's HTTP mirror transport
  with a fake `curl` (the Python rollback warns and continues, the Rust
  implementation stops, a partial upload is removed, stdin is read first).
- `tests/test_mail_backend_sql_render.py`: the six `postfix/sql/*.cf` lookups
  and `dovecot-sql.conf.ext` in both `schema_mode`s against
  `tests/golden/mail_backend`. The synthetic database password appears only in
  these protected files, the relay password only in `relay_password`. A fake
  deploy checks that each of them is installed only through `secret_file`,
  with its group and mode, and that the `postgres_password` refusal above
  comes before any host fact or operation.

## Example

```python
from ops_deploy.core.secrets import SecretRef, SecretValues
from ops_deploy.services.mail_backend import MailBackendConfig, deploy_mail_backend

config = MailBackendConfig(
    domains=("example.test",),
    hostname="backend.example.test",
    tls_cert="/etc/ssl/mail/backend.crt",
    tls_key="/etc/ssl/mail/backend.key",
)
# The controller supplies these values from its existing secret store.
secrets = SecretValues(
    SecretRef("mail-secrets.yml"),
    {
        "postgres_password": values["postgres_password"],
        "relay_password": values["relay_password"],
        "initial_user_password": values["initial_user_password"],
    },
)
deploy_mail_backend(cfg=config, secrets=secrets)
```

## Typed variables and defaults

Unknown fields are refused. The names below are Python model fields (the original
role prefix is omitted). `null` keeps the corresponding optional role behavior.

| Field | Default |
| --- | --- |
| `service_name` | `"mail-backend"` |
| `user` | `"vmail"` |
| `site_path` | `"/mnt/cryptdata/vmail"` |
| `domains` | `"required"` |
| `sender_only_domains` | `[]` |
| `postfixadmin_domain_aliases` | `[]` |
| `forward_aliases` | `[]` |
| `required_aliases` | `[{"localpart": "postmaster", "destination_localpart": ""}, {"localpart": "abuse", "destination_localpart": ""}]` |
| `initial_user` | `""` |
| `initial_user_domain` | `""` |
| `relay_user` | `"relay"` |
| `dovecot_mail_location` | `null` |
| `sieve_dir` | `null` |
| `sieve_active` | `null` |
| `hostname` | `"macmini.home.wersdoerfer.de"` |
| `mydomain` | `"wersdoerfer.de"` |
| `imap_hostname` | `"imap.home.wersdoerfer.de"` |
| `smtp_hostname` | `"smtp.home.wersdoerfer.de"` |
| `inet_interfaces` | `"all"` |
| `inet_protocols` | `"all"` |
| `mynetworks` | `["127.0.0.0/8", "[::1]/128", "213.239.212.206/32", "[2a01:4f8:a0:82dc::2]/128"]` |
| `local_delivery_clients` | `[]` |
| `relay_host` | `"mail.wersdoerfer.de"` |
| `relay_port` | `587` |
| `vmail_path` | `"/mnt/cryptdata/vmail"` |
| `vmail_user` | `"vmail"` |
| `vmail_group` | `"vmail"` |
| `vmail_uid` | `5000` |
| `vmail_gid` | `5000` |
| `maildir_format` | `"%d/%n/"` |
| `postgres_host` | `"localhost"` |
| `postgres_port` | `5432` |
| `postgres_database` | `"mail"` |
| `postgres_user` | `"mail"` |
| `tls_enabled` | `true` |
| `tls_cert` | `"/etc/letsencrypt/live/home.xn--wersdrfer-47a.de/fullchain.pem"` |
| `tls_key` | `"/etc/letsencrypt/live/home.xn--wersdrfer-47a.de/privkey.pem"` |
| `smtp_tls_security_level` | `"encrypt"` |
| `smtpd_tls_security_level` | `"encrypt"` |
| `tls_protocols` | `">=TLSv1.2"` |
| `dovecot_protocols` | `"imap lmtp sieve"` |
| `dovecot_auth_mechanisms` | `"plain login"` |
| `dovecot_disable_plaintext_auth` | `"yes"` |
| `dovecot_time_sync_wait_seconds` | `60` (0 to 80; 0 removes the drop-in) |
| `sieve_enabled` | `true` |
| `spam_to_junk_enabled` | `false` |
| `spam_junk_mailbox` | `"Junk"` |
| `sieve_before_dir` | `"/etc/dovecot/sieve/before.d"` |
| `spam_learning_enabled` | `false` |
| `spam_learning_controller` | `"127.0.0.1:11334"` |
| `spam_learning_ignore_mailboxes` | `["Trash", "Deleted Messages"]` |
| `spam_learning_sieve_dir` | `"/etc/dovecot/sieve/learn"` |
| `spam_learning_bin_dir` | `"/usr/local/lib/dovecot/sieve-pipe"` |
| `dkim_enabled` | `true` |
| `dkim_selector` | `"mail"` |
| `dkim_key_path` | `"/etc/opendkim/keys"` |
| `dkim_key_bits` | `2048` |
| `extra_milters` | `[]` |
| `password_scheme` | `"SHA512-CRYPT"` |
| `recipient_delimiter` | `"-"` |
| `submission_rate_limit` | `100` |
| `smtputf8_enable` | `false` |
| `maillog_file` | `"/var/log/mail.log"` |
| `schema_mode` | `"legacy"` |
| `packages` | `["postfix", "postfix-pgsql", "dovecot-core", "dovecot-imapd", "dovecot-lmtpd", "dovecot-pgsql", "dovecot-sieve", "dovecot-managesieved", "opendkim", "opendkim-tools", "libsasl2-modules", "ca-certificates"]` |
