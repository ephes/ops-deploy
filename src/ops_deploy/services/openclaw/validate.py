"""The role's ``tasks/validate.yml``, evaluated as the role evaluates it.

``files/validate.yml`` is the role's file, byte for byte. Every
``ansible.builtin.assert`` task in it runs here with its ``when``, ``loop``
and ``vars`` against the resolved variables (:mod:`.variables`), so the port
accepts exactly what the role accepts. The two asserts on registered ``stat``
results (the ``mc`` client binary, the prepared CA bundle) need the host:
:func:`host_checks` returns them as shell tests, which the deploy runs as
read-only operations before any change.

The two asserts of ``tasks/metrics.yml`` (credentials and bind/port, the
synthetic canary bounds) are kept here as the role writes them
(:data:`METRICS_ASSERTS`) and run with the others, before any change.

A failure names the task and the first failing expression, never a value:
several of the asserts read credentials (the role marks them ``no_log``).
"""

from __future__ import annotations

import re
import shlex
from functools import cache
from typing import Any

import yaml

from ops_deploy.services.openclaw.variables import FILES, evaluate, to_bool

HOST_REGISTERED = ("openclaw_weeknotes_s3_mc_stat", "openclaw_ca_bundle")

# tasks/metrics.yml's asserts; the block's ``when`` is folded into each task's.
METRICS_ASSERTS = r"""
- name: metrics | Validate required variables
  ansible.builtin.assert:
    that:
      - openclaw_metrics_endpoint_auth_user is defined
      - openclaw_metrics_endpoint_auth_user != "CHANGEME"
      - openclaw_metrics_endpoint_auth_user | length > 0
      - openclaw_metrics_endpoint_auth_password is defined
      - openclaw_metrics_endpoint_auth_password != "CHANGEME"
      - openclaw_metrics_endpoint_auth_password | length > 0
      - openclaw_metrics_endpoint_bind | length > 0
      - openclaw_metrics_endpoint_port | int > 0
      - openclaw_metrics_endpoint_port | int <= 65535
  when: openclaw_metrics_endpoint_enabled | bool

- name: metrics | Validate synthetic canary settings
  ansible.builtin.assert:
    that:
      - openclaw_metrics_endpoint_synthetic_canary_session_id is string
      - openclaw_metrics_endpoint_synthetic_canary_session_id is match('^probe-[a-z0-9-]+\\Z')
      - openclaw_metrics_endpoint_synthetic_canary_message | trim | length > 0
      - openclaw_metrics_endpoint_synthetic_canary_expected_text | trim | length > 0
      - openclaw_metrics_endpoint_synthetic_canary_state_path | length > 0
      - openclaw_metrics_endpoint_synthetic_canary_sessions_dir | length > 0
      - openclaw_metrics_endpoint_synthetic_canary_interval | int >= 300
      - openclaw_metrics_endpoint_synthetic_canary_timeout | int > 0
      - openclaw_metrics_endpoint_synthetic_canary_timeout | int <= 120
      - openclaw_metrics_endpoint_synthetic_canary_max_attempts | int >= 1
      - openclaw_metrics_endpoint_synthetic_canary_max_attempts | int <= 3
      - openclaw_metrics_endpoint_synthetic_canary_retry_delay_seconds | int >= 0
      - openclaw_metrics_endpoint_synthetic_canary_retry_delay_seconds | int <= 60
      - openclaw_metrics_endpoint_synthetic_canary_session_retention_seconds | int >= 0
      - openclaw_metrics_endpoint_synthetic_canary_output_max_chars | int >= 32
  when:
    - openclaw_metrics_endpoint_enabled | bool
    - openclaw_metrics_endpoint_synthetic_canary_enabled | bool
"""


class ValidationError(ValueError):
    """An assert of the role's validate.yml failed (message without values)."""


@cache
def tasks() -> list[dict[str, Any]]:
    loaded: list[dict[str, Any]] = yaml.safe_load((FILES / "validate.yml").read_text())
    metrics: list[dict[str, Any]] = yaml.safe_load(METRICS_ASSERTS)
    return loaded + metrics


def _conditions(value: Any) -> list[str]:
    if value is None:
        return []
    return [str(item) for item in value] if isinstance(value, list) else [str(value)]


