"""Native Rspamd role, preserving classifier/Redis/DNS and Postfix intent."""

from __future__ import annotations

import json
import re
import shlex
from collections.abc import Generator
from io import StringIO
from pathlib import Path, PurePosixPath

from pydantic import SecretStr
from pyinfra import host, logger
from pyinfra.api import DeployError, StringCommand, deploy, operation
from pyinfra.api.operation import OperationMeta
from pyinfra.facts.deb import DebPackages
from pyinfra.facts.files import File, FindInFile
from pyinfra.facts.server import LinuxDistribution
from pyinfra.operations import apt, files, server, systemd
from pyinfra.operations.util import any_changed

from ops_deploy.core.secrets import SecretContent, SecretValues
from ops_deploy.helpers.checks import mark_read_only, wait_port
from ops_deploy.helpers.probes import StdinLines, probe
from ops_deploy.helpers.systemd import service_rollout, systemd_unit
from ops_deploy.ops import secret_file
from ops_deploy.services._mail_config import finish_restart, postfix_group_access, prepare_configs, validate_native
from ops_deploy.services._mail_postfix import verify_master
from ops_deploy.services.mail_spam.config import MailSpamConfig
from ops_deploy.services.mail_spam.render import render_role

CONTROLLER = (Path(__file__).parent / "files" / "mail_spam_controller.py").read_text()
TRAINER = (Path(__file__).parent / "files" / "bayes_training.py").read_text()
PASSWORD_MARKER = "__OPS_DEPLOY_STABLE_CONTROLLER_PASSWORD__"


# The local.d files written on every deploy (redis.conf and classifier-bayes.conf only with Redis;
# neural.conf only with neural_enabled set, see NEURAL_MARKER; composites.conf only with composites set).
LOCAL_FILES = (
    "options.inc",
    "external_relay.conf",
    "settings.conf",
    "worker-normal.inc",
    "worker-proxy.inc",
    "actions.conf",
    "greylist.conf",
    "milter_headers.conf",
)
# A line of the generated local.d/neural.conf. A neural.conf without it was written by someone
# else (its own rules, Redis servers or profiles): the deploy refuses rather than replace it.
NEURAL_MARKER = "Managed by ops-deploy: mail_spam neural_enabled"


# The same for local.d/composites.conf, written only while ``composites`` is set.
COMPOSITES_MARKER = "Managed by ops-deploy: mail_spam composites"
DKIM_SIGNING_MARKER = "Managed by ops-deploy: mail_spam dkim_signing_enabled"


def managed_conf_is_foreign(found: list[str] | None, marker: str) -> bool:
    """Whether ``FindInFile(path, marker)`` describes a file this role did not write.

    ``None`` is an absent file, ``[]`` one (or a directory) without the marker line.
    """

    return found is not None and not any(line == "# " + marker for line in found)


def neural_conf_is_foreign(found: list[str] | None) -> bool:
    """Whether ``FindInFile(path, NEURAL_MARKER)`` describes a neural.conf this role did not write."""

    return managed_conf_is_foreign(found, NEURAL_MARKER)


def _managed_conf_path(cfg: MailSpamConfig, name: str, marker: str, field: str) -> str:
    path = cfg.local_config_path + "/" + name
    if managed_conf_is_foreign(host.get_fact(FindInFile, path=path, pattern=marker), marker):
        raise DeployError(
            f"mail_spam: {path} exists and was not written by ops-deploy; it is left as it is."
            f" Carry its settings over or move it away, or leave {field} unset"
        )
    return path


def neural_conf_path(cfg: MailSpamConfig) -> str | None:
    """The local.d/neural.conf to write, or ``None`` while ``neural_enabled`` is unset.

    Raises before anything changes when the file exists but this role did not write it.
    """

    if cfg.neural_enabled is None:
        return None
    return _managed_conf_path(cfg, "neural.conf", NEURAL_MARKER, "neural_enabled")


def composites_conf_path(cfg: MailSpamConfig) -> str | None:
    """The local.d/composites.conf to write, or ``None`` while ``composites`` is unset.

    Raises before anything changes when the file exists but this role did not write it.
    """

    if cfg.composites is None:
        return None
    return _managed_conf_path(cfg, "composites.conf", COMPOSITES_MARKER, "composites")


