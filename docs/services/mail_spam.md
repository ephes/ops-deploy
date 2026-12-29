# Mail spam filtering

`MailSpamConfig` / `deploy_mail_spam` provision the original Rspamd package
repository, configuration, Redis connection, controller, Postfix milter and
optional isolated Unbound resolver. Postfix must already exist. Pass
`SecretValues` keys `web_password` (when controller enabled) and `redis_password`
(the original role permits an empty value for an unprotected local Redis).

Repository/key migration is scoped to the declared original legacy line/key and
current signed repository. Installed packages remain at their current versions.
The service does not train, rebuild or flush Bayesian/Redis state unless `bayes_training` asks for it (below). Existing
controller hashes are verified by the native `rspamadm pw --check` bounded PTY
interface: return status, prompt completion and terminal marker all have to agree.
Malformed/truncated/timed-out probes refuse mutation. A matching hash is retained.
Configuration validation requires both successful native exit and `syntax OK`.

The private resolver uses its own configuration, unit, state directory and port
(default 5335), and validates the DNSBL test point. It retains the original
fallback and DNSSEC policy and does not replace the host's global resolver.
`monitoring_probe` exempts only the configured exact source/sender/recipient and
subject prefix from score-based spam actions; other scans remain enabled. As in
the role, its source must not fall inside `local_addrs_default`,
`local_addrs_extra` or loopback: `external_relay` never reports such a hop as the
sender, and a trusted relay's address would extend the exemption to Internet mail.
Milter integration preserves other configured milters. Existing Rspamd aggregate
statistics RRD updates are normal daemon activity and can change file digests
through its shared mapping without metadata changes; a zero-managed-change deploy
is not a claim that all physical filesystem bytes remain fixed.

`neural_enabled` controls the neural module through `local.d/neural.conf`. Unset
(`null`, the default) the role leaves that file alone, so a host keeps whatever
neural configuration it has. `false` writes `enabled = false;`, `true` writes
`enabled = true;` (Rspamd's defaults otherwise). The generated file carries the
line `# Managed by ops-deploy: mail_spam neural_enabled`; when a `neural.conf`
without that line already exists (own rules, Redis servers or profiles), the
deploy stops before changing anything instead of replacing it: carry its
settings over or move it away first. The marker must be a whole line exactly as
written; an indented copy does not count.

Known limits of that check, accepted: it runs while the deploy plans, so a
`neural.conf` created between planning and the write is replaced; and it reads
through a symlink (and would wait on a FIFO) at that path. Both need someone
placing such a file in `local.d` during or before a deploy.

macmini sets `false`. With Rspamd's defaults (`learn_mode` balanced,
`max_trains` 1000 per class) a low-volume host collects too few spam vectors to
ever train a network: on macmini at about four spam vectors a day it would take
more than 200 days, so the module contributed nothing and only logged "no
trained blob" warnings. There, disabling it does not change detection. On a
host whose module has a trained network, `false` removes the `NEURAL_*` scores
from classification. A trained network is a Redis hash under the `rn_` prefix
that has the field `ann` (`HEXISTS <key> ann` answers 1) in the Redis instance
Rspamd uses; a hash with only `lock` and `hostname` is a training lock, and the
`_spam_set`/`_ham_set` keys hold collected vectors, not a network. The deploy
leaves the Redis keys (the profile entry and the collected vectors) as they
are; deleting the profile entry would make Rspamd start a new profile and lose
the vectors. To turn the module back on, set `neural_enabled: true` and deploy
again.