def _template(value: Any, context: dict[str, Any]) -> Any:
    if isinstance(value, str) and value.strip().startswith("{{") and value.strip().endswith("}}"):
        return evaluate(value.strip()[2:-2], context)
    return value


def _true(expression: str, context: dict[str, Any]) -> bool:
    result = evaluate(expression, context)
    if not isinstance(result, bool):
        # ansible-core 2.19+ refuses a conditional that is not a boolean.
        raise TypeError("conditional result is not a boolean")
    return result


def run_asserts(
    tasks: list[dict[str, Any]], variables: dict[str, Any], *, skip: tuple[str, ...] = HOST_REGISTERED
) -> None:
    """Evaluate every ``ansible.builtin.assert`` of ``tasks`` (with ``when``, ``loop`` and ``vars``).

    Asserts that name a variable of ``skip`` (results the host registers) are
    left out. Raises :class:`ValidationError` naming the task and expression.
    """

    for task in tasks:
        check = task.get("ansible.builtin.assert")
        if check is None:
            continue
        expressions = _conditions(check["that"])
        if any(name in expression for expression in expressions for name in skip):
            continue
        try:
            items = _template(task["loop"], dict(variables)) if "loop" in task else [None]
            for item in items:
                scoped = dict(variables) if item is None else {**variables, "item": item}
                # Task vars are templated per item, in order (they may read ``item`` and each other).
                for key, value in (task.get("vars") or {}).items():
                    scoped[key] = _template(value, scoped)
                if not all(_true(condition, scoped) for condition in _conditions(task.get("when"))):
                    continue
                for expression in expressions:
                    if not _true(expression, scoped):
                        raise ValidationError(f"{task['name']}: `{expression.strip()}` is false")
        except ValidationError:
            raise
        except Exception as error:
            # Undefined variables and type errors fail the role's assert too.
            raise ValidationError(f"{task['name']}: {type(error).__name__}") from None


def validate(variables: dict[str, Any]) -> None:
    """Run every assert of validate.yml (and metrics.yml) that needs no host; raise :class:`ValidationError`."""

    run_asserts(tasks(), variables)
    # Not in the role: the reminder delivery target is ops-deploy's own variable.
    deliver_to = str(variables.get("openclaw_weeknotes_reminder_deliver_to") or "").strip()
    if to_bool(variables["openclaw_weeknotes_enabled"]) and deliver_to and not re.fullmatch(r"-?[0-9]+", deliver_to):
        raise ValidationError("weeknotes reminder: openclaw_weeknotes_reminder_deliver_to must be a Telegram chat id")
    # Not in the role either: retiring the todo function removes the todo and snooze
    # command skill directories, so it needs the weeknotes deploy and a weeknotes skill
    # of its own name (the handler in that directory serves /note too).
    if not to_bool(variables["openclaw_weeknotes_todo_enabled"]):
        if not to_bool(variables["openclaw_weeknotes_enabled"]):
            raise ValidationError(
                "weeknotes todo: openclaw_weeknotes_todo_enabled false needs openclaw_weeknotes_enabled true"
            )
        if variables["openclaw_weeknotes_skill_name"] in ("todo", "snooze"):
            raise ValidationError(
                "weeknotes todo: openclaw_weeknotes_skill_name must not be todo or snooze "
                "while the todo function is off"
            )


def host_checks(variables: dict[str, Any]) -> list[tuple[str, str]]:
    """(task name, shell test) of the stat-based asserts that apply to ``variables``."""

    checks: list[tuple[str, str]] = []
    if to_bool(variables["openclaw_weeknotes_enabled"]) and variables["openclaw_weeknotes_backend"] == "s3":
        mc = shlex.quote(str(variables["openclaw_weeknotes_s3_mc_host_path"]))
        checks.append(("validate | Weeknotes S3 client binary is executable", f"test -e {mc} && test -x {mc}"))
    if len(variables["openclaw_ca_store_path"]) > 0:
        bundle = shlex.quote(str(variables["openclaw_ca_store_path"]) + "/bundle.pem")
        checks.append(
            (
                "validate | Require prepared replacement CA bundle before activation",
                f"test -f {bundle} && test ! -L {bundle}",
            )
        )
    return checks


__all__ = ["ValidationError", "host_checks", "run_asserts", "validate"]