def dkim_signing_conf_path(cfg: MailSpamConfig) -> str | None:
    if cfg.dkim_signing_enabled is None:
        return None
    return _managed_conf_path(cfg, "dkim_signing.conf", DKIM_SIGNING_MARKER, "dkim_signing_enabled")


def controller_command(mode: str) -> str:
    if mode not in {"check", "apply"}:
        raise ValueError("invalid Rspamd controller action")
    return shlex.join(["python3", "-I", "-c", CONTROLLER, mode])


def controller_state(raw: str) -> str:
    state = probe(controller_command("check"), name="Native Rspamd controller credential", stdin=raw)
    if state not in {"current", "pending"}:
        raise DeployError("Rspamd controller credential state is unknown; no credential mutation attempted")
    return state


@operation()
def _controller_preflight(payload: SecretStr) -> Generator[StringCommand, None, None]:
    controller_state(payload.get_secret_value())
    host.noop("Rspamd controller credential state is qualified")
    yield from ()


@operation()
def _controller(payload: SecretStr) -> Generator[StringCommand, None, None]:
    raw = payload.get_secret_value()
    if controller_state(raw) == "current":
        host.noop("Rspamd controller configuration and credential are current")
        return
    yield StringCommand(controller_command("apply"), _stdin=StdinLines(raw), _get_pty=False, _shell_executable="sh")


def trainer_command(mode: str) -> str:
    if mode not in {"check", "apply"}:
        raise ValueError("invalid Bayes training action")
    return shlex.join(["python3", "-I", "-c", TRAINER, mode])


def training_payload(cfg: MailSpamConfig, secrets: SecretValues) -> SecretStr | None:
    """The trainer's stdin; the Redis credential only when the training resets."""

    training = cfg.bayes_training
    if training is None:
        return None
    payload = {
        "id": training.id,
        "reset": training.reset,
        "min_learns": training.min_learns,
        "sources": [source.model_dump(mode="json") for source in training.sources],
        "state_dir": cfg.bayes_training_state_dir,
        "controller": f"{cfg.web_bind}:{cfg.web_port}",
    }
    if training.reset:
        payload.update(
            redis_host=cfg.redis_host, redis_port=cfg.redis_port, redis_password=secrets.get("redis_password", "")
        )
    return SecretStr(json.dumps(payload))


def training_pending(cfg: MailSpamConfig, payload: SecretStr) -> bool:
    """Whether the configured training still has to run; refuses before any change otherwise.

    Runs while the deploy plans (a dry run too): a training already recorded is
    done; a pending one must select messages in every source.
    """

    output = probe(trainer_command("check"), name="Bayes training state", stdin=payload.get_secret_value())
    try:
        state = json.loads(output or "null")
    except ValueError:
        state = None
    if not isinstance(state, dict) or state.get("state") not in {"done", "pending"}:
        raise DeployError("mail_spam: Bayes training state is unknown; nothing was changed")
    assert cfg.bayes_training is not None
    if state["state"] == "done":
        return False
    selected = state.get("selected")
    if not isinstance(selected, list) or len(selected) != len(cfg.bayes_training.sources) or not all(selected):
        raise DeployError("mail_spam: a Bayes training source selects no messages; nothing was changed")
    if state.get("enough") is not True:
        raise DeployError("mail_spam: the Bayes training selects fewer than min_learns of a class; nothing was changed")
    logger.info(f"Bayes training {cfg.bayes_training.id} pending; messages per source: {selected}")
    return True


@operation()
def _bayes_training(payload: SecretStr, pending: bool) -> Generator[StringCommand, None, None]:
    if not pending:
        host.noop("Bayes training has run already")
        return
    yield StringCommand(
        trainer_command("apply"), _stdin=StdinLines(payload.get_secret_value()), _get_pty=False, _shell_executable="sh"
    )