`composites` adds Rspamd composite rules through `local.d/composites.conf`: a
score for a combination of symbols that each score too little alone. Unset
(`null`, the default) the role leaves that file alone; a list (an empty one
too) writes it, guarded by the line `# Managed by ops-deploy: mail_spam
composites` exactly like `neural.conf` above: a foreign `composites.conf` stops
the deploy before anything changes. Each entry has `name` (an upper-case symbol
name), `expression` (symbol names combined with `&`, `|`, `!`, parentheses and
Rspamd's `~`/`^`/`-` prefixes), `score`, an optional ASCII `description`, and
`policy` (default `"leave"`, which keeps the combined symbols and their scores;
Rspamd's own default `"remove_all"` would drop them). `score` must be a finite number from -1000 to 1000;
the description may not contain braces (Rspamd reads the file as a template
first). With `leave`, a rule that requires a symbol another composite
neutralises (`FORGED_RECIPIENTS_FORWARDING` takes the weight off
`FORGED_RECIPIENTS`) should exclude that composite too. The deploy validates the
result with `rspamadm configtest` like every other managed file. Example, for
image spam that names a foreign address in To and carries no DKIM signature:

```yaml
composites:
  - name: FOREIGN_TO_NO_DKIM
    expression: "FORGED_RECIPIENTS & R_DKIM_NA & !MAILLIST & !FORGED_RECIPIENTS_FORWARDING"
    score: 4.0
    description: "Envelope recipient missing from To/Cc, no DKIM"
```

On a first install the package starts rspamd before its socket directory exists. With a configuration that is
already there (restored), that start fails until systemd's start limit; the deploy clears it
(`systemctl reset-failed`) before it starts rspamd itself.

`bayes_autolearn` (default `true`) is the classifier's `autolearn` in
`local.d/classifier-bayes.conf`. With it, Rspamd learns from its own results:
mail scoring above its spam threshold as spam, mail with a negative score as
ham (a message the classifier already puts in that class is skipped). The
Bayes score is part of that result. On a small host the ham side fills with
monitoring probes and other mail that whitelists and DKIM push below zero:
hundreds of nearly identical short messages. Bayes divides each token's count
by the number of messages learned for its class, so those probes make the
words of ordinary mail look rare in ham, and real mail is rated as spam.
`false` turns autolearn off; let users teach it instead (mail_backend
`spam_learning_enabled`) and train it once with `bayes_training`.

`bayes_training` (default unset) runs a one-shot training from Dovecot
mailboxes on the same host, once per `id`:

```yaml
bayes_training:
  id: retrain-2026-12
  reset: true
  sources:
    - learn: spam
      user: someone@example.org
      query: ["mailbox", "Junk", "NOT", "HEADER", "DKIM-Signature", ""]
      limit: 500
    - learn: ham
      user: someone@example.org
      query: ["mailbox", "INBOX", "SAVEDBEFORE", "2026-03-01"]
      limit: 1000
```

Each source is one Dovecot user, a `doveadm search` query (one argument per
item; none may start with `-`) and `limit`, the number of matches it takes
from the end of doveadm's order (by mailbox, then UID: the newest). While the
deploy plans, also in a dry run, a check counts the messages each source
selects (logged as "Bayes training ... pending") or finds the training's
record; a source that selects nothing, a reset whose sources select fewer
than `min_learns` messages of a class, or a failed check stops the deploy
before anything changes. After rspamd is restarted and healthy (so a new
`bayes_autolearn` is live), the training runs as root on the host:

1. under a lock in the state directory (one training at a time), it
   re-reads the record and selects the messages again;
2. with `reset: true`, it first checks that Rspamd's effective Redis
   settings (`rspamadm configdump` of `redis`, `classifier` and
   `statistics_dump`) name exactly `redis_host:redis_port`, with no database,
   prefix, Sentinel or separate read/write servers anywhere (also not in the
   classifier, its statfiles or the dump settings), that the learn cache
   keeps its default name, that `min_learns` is at least the classifier's own
   `min_learns`, and that the learn counters in Redis (`RS`) equal what the
   running Rspamd reports (`/stat`). It refuses when the statfile sets name
   another prefix than `RS` (per-user statistics). It then saves the
   statistics with `rspamadm statistics_dump dump` to
   `<state dir>/<id>.<number>.dump` (`001`, `002`, … in the order they were written; mode 0600, fsynced;
   `rspamadm statistics_dump restore` reads it back). The dump must hold the
   learn counters and exactly the token hashes Redis has (each once, each a
   nonempty hash), or nothing is deleted. No dump is ever overwritten: each
   is the nonempty statistics as one attempt found them before deleting
   anything, and an attempt that finds them empty writes none. To roll back,
   restore the first dump of the `id`, but only if the first attempt found
   statistics at all: when the classifier was empty before the training there
   is no original to restore, and `001` then holds a failed attempt's partial
   training.
   Only then does it delete the Bayes keys: the learn
   counters (`RS`), the token hashes (`RS_<number>`),
   `BAYES_SPAM_keys`/`BAYES_HAM_keys` and the learn cache (`learned_ids`),
   nothing else in that Redis database;
3. it fetches each message with `doveadm fetch` and posts it to the
   controller's `/learnspam` or `/learnham` (four at a time, never through a
   proxy) with `Learn-Type: bulk`, so Rspamd learns it even when the
   classifier already agrees. A message already learned as that class counts
   as skipped;
4. it writes the record `<state dir>/<id>.json` (counts only, written
   atomically) when no more than 5 % of the messages failed (too short,
   unreadable) and, after a reset, the learn counters in Redis (each learn
   counts there at once; `/stat` lags up to 30 seconds) reach `min_learns`
   (default 200, Rspamd's own minimum before Bayes decides) per class. The training then never runs again for that `id`. Otherwise the
   deploy fails and the next deploy runs it again (with `reset`, with a new
   dump and a new reset).

`bayes_training_state_dir` defaults to
`/var/lib/ops-deploy/mail-spam/bayes-training`; the training creates it
(0700, synced) and checks every component from `/` down before it creates
or trusts anything there: each must be a real directory, root-owned, not
writable by others. The check while planning trusts a record only there. A
reset needs sources whose limits can reach `min_learns` for spam and for ham. The training needs
`redis_enabled` and `web_enabled` (it learns through the controller, which
accepts it from loopback without a password). The Redis credential reaches
the host script on stdin, only for a reset. Output and record hold counts,
never message data. Removing `bayes_training` from the configuration later
changes nothing on the host. Choose the sources so that each holds what its
class says: a Junk folder filled by Rspamd itself repeats Rspamd's own
mistakes.

The reset deletes keys by Rspamd's own names (`RS_<number>`,
`learned_ids…`) in database 0 of the Redis server Rspamd uses (it refuses
any other database); if another application could use such names there, give
Rspamd a Redis instance of its own. The reset does not stop other learners: a message learned between the key
scan and the deletion (an IMAPSieve learn from a user's move) can leave a few
tokens behind. Run a reset before enabling mail_backend's
`spam_learning_enabled`, or at a quiet moment.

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


## Example

```python
from ops_deploy.core.secrets import SecretRef, SecretValues
from ops_deploy.services.mail_spam import MailSpamConfig, deploy_mail_spam

config = MailSpamConfig(
    resolver_enabled=True,
    resolver_install_packages=True,
)
# The controller supplies these values from its existing secret store.
secrets = SecretValues(
    SecretRef("mail-secrets.yml"),
    {
        "web_password": values["web_password"],
        "redis_password": values["redis_password"],
    },
)
deploy_mail_spam(cfg=config, secrets=secrets)
```

## Typed variables and defaults

Unknown fields are refused. The names below are Python model fields (the original
role prefix is omitted). `null` keeps the corresponding optional role behavior.

| Field | Default |
| --- | --- |
| `service_name` | `"mail-spam"` |
| `user` | `"_rspamd"` |
| `site_path` | `"/etc/rspamd"` |
| `monitoring_probe` | `null` |
| `milter_socket` | `null` |
| `milter_socket_postfix` | `null` |
| `redis_enabled` | `true` |
| `install_redis` | `false` |
| `redis_host` | `"localhost"` |
| `redis_port` | `6379` |
| `web_enabled` | `true` |
| `web_bind` | `"127.0.0.1"` |
| `web_port` | `11334` |
| `milter_socket_dir` | `"/var/spool/postfix/rspamd"` |
| `milter_socket_name` | `"milter.sock"` |
| `milter_mode` | `"0660"` |
| `reject_score` | `15` |
| `add_header_score` | `6` |
| `greylist_score` | `4` |
| `rewrite_subject_score` | `8` |
| `subject_prefix` | `"[SPAM]"` |
| `dkim_signing_enabled` | unset (leave `local.d/dkim_signing.conf` alone). A boolean manages that file and refuses to replace an unmanaged copy. Rspamd's DKIM verification keeps its own configuration. |
| `learn_spam_header` | `"X-Spam-Learn: spam"` |
| `learn_ham_header` | `"X-Spam-Learn: ham"` |
| `milter_headers` | `["x-spamd-bar", "x-spam-level", "x-spam-status", "authentication-results"]` |
| `local_addrs_default` | `["192.168.0.0/16", "10.0.0.0/8", "172.16.0.0/12", "fd00::/8", "169.254.0.0/16", "fe80::/10"]` |
| `local_addrs_extra` | `[]` |
| `resolver_enabled` | `false` |
| `resolver_install_packages` | `false` |
| `resolver_listen` | `"127.0.0.1"` |
| `resolver_port` | `5335` |
| `resolver_fallback` | `"127.0.0.1:53"` |
| `resolver_service` | `"unbound-rspamd"` |
| `resolver_config` | `"/etc/unbound/rspamd-resolver.conf"` |
| `resolver_state_dir` | `"/var/lib/unbound/rspamd"` |
| `external_relay_enabled` | `false` |
| `neural_enabled` | `null` |
| `composites` | `null` |
| `bayes_autolearn` | `true` |
| `bayes_training` | `null` |
| `bayes_training_state_dir` | `"/var/lib/ops-deploy/mail-spam/bayes-training"` |
| `local_config_path` | `"/etc/rspamd/local.d"` |
| `override_config_path` | `"/etc/rspamd/override.d"` |
| `rspamd_repo_url` | `"https://rspamd.com/apt-stable/"` |
| `rspamd_legacy_repo_url` | `"http://rspamd.com/apt-stable/"` |
| `rspamd_repo_key_url` | `"https://rspamd.com/apt-stable/gpg.key"` |
| `rspamd_repo_keyring` | `"/etc/apt/keyrings/rspamd.asc"` |
| `rspamd_repo_legacy_key_id` | `"BF21E25E"` |
| `rspamd_cleanup_legacy_key` | `true` |
| `packages` | `["rspamd"]` |
