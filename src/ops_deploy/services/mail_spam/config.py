"""Typed variables for the original mail_spam_deploy role."""

from __future__ import annotations

import ipaddress
import math
import re
from pathlib import PurePosixPath
from typing import Literal

from pydantic import BaseModel, ConfigDict, StrictBool, StrictInt, model_validator

from ops_deploy.core.config import BaseServiceConfig, ServiceName, UnixUser


class MonitoringProbe(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    source_ip: str
    sender: str
    recipient: str
    subject_prefix: str

    @model_validator(mode="after")
    def _exact_probe(self) -> MonitoringProbe:
        if ipaddress.ip_address(self.source_ip).version != 4:
            raise ValueError("monitoring probe needs one literal IPv4 source")
        if not all(re.fullmatch(r"[^@\s]+@[^@\s]+", value) for value in (self.sender, self.recipient)):
            raise ValueError("monitoring probe needs exact sender and recipient identities")
        if not self.subject_prefix or re.search(r"[\x00-\x1f\x7f]", self.subject_prefix):
            raise ValueError("monitoring probe subject must be nonempty without controls")
        return self


class Composite(BaseModel):
    """One Rspamd composite rule (local.d/composites.conf): a score for a combination of symbols."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    name: str
    expression: str
    score: StrictInt | float
    description: str = ""
    # "leave" keeps the combined symbols and their scores; Rspamd's own default
    # ("remove_all") would drop them from the result.
    policy: Literal["leave", "remove_weight", "remove_symbol", "remove_all"] = "leave"

    @model_validator(mode="after")
    def _plain_rule(self) -> Composite:
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*", self.name):
            raise ValueError("composite name must be an upper-case Rspamd symbol name")
        if not re.fullmatch(r"[A-Za-z0-9_ &|!()~^-]+", self.expression) or not re.search(r"[A-Z]", self.expression):
            raise ValueError("composite expression may only combine symbol names with & | ! ( ) ~ ^ -")
        # Finite and far inside UCL's integer range (a huge int would overflow float()).
        if (isinstance(self.score, float) and not math.isfinite(self.score)) or abs(self.score) > 1000:
            raise ValueError("composite score must be a finite number between -1000 and 1000")
        # Rspamd reads included files as templates before parsing them: no braces.
        if not re.fullmatch(r"[ -~]*", self.description) or any(char in self.description for char in '\\"{}'):
            raise ValueError("composite description must be printable ASCII without quotes, backslashes or braces")
        return self


class TrainingSource(BaseModel):
    """Messages of one Dovecot user that a Bayes training learns as one class."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    learn: Literal["spam", "ham"]
    user: str
    # A doveadm search query, one argument per item (for example
    # ["mailbox", "Junk", "NOT", "HEADER", "DKIM-Signature", ""]).
    query: tuple[str, ...]
    # The last ``limit`` matches in doveadm's order (mailbox, then UID: the newest).
    limit: StrictInt = 1000

    @model_validator(mode="after")
    def _plain_source(self) -> TrainingSource:
        if not re.fullmatch(r"[A-Za-z0-9_+.=-]+@[A-Za-z0-9.-]+", self.user):
            raise ValueError("training source needs one exact Dovecot user")
        if not self.query or len(self.query) > 32:
            raise ValueError("training query needs one to 32 doveadm search arguments")
        for item in self.query:
            # No option-like first character: doveadm would read it as an option.
            if len(item) > 200 or item.startswith("-") or re.search(r"[\x00-\x1f\x7f]", item):
                raise ValueError("training query arguments must be short text without controls or a leading -")
        if not 0 < self.limit <= 10000:
            raise ValueError("training source limit must be between 1 and 10000")
        return self


class BayesTraining(BaseModel):
    """One-shot Bayes training, run once per ``id`` (see deploy.bayes_training)."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    id: str
    # Back up (rspamadm statistics_dump) and delete the learned Bayes statistics first.
    reset: StrictBool = False
    sources: tuple[TrainingSource, ...]
    # After a reset each class must reach this many learned messages (Rspamd's
    # classifier min_learns, default 200), or the training is not done.
    min_learns: StrictInt = 200

    @model_validator(mode="after")
    def _plain_training(self) -> BayesTraining:
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", self.id):
            raise ValueError("training id must be lower-case letters, digits and dashes")
        if not self.sources:
            raise ValueError("a training needs at least one source")
        if not 0 <= self.min_learns <= 10000:
            raise ValueError("min_learns must be between 0 and 10000")
        if self.reset:
            # A reset that relearns too little of a class leaves a classifier that never decides.
            for learn in ("spam", "ham"):
                if sum(source.limit for source in self.sources if source.learn == learn) < max(self.min_learns, 1):
                    raise ValueError("a training that resets must be able to learn min_learns of spam and of ham")
        if sum(source.limit for source in self.sources) > 20000:
            raise ValueError("a training may learn at most 20000 messages")
        return self


class MailSpamConfig(BaseServiceConfig):
    monitoring_probe: MonitoringProbe | None = None
    milter_socket: str | None = None
    milter_socket_postfix: str | None = None
    service_name: ServiceName = "mail-spam"
    user: UnixUser = "_rspamd"
    site_path: PurePosixPath = PurePosixPath("/etc/rspamd")
    redis_enabled: StrictBool = True
    install_redis: StrictBool = False
    redis_host: str = "localhost"
    redis_port: StrictInt = 6379
    web_enabled: StrictBool = True
    web_bind: str = "127.0.0.1"
    web_port: StrictInt = 11334
    milter_socket_dir: str = "/var/spool/postfix/rspamd"
    milter_socket_name: str = "milter.sock"
    milter_mode: str = "0660"
    reject_score: StrictInt | float | None = 15
    add_header_score: StrictInt | float | None = 6
    greylist_score: StrictInt | float | None = 4
    rewrite_subject_score: StrictInt | float | None = 8
    subject_prefix: str = "[SPAM]"
    # None leaves local.d/dkim_signing.conf alone.
    dkim_signing_enabled: StrictBool | None = None
    learn_spam_header: str = "X-Spam-Learn: spam"
    learn_ham_header: str = "X-Spam-Learn: ham"
    milter_headers: tuple[str, ...] = ("x-spamd-bar", "x-spam-level", "x-spam-status", "authentication-results")
    local_addrs_default: tuple[str, ...] = (
        "192.168.0.0/16",
        "10.0.0.0/8",
        "172.16.0.0/12",
        "fd00::/8",
        "169.254.0.0/16",
        "fe80::/10",
    )
    local_addrs_extra: tuple[str, ...] = ()
    resolver_enabled: StrictBool = False
    resolver_install_packages: StrictBool = False
    resolver_listen: str = "127.0.0.1"
    resolver_port: StrictInt = 5335
    resolver_fallback: str = "127.0.0.1:53"
    resolver_service: str = "unbound-rspamd"
    resolver_config: str = "/etc/unbound/rspamd-resolver.conf"
    resolver_state_dir: str = "/var/lib/unbound/rspamd"
    external_relay_enabled: StrictBool = False
    # None leaves local.d/neural.conf alone; True/False writes it (see deploy.NEURAL_MARKER).
    neural_enabled: StrictBool | None = None
    # None leaves local.d/composites.conf alone; a tuple (even empty) writes it (see deploy.COMPOSITES_MARKER).
    composites: tuple[Composite, ...] | None = None
    # Rspamd's own autolearn (classifier-bayes.conf): learns from its verdicts, Bayes included.
    bayes_autolearn: StrictBool = True
    # A one-shot training from Dovecot mailboxes; None runs none.
    bayes_training: BayesTraining | None = None
    bayes_training_state_dir: str = "/var/lib/ops-deploy/mail-spam/bayes-training"
    local_config_path: str = "/etc/rspamd/local.d"
    override_config_path: str = "/etc/rspamd/override.d"
    rspamd_repo_url: str = "https://rspamd.com/apt-stable/"
    rspamd_legacy_repo_url: str = "http://rspamd.com/apt-stable/"
    rspamd_repo_key_url: str = "https://rspamd.com/apt-stable/gpg.key"
    rspamd_repo_keyring: str = "/etc/apt/keyrings/rspamd.asc"
    rspamd_repo_legacy_key_id: str = "BF21E25E"
    rspamd_cleanup_legacy_key: StrictBool = True
    packages: tuple[str, ...] = ("rspamd",)

    @model_validator(mode="after")
    def _mail_contract(self) -> MailSpamConfig:
        for port in (self.redis_port, self.web_port, self.resolver_port):
            if not 0 < port < 65536:
                raise ValueError("spam service ports must be between 1 and 65535")
        for value in self.model_dump().values():
            if isinstance(value, str) and re.search(r"[\x00-\x1f\x7f]", value):
                raise ValueError("spam configuration text must not contain controls")
        for score in (self.reject_score, self.add_header_score, self.greylist_score, self.rewrite_subject_score):
            if score is not None and score < 0:
                raise ValueError("spam scores must be nonnegative or null")
        if self.bayes_training is not None and not (self.redis_enabled and self.web_enabled):
            # The training learns through the local controller into the Redis statistics.
            raise ValueError("Bayes training needs the Redis backend and the controller")
        state_dir = self.bayes_training_state_dir
        if not re.fullmatch(r"(/[A-Za-z0-9._-]+)+", state_dir) or ".." in PurePosixPath(state_dir).parts:
            raise ValueError("Bayes training state directory must be a plain absolute path")
        names = [composite.name for composite in self.composites or ()]
        if len(names) != len(set(names)):
            raise ValueError("composite names must be unique")
        if self.monitoring_probe is not None:
            # Role parity: a local or trusted-relay source would let external
            # mail relayed through it inherit the exemption, and external_relay
            # never reports such a hop as the sender.
            source = ipaddress.ip_address(self.monitoring_probe.source_ip)
            networks = (*self.local_addrs_default, *self.local_addrs_extra, "127.0.0.0/8", "::1/128")
            if any(source in ipaddress.ip_network(network, strict=False) for network in networks):
                raise ValueError("monitoring probe source must not be a local or trusted-relay address")
        return self