def resolver_check(cfg: MailSpamConfig) -> OperationMeta:
    script = (
        "import subprocess,sys; p=subprocess.run(['dig','+short','+time=3','+tries=3','-p',sys.argv[2],"
        "'@'+sys.argv[1],'2.0.0.127.zen.spamhaus.org','A'],capture_output=True,text=True,timeout=15); "
        "sys.exit(0 if p.returncode==0 and '127.0.0.2' in p.stdout.splitlines() else 1)"
    )
    return mark_read_only(
        server.shell(
            name="Verify private Rspamd resolver DNSBL test point",
            commands=[shlex.join(["python3", "-I", "-c", script, cfg.resolver_listen, str(cfg.resolver_port)])],
            _retries=5,
            _retry_delay=3,
        )
    )


@deploy("Deploy native mail spam filtering")
def deploy_mail_spam(cfg: MailSpamConfig, secrets: SecretValues) -> None:
    web_password = secrets.get("web_password", "")
    if cfg.web_enabled and (not web_password or any(char in web_password for char in "\r\n\0")):
        raise ValueError("enabled Rspamd controller requires its configured credential without CR/LF/NUL")
    redis_password = secrets.get("redis_password", "")
    if any(char in redis_password for char in "\r\n\0"):
        raise ValueError("Rspamd Redis credential must not contain CR/LF/NUL")
    distribution = host.get_fact(LinuxDistribution)
    release = distribution.get("release_meta", {}).get("VERSION_CODENAME", "")
    if not re.fullmatch(r"[a-z][a-z0-9-]*", release):
        raise ValueError("Rspamd package repository requires the host distribution codename")
    neural = neural_conf_path(cfg)  # before any operation: a foreign neural.conf stops the deploy here
    composites = composites_conf_path(cfg)  # likewise a foreign composites.conf
    dkim_signing = dkim_signing_conf_path(cfg)
    training = training_payload(cfg, secrets)
    # Likewise a broken training (its query, an empty source) before anything changes.
    training_due = training is not None and training_pending(cfg, training)
    apt.packages(name="Ensure Rspamd repository transport dependencies", packages=["ca-certificates", "gnupg"])
    files.directory(
        name="Ensure Rspamd scoped keyring directory",
        path=str(PurePosixPath(cfg.rspamd_repo_keyring).parent),
        user="root",
        group="root",
        mode="0755",
    )
    repository_key = files.download(
        name="Install missing Rspamd repository key",
        src=cfg.rspamd_repo_key_url,
        dest=cfg.rspamd_repo_keyring,
        user="root",
        group="root",
        mode="0644",
    )
    if cfg.rspamd_legacy_repo_url != cfg.rspamd_repo_url:
        files.line(
            name="Remove original unscoped Rspamd repository line",
            path="/etc/apt/sources.list.d/rspamd.list",
            line=r"^deb[[:space:]]+"
            + re.escape(cfg.rspamd_legacy_repo_url)
            + r"[[:space:]]+"
            + release
            + r"[[:space:]]+main$",
            present=False,
            extended_regex=True,
        )
    repository = apt.repo(
        name="Ensure scoped Rspamd package repository",
        src=f"deb [signed-by={cfg.rspamd_repo_keyring}] {cfg.rspamd_repo_url} {release} main",
        filename="rspamd",
    )
    if cfg.rspamd_cleanup_legacy_key:
        command = (
            'out=$(apt-key list --keyid-format=long 2>/dev/null) || exit 1; case "$out" in *'
            + shlex.quote(cfg.rspamd_repo_legacy_key_id)
            + "*) echo present ;; *) echo absent ;; esac"
        )
        legacy = probe(command, name="Legacy Rspamd apt key")
        if legacy not in {"present", "absent"}:
            raise DeployError("Rspamd legacy key state could not be established")
        if legacy == "present":
            server.shell(
                name="Remove original unscoped Rspamd apt key",
                commands=[shlex.join(["apt-key", "del", cfg.rspamd_repo_legacy_key_id]) + " >/dev/null"],
            )
    packages = [*cfg.packages]
    if cfg.install_redis:
        packages.append("redis-server")
    if cfg.resolver_enabled and cfg.resolver_install_packages:
        packages += ["unbound", "unbound-anchor", "bind9-dnsutils"]
    installed = host.get_fact(DebPackages)
    missing = any(package.partition("=")[0] not in installed for package in packages)
    apt.update(name="Refresh changed Rspamd package repository", _if=any_changed(repository_key, repository))
    apt.packages(name="Install mail spam packages", packages=packages, update=missing, cache_time=3600)
    controller_payload = SecretStr(
        json.dumps(
            {
                "path": cfg.local_config_path + "/worker-controller.inc",
                "password": web_password,
                "content": render_role(
                    "local.d/worker-controller.inc.j2", cfg, secrets, web_password_hash=PASSWORD_MARKER
                ),
                "restart_marker": "/var/lib/ops-deploy/mail-core/rspamd.restart",
            }
        )
    )
    if cfg.web_enabled:
        _controller_preflight(name="Qualify existing Rspamd controller credential", payload=controller_payload)
    current_milters = probe("postconf -h smtpd_milters", name="Current Postfix milter chain")
    if current_milters is None:
        raise DeployError("Postfix milter state could not be established; existing chain retained")
    socket = cfg.milter_socket_postfix or "rspamd/" + cfg.milter_socket_name
    milters = [
        value.strip()
        for value in current_milters.split(",")
        if value.strip() not in {"", "unix:/var/lib/rspamd/milter.sock", "unix:" + socket}
    ]
    milters.append("unix:" + socket)
    rspamd_inputs: list[OperationMeta] = []
    postfix_inputs: list[OperationMeta] = []
    postfix_reload_inputs: list[OperationMeta] = []
    rspamd = prepare_configs("rspamd", rspamd_inputs)
    postfix = prepare_configs("postfix", postfix_inputs)
    postfix_reload = prepare_configs("postfix", postfix_reload_inputs, action="reload")
    postfix_inputs.append(postfix_group_access("_rspamd"))
    for path in (cfg.local_config_path, cfg.override_config_path):
        files.directory(
            name="Ensure mail spam config directory", path=path, user="_rspamd", group="_rspamd", mode="0755"
        )
    files.directory(
        name="Ensure Postfix chroot Rspamd socket directory",
        path=cfg.milter_socket_dir,
        user="_rspamd",
        group="postfix",
        mode="0750",
    )

    def put(template: str, destination: str, *, secret: bool = False, mode: str = "0644") -> OperationMeta:
        body = render_role(template, cfg, secrets)
        if secret:
            return secret_file(
                name="Install protected spam configuration",
                path=destination,
                content=SecretContent(body),
                user="_rspamd",
                group="_rspamd",
                mode=mode,
            )
        return files.put(
            name="Install spam configuration",
            src=StringIO(body),
            dest=destination,
            user="_rspamd",
            group="_rspamd",
            mode=mode,
        )

    for name in LOCAL_FILES:
        rspamd_inputs.append(
            put("local.d/" + name + ".j2", cfg.local_config_path + "/" + name, secret=name == "settings.conf")
        )
    if neural is not None:
        rspamd_inputs.append(put("local.d/neural.conf.j2", neural))
    if composites is not None:
        rspamd_inputs.append(put("local.d/composites.conf.j2", composites))
    if dkim_signing is not None:
        rspamd_inputs.append(put("local.d/dkim_signing.conf.j2", dkim_signing))
    if cfg.redis_enabled:
        rspamd_inputs += [
            put("local.d/redis.conf.j2", cfg.local_config_path + "/redis.conf", secret=True, mode="0640"),
            put("local.d/classifier-bayes.conf.j2", cfg.local_config_path + "/classifier-bayes.conf"),
        ]
    controller = (
        _controller(name="Reconcile stable native Rspamd controller credential", payload=controller_payload)
        if cfg.web_enabled
        else None
    )
    if cfg.web_enabled:
        rspamd_inputs.append(
            files.file(
                name="Retain Rspamd controller config permissions",
                path=cfg.local_config_path + "/worker-controller.inc",
                user="_rspamd",
                group="_rspamd",
                mode="0644",
            )
        )
    for key, value in (
        ("smtpd_milters", ", ".join(milters)),
        ("non_smtpd_milters", "$smtpd_milters"),
        ("milter_default_action", "accept"),
        ("milter_protocol", "6"),
    ):
        postfix_reload_inputs.append(
            files.line(
                name="Retain Postfix spam milter integration",
                path="/etc/postfix/main.cf",
                line=r"^" + key + r"[[:space:]]*=.*",
                replace=key + " = " + value,
                extended_regex=True,
            )
        )
    resolver_inputs: list[OperationMeta] = []
    resolver = prepare_configs(cfg.resolver_service, resolver_inputs)
    resolver_units: list[OperationMeta] = []
    if cfg.resolver_enabled:
        validate_native(["test", "-x", "/usr/sbin/unbound"], "Require private resolver binary")
        files.directory(
            name="Ensure private spam resolver state directory",
            path=cfg.resolver_state_dir,
            user="unbound",
            group="unbound",
            mode="0755",
        )
        anchor = cfg.resolver_state_dir + "/root.key"
        if host.get_fact(File, path=anchor) is None:
            command = shlex.join(["runuser", "-u", "unbound", "--", "/usr/sbin/unbound-anchor", "-a", anchor])
            resolver_inputs.append(
                server.shell(
                    name="Bootstrap missing private resolver trust anchor",
                    commands=[command + " >/dev/null 2>&1; rc=$?; test $rc -eq 0 -o $rc -eq 1"],
                )
            )
        resolver_inputs.append(
            files.put(
                name="Install private spam resolver configuration",
                src=StringIO(render_role("unbound-rspamd.conf.j2", cfg, secrets)),
                dest=cfg.resolver_config,
                user="root",
                group="root",
                mode="0644",
            )
        )
        resolver_units.append(
            systemd_unit(cfg.resolver_service, render_role("unbound-rspamd.service.j2", cfg, secrets))
        )
        resolver_inputs += resolver_units
        validate_native(["unbound-checkconf", cfg.resolver_config], "Validate private spam resolver configuration")
        service_rollout(
            cfg.resolver_service,
            units=resolver_units,
            restart_when=[*resolver_inputs, resolver.operation],
            always_restart=resolver.owed,
        )
        resolver_check(cfg)
    else:
        if host.get_fact(File, path=f"/etc/systemd/system/{cfg.resolver_service}.service") is not None:
            systemd.service(
                name="Stop disabled private spam resolver", service=cfg.resolver_service, running=False, enabled=False
            )
        resolver_inputs += [
            files.file(name="Remove disabled private spam resolver resource", path=path, present=False)
            for path in (f"/etc/systemd/system/{cfg.resolver_service}.service", cfg.resolver_config)
        ]
        systemd.daemon_reload(
            name="Reload removed private spam resolver unit", _if=lambda: any(op.did_change() for op in resolver_inputs)
        )
    validate_native(["rspamadm", "configtest"], "Validate native Rspamd configuration", stdout_marker="syntax OK")
    validate_native(["postconf", "-n"], "Validate Postfix spam milter configuration")
    restart_when = [*rspamd_inputs, rspamd.operation]
    if controller is not None:
        restart_when.append(controller)
    if "rspamd" not in installed:
        # The package starts rspamd at once. With a restored configuration that fails, because the
        # socket directory is missing, until systemd's start limit also refuses the start below.
        server.shell(
            name="Clear failed first starts of rspamd",
            commands=["systemctl reset-failed rspamd.service 2>/dev/null || true"],
        )
    service_rollout("rspamd", restart_when=restart_when, always_restart=rspamd.owed or "rspamd" not in installed)
    postfix_rollout = service_rollout(
        "postfix", restart_when=[*postfix_inputs, postfix.operation], always_restart=postfix.owed
    )
    systemd.service(
        name="Reload Postfix spam milter integration",
        service="postfix",
        running=None,
        reloaded=True,
        _if=lambda: (
            not postfix_rollout.start.did_change()
            and not postfix_rollout.restart.did_change()
            and (postfix_reload.owed or any(op.did_change() for op in postfix_reload_inputs))
        ),
    )
    if cfg.web_enabled:
        wait_port(cfg.web_port, host=cfg.web_bind, name="Verify authenticated Rspamd controller listener")
    verify_master()
    mark_read_only(server.shell(name="Verify Rspamd daemon active", commands=["systemctl is-active --quiet rspamd"]))
    finish_restart(rspamd, changes=(controller,) if controller is not None else ())
    finish_restart(postfix)
    finish_restart(postfix_reload)
    finish_restart(resolver)
    if training is not None:
        # After the restart: the new classifier settings (autolearn) are live while it learns.
        _bayes_training(name="Run one-shot Bayes training", payload=training, pending=training_due)
