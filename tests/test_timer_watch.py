"""timer_watch: what the collector calls a problem, the rules on its report, and the deploys' plans."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from ops_deploy.core import ConfigValidationError
from ops_deploy.core.secrets import SecretRef, SecretValues
from ops_deploy.helpers.probes import probe_command, probe_output
from ops_deploy.helpers.traefik import hash_password
from ops_deploy.services._metrics_httpd import problems
from ops_deploy.services._nyxmon_json_metrics import JsonMetricsCheck
from ops_deploy.services.timer_watch import (
    CREDENTIAL_FIELD,
    TimerPolicy,
    TimerWatchChecksConfig,
    TimerWatchConfig,
    deploy_timer_watch,
    deploy_timer_watch_checks,
    watch_rules,
)
from ops_deploy.services.timer_watch import deploy as implementation
from ops_deploy.testing import FakeRun, run_deploy_fake
from tests import fakehost
from tests.metrics_httpd_fixtures import PIN, running

VALUE = "fixture-endpoint-password"
SECRETS = SecretValues(SecretRef("secrets/fixture.yml"), {CREDENTIAL_FIELD: VALUE})
BIND = "100.64.0.7"
MINUTE, HOUR, DAY = 60, 3600, 86400
# 2026-12-28 12:00:00 UTC
NOW = 1798459200.0
SCRIPT = Path(implementation.__file__).parent / "files" / "timer_watch.py"


def load_collector() -> ModuleType:
    spec = importlib.util.spec_from_file_location("timer_watch_collector", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


collector = load_collector()


class Host:
    """A host's systemd, as far as the collector asks it. Times are ages in seconds."""

    def __init__(self) -> None:
        self.timers: dict[str, dict[str, Any]] = {}
        self.services: dict[str, dict[str, Any]] = {}
        # OnCalendar expression -> period; its runs lie on whole multiples of the period.
        self.periods = {"hourly": HOUR, "daily": DAY, "*:0/5": 5 * MINUTE}
        self.unreadable: set[str] = set()

    def add(self, name: str, spec: str = "daily", age: float = HOUR, **changes: Any) -> None:
        """A healthy timer whose last run started ``age`` ago and took a minute."""

        timer = {
            "Id": f"{name}.timer",
            "LoadState": "loaded",
            "ActiveState": "active",
            "UnitFileState": "enabled",
            "FragmentPath": f"/etc/systemd/system/{name}.timer",
            "Unit": f"{name}.service",
            "LastTriggerUSec": collector.time.strftime("%a %Y-%m-%d %H:%M:%S UTC", collector.time.gmtime(NOW - age)),
            "TimersCalendar": f"{{ OnCalendar={spec} ; next_elapse=x }}",
            "RandomizedDelayUSec": "0",
            "AccuracyUSec": "1min",
            "ActiveEnterTimestamp": f"@{int(NOW - 30 * DAY)}",
        }
        service = {
            "Id": f"{name}.service",
            "ActiveState": "inactive",
            "SubState": "dead",
            "Type": "oneshot",
            "Result": "success",
            "TimeoutStartUSec": "infinity",
            "InactiveExitTimestamp": f"@{int(NOW - age)}",
            "InactiveEnterTimestamp": f"@{int(NOW - age + MINUTE)}",
            "ConditionTimestamp": f"@{int(NOW - age)}",
        }
        for key, value in changes.items():
            (service if key in collector.SERVICE_KEYS else timer)[key] = value
        self.timers[name], self.services[name] = timer, service

    def run(self, argv: list[str], **env: str) -> str:
        if argv[0] == "systemd-analyze":
            spec, base = argv[-1], int(argv[3].removeprefix("--base-time=@"))
            if spec in self.unreadable:
                raise ValueError(spec)
            period = self.periods[spec]
            runs = [base - base % period + period * step for step in (1, 2)]
            return "".join(
                f"    {label}: x CET\n       (in UTC): "
                + collector.time.strftime("%a %Y-%m-%d %H:%M:%S UTC", collector.time.gmtime(run))
                + "\n"
                for label, run in zip(("Next elapse", "Iteration #2"), runs, strict=True)
            )
        if "--value" in argv:
            return " ".join(f"{name}.timer" for name in self.timers)
        if "list-unit-files" in argv or "list-units" in argv:
            return "template@.timer enabled\n" + "".join(f"{name}.timer enabled\n" for name in self.timers)
        assert env == {"TZ": "UTC"}
        units = argv[argv.index("--") + 1 :]
        known = {v["Id"]: v for v in (*self.timers.values(), *self.services.values())}
        return "\n\n".join("\n".join(f"{k}={v}" for k, v in known[unit].items()) for unit in units)


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch) -> Host:
    fake = Host()
    monkeypatch.setattr(collector, "run", fake.run)
    return fake


def collect(
    timers: dict[str, Any] | None = None, state: dict[str, Any] | None = None, jobs: Any = None, now: float = NOW
) -> tuple[dict[str, Any], dict[str, Any]]:
    config = {"unit_dirs": ["/etc/systemd/system"], "timers": timers or {}, "jobs": jobs or {}}
    report, remembered = collector.collect(config, state or {}, now, NOW - 40 * DAY)
    return report, remembered


def verdict(name: str, policy: dict[str, Any] | None = None, state: dict[str, Any] | None = None) -> str:
    report, _ = collect({name: policy or {}}, state)
    text: str = report["timers"][name]
    return text


# -- the collector --------------------------------------------------------------------------------


def test_a_healthy_host_has_nothing_to_say(host: Host) -> None:
    host.add("backup")
    host.add("poll", "*:0/5", age=4 * MINUTE)
    host.add("skipped", Result="exec-condition")
    host.add("packaged", Result="exit-code", FragmentPath="/usr/lib/systemd/system/packaged.timer")

    report, state = collect({"backup": {}})

    assert report["timers"] == {"backup": "ok"}
    assert report["unlisted"] == "none"
    assert report["unlisted_names"] == ["poll", "skipped"]
    assert report["watched"] == 3
    assert state == {}


def test_a_timer_nobody_listed_is_watched_by_name(host: Host) -> None:
    host.add("new-job", Result="exit-code", ActiveState="failed")

    report, _ = collect()

    assert report["unlisted"] == "new-job: failing for 59 min (exit-code)"


def test_a_rare_job_alarms_at_its_first_failure(host: Host) -> None:
    host.add("backup", Result="exit-code")

    assert verdict("backup") == "failing for 59 min (exit-code)"
    assert verdict("backup", {"failing_hours": 30}) == "ok"


def test_a_frequent_job_alarms_only_when_it_keeps_failing(host: Host) -> None:
    host.add("poll", "*:0/5", age=4 * MINUTE, Result="timeout")

    report, state = collect({"poll": {}})
    assert report["timers"]["poll"] == "ok"
    assert state["poll"] == {"failing_since": NOW - 3 * MINUTE, "result": "timeout"}

    assert verdict("poll", state={"poll": {"failing_since": NOW - 31 * MINUTE}}) == "failing for 31 min (timeout)"


def test_a_success_forgets_the_failure(host: Host) -> None:
    host.add("poll", "*:0/5", age=4 * MINUTE)

    report, state = collect({"poll": {}}, {"poll": {"failing_since": NOW - DAY, "result": "timeout"}})

    assert report["timers"]["poll"] == "ok"
    assert state == {}


@pytest.mark.parametrize("running_again", [False, True])
def test_a_failure_survives_a_reboot_and_a_running_retry(host: Host, running_again: bool) -> None:
    since = {"failing_since": NOW - 5 * HOUR, "result": "exit-code"}
    if running_again:
        host.add("backup", age=MINUTE, SubState="start", InactiveEnterTimestamp="")
        host.services["backup"]["ActiveState"] = "activating"
    else:
        host.add("backup", InactiveExitTimestamp="", InactiveEnterTimestamp="")

    assert verdict("backup", state={"backup": since}) == "failing for 5 h (exit-code)"


def test_a_service_that_cannot_be_spawned_has_failed_without_any_start_time(host: Host) -> None:
    host.add("backup", Result="resources", InactiveExitTimestamp="", InactiveEnterTimestamp="")
    host.services["backup"]["ActiveState"] = "failed"

    report, state = collect({"backup": {}})
    assert report["timers"]["backup"] == "failing for 0 min (resources)"
    assert state["backup"]["failing_since"] == NOW


def test_a_service_held_back_by_a_unit_it_requires(host: Host) -> None:
    long_ago = f"@{int(NOW - 8 * DAY)}"
    held = {key: long_ago for key in ("InactiveExitTimestamp", "InactiveEnterTimestamp", "ConditionTimestamp")}
    host.add("backup", age=5 * HOUR, **held)
    assert verdict("backup") == "service does not start for 5 h"

    # A frequent timer keeps firing: the first held run counts.
    host.add("poll", "*:0/5", age=MINUTE, **held)
    report, state = collect({"poll": {}})
    assert report["timers"]["poll"] == "ok"
    assert state["poll"]["blocked_since"] == NOW - MINUTE
    assert verdict("poll", state={"poll": {"blocked_since": NOW - 3 * HOUR}}) == "service does not start for 3 h"


def test_a_run_skipped_by_a_condition_or_from_the_stamp_file_is_no_held_run(host: Host) -> None:
    long_ago = f"@{int(NOW - 8 * DAY)}"
    host.add("job", age=5 * HOUR, InactiveExitTimestamp=long_ago, InactiveEnterTimestamp=long_ago)
    assert verdict("job") == "ok"

    # After a boot, or a restart of a new timer: the stamp file is all there is.
    host.add("job", age=5 * HOUR, InactiveExitTimestamp="", InactiveEnterTimestamp="", ConditionTimestamp="")
    host.timers["job"]["ActiveEnterTimestamp"] = f"@{int(NOW - 4.9 * HOUR)}"
    assert verdict("job") == "ok"


def test_a_timer_that_fired_during_a_run_started_by_hand(host: Host) -> None:
    start = f"@{int(NOW - 5.2 * HOUR)}"
    host.add("job", age=5 * HOUR, InactiveExitTimestamp=start, ConditionTimestamp=start)
    host.services["job"]["InactiveEnterTimestamp"] = f"@{int(NOW - 4 * HOUR)}"

    assert verdict("job") == "ok"


def test_a_retry_by_systemd_itself_gets_two_hours(host: Host) -> None:
    host.add("digest", Result="exit-code", SubState="auto-restart")
    host.services["digest"]["ActiveState"] = "activating"

    assert verdict("digest") == "ok"
    assert verdict("digest", state={"digest": {"failing_since": NOW - 3 * HOUR}}) == "failing for 3 h (exit-code)"


def test_an_enabled_timer_with_a_broken_unit_file(host: Host) -> None:
    host.add("typo")
    host.timers["typo"].update(LoadState="bad-setting", ActiveState="inactive", Unit="")
    host.add("masked")
    host.timers["masked"].update(LoadState="masked", ActiveState="inactive")

    report, _ = collect()

    assert report["unlisted"] == "typo: unit file cannot be loaded (bad-setting)"


@pytest.mark.parametrize(
    ("spec", "age", "expected"),
    [
        ("*:0/5", 30 * MINUTE, "ok"),
        ("*:0/5", 50 * MINUTE, "overdue for 45 min"),
        # Due at 00:00, checked at 12:00: a period, at most six hours, on top.
        ("daily", 13 * HOUR, "overdue for 12 h"),
        ("daily", 11 * HOUR, "ok"),
    ],
)
def test_overdue(host: Host, spec: str, age: float, expected: str) -> None:
    host.add("job", spec, age=age)

    assert verdict("job") == expected


def test_the_random_delay_of_the_timer_is_not_late(host: Host) -> None:
    host.add("job", age=13 * HOUR, RandomizedDelayUSec="7h")

    assert verdict("job") == "ok"


def test_a_timer_without_a_calendar(host: Host) -> None:
    host.add("job", age=20 * MINUTE)
    del host.timers["job"]["TimersCalendar"]
    host.timers["job"]["TimersMonotonic"] = "{ OnUnitActiveUSec=5min ; next_elapse=x }"
    assert verdict("job") == "ok"

    host.timers["job"]["TimersMonotonic"] = "{ OnBootUSec=5min ; next_elapse=x }"
    host.timers["job"]["LastTriggerUSec"] = ""
    assert verdict("job") == "ok"


@pytest.mark.parametrize(
    ("spec", "limit", "policy", "age", "expected"),
    [
        # Its own limit and a margin.
        ("daily", "2h", {}, 3 * HOUR, "ok"),
        ("daily", "2h", {}, 5 * HOUR, "running for 5 h"),
        # No limit: twelve periods, one to six hours.
        ("*:0/5", "infinity", {}, 50 * MINUTE, "ok"),
        ("*:0/5", "infinity", {}, 61 * MINUTE, "running for 61 min"),
        ("daily", "infinity", {}, 7 * HOUR, "running for 7 h"),
        ("daily", "infinity", {"max_runtime_hours": 30}, 14 * HOUR, "ok"),
    ],
)
def test_a_hanging_run(host: Host, spec: str, limit: str, policy: dict[str, Any], age: float, expected: str) -> None:
    host.add("job", spec, age=age, SubState="start", TimeoutStartUSec=limit)
    host.services["job"]["ActiveState"] = "activating"

    assert verdict("job", policy) == expected


def test_an_enabled_timer_that_is_not_active(host: Host) -> None:
    host.add("job")
    host.timers["job"].update(ActiveState="inactive", InactiveEnterTimestamp=f"@{int(NOW - 3 * HOUR)}")

    assert verdict("job") == "timer enabled but not active for 3 h"

    host.timers["job"]["InactiveEnterTimestamp"] = f"@{int(NOW - HOUR)}"
    assert verdict("job") == "ok"


def test_a_listed_timer_that_is_gone(host: Host) -> None:
    report, state = collect({"job": {}})
    assert report["timers"]["job"] == "ok"
    assert state == {"job": {"missing_since": NOW}}

    report, state = collect({"job": {}}, state, now=NOW + 3 * HOUR)
    assert report["timers"]["job"] == "not installed or disabled for 3 h"
    assert state == {"job": {"missing_since": NOW}}


def test_a_timer_that_cannot_be_judged_does_not_hide_the_others(host: Host) -> None:
    host.unreadable.add("odd")
    host.add("bad", "odd")
    host.add("good")

    report, _ = collect({"bad": {}, "good": {}})

    assert report["timers"] == {"bad": "unreadable (ValueError)", "good": "ok"}


@pytest.mark.parametrize("zone_lines", [True, False])
def test_next_runs_reads_both_forms_of_systemd_analyze(monkeypatch: pytest.MonkeyPatch, zone_lines: bool) -> None:
    local = (
        "Normalized form: *-*-* 05:00:00\n    Next elapse: Tue 2026-12-29 05:00:00 CET\n"
        "       (in UTC): Tue 2026-12-29 04:00:00 UTC\n       From now: 17h left\n"
        "   Iteration #2: Wed 2026-12-30 05:00:00 CET\n       (in UTC): Wed 2026-12-30 04:00:00 UTC\n"
    )
    utc = (
        "Normalized form: *-*-* 04:00:00\n    Next elapse: Tue 2026-12-29 04:00:00 UTC\n"
        "       From now: 17h left\n   Iteration #2: Wed 2026-12-30 04:00:00 UTC\n"
    )
    monkeypatch.setattr(collector, "run", lambda argv: local if zone_lines else utc)

    assert collector.next_runs("x", NOW) == [NOW + 16 * HOUR, NOW + 40 * HOUR]


def test_times_and_spans() -> None:
    assert collector.epoch("@1798459200") == NOW
    assert collector.epoch("Mon 2026-12-28 12:00:00 UTC") == NOW
    assert collector.epoch("") == collector.epoch("n/a") == 0
    assert collector.seconds("1h 5min 7s") == HOUR + 5 * MINUTE + 7
    assert collector.seconds("infinity") is None


def test_logged_jobs(tmp_path: Path, host: Host) -> None:
    log = tmp_path / "cleanup.log"
    job = {"log": str(log), "success": r"^Complete: \d+ deleted", "max_age_hours": 30}

    def judged(text: str | None, age: float, state: dict[str, Any] | None = None) -> str:
        log.unlink(missing_ok=True)
        if text is not None:
            log.write_text(text)
            os.utime(log, (NOW - age, NOW - age))
        report, _ = collect(jobs={"cleanup": job}, state={"job cleanup": state or {}})
        result: str = report["jobs"]["cleanup"]
        return result

    assert judged("Complete: 3 deleted\n\n", 29 * HOUR) == "ok"
    assert judged("Complete: 3 deleted\n", 31 * HOUR) == "last success 31 h ago"
    # A run in progress, or one that failed: the last success it saw still counts.
    for text in ("Deleting 1 of 3\n", "", None):
        assert judged(text, 0, {"success": NOW - 25 * HOUR}) == "ok"
        assert judged(text, 0, {"success": NOW - 31 * HOUR}) == "last success 31 h ago"
        assert judged(text, 0) == "ok"
        assert judged(text, 0, {"watched_since": NOW - 31 * HOUR}) == "no success in the log for 31 h"


def test_a_job_that_cannot_be_judged_does_not_hide_the_timers(tmp_path: Path, host: Host) -> None:
    host.add("backup")
    log = tmp_path / "a.log"
    log.write_text("done\n")
    report, _ = collect(
        {"backup": {}}, jobs={"a": {"log": str(log), "success": "(?P<time>x)?done", "max_age_hours": 1}}
    )

    assert report["timers"] == {"backup": "ok"}
    assert report["jobs"] == {"a": "unreadable (TypeError)"}


def test_logged_jobs_with_their_own_time_read_the_rotated_log(tmp_path: Path) -> None:
    log = tmp_path / "refresh.log"
    job = {"log": str(log), "success": r"^(?P<time>\S+) Restore success target=site ", "max_age_hours": 30}
    rotated = "2026-12-28T02:00:00+01:00 Restore success target=site x\n2026-12-28T03:00:00+01:00 failed target=site\n"
    Path(f"{log}.1").write_text(rotated)
    log.write_text("2026-12-28T04:00:00+01:00 Restore success target=other x\n")

    assert collector.judge_job(job, {}, NOW)[0] == "ok"
    assert collector.judge_job(job, {}, NOW + DAY)[0] == "last success 35 h ago"


def test_the_report_is_written_for_the_endpoint_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host: Host
) -> None:
    host.add("poll", "*:0/5", age=4 * MINUTE, Result="timeout")
    config = tmp_path / "config.json"
    config.write_text(implementation.render_config(endpoint_cfg()))
    monkeypatch.setattr(collector, "boot_time", lambda: NOW - DAY)
    monkeypatch.setattr(collector.time, "time", lambda: NOW)
    monkeypatch.setattr("sys.argv", ["timer_watch.py", "--config", str(config), "--state-dir", str(tmp_path)])

    assert collector.main() == 0

    report = json.loads((tmp_path / "report.json").read_text())
    assert (report["generated_at"], report["watched"], report["unlisted"]) == (NOW, 1, "none")
    assert "poll" in json.loads((tmp_path / "state.json").read_text())
    assert (tmp_path / "report.json").stat().st_mode & 0o777 == 0o640


# -- config and rules -------------------------------------------------------------------------------


def endpoint_cfg(**changes: Any) -> TimerWatchConfig:
    fields: dict[str, Any] = {
        **PIN,
        "auth_user": "nyxmon",
        "bind": BIND,
        "secrets": "secrets/fixture.yml",
        "timers": {"backup": {}, "scrub@pool": {"max_runtime_hours": 30, "minor": True}},
        "jobs": {"cleanup": {"log": "/home/app/cleanup.log", "success": "^done", "max_age_hours": 30}},
    }
    return TimerWatchConfig.model_validate({**fields, **changes})


@pytest.mark.parametrize(
    "change",
    [
        {"timers": {"backup.timer": {}}},
        {"timers": {"backup": {"max_runtime_hours": 0}}},
        {"timers": {"backup": {"other": 1}}},
        {"jobs": {"cleanup": {"log": "relative.log", "success": "^done", "max_age_hours": 30}}},
        {"jobs": {"cleanup": {"log": "/a.log", "success": "(", "max_age_hours": 30}}},
        {"unit_dirs": []},
        {"auth_user": "CHANGE_ME"},
    ],
)
def test_bad_configs_are_refused(change: dict[str, Any]) -> None:
    with pytest.raises(ConfigValidationError):
        endpoint_cfg(**change)


def test_every_listed_timer_has_a_rule_that_names_it() -> None:
    cfg = endpoint_cfg()

    rules = [(r["path"], r["op"], r["value"], r["severity"]) for r in watch_rules(cfg.timers, cfg.jobs)]

    assert rules == [
        ("$.meta.age_seconds", "<", 2400, "critical"),
        ("$.timers.backup", "==", "ok", "critical"),
        ("$.timers.scrub@pool", "==", "ok", "warning"),
        ("$.jobs.cleanup", "==", "ok", "critical"),
        ("$.unlisted", "==", "none", "critical"),
    ]


def test_the_host_config_keeps_the_monitoring_severity_out() -> None:
    assert json.loads(implementation.render_config(endpoint_cfg()))["timers"] == {
        "backup": {},
        "scrub@pool": {"max_runtime_hours": 30},
    }


def test_the_endpoint_argv_is_a_valid_metrics_httpd_command_line() -> None:
    assert problems(implementation.httpd_endpoint(endpoint_cfg(), BIND)) == []


# -- the deploys ------------------------------------------------------------------------------------


def deployed(report: str = "present", **files: str) -> FakeRun:
    """The deploy on a host that has everything, except for the ``files`` given with other content."""

    cfg = endpoint_cfg()
    unit_dir = "/etc/systemd/system"
    contents = {
        str(implementation.SCRIPT_PATH): implementation.SCRIPT,
        str(implementation.CONFIG_PATH): implementation.render_config(cfg),
        f"{unit_dir}/{implementation.COLLECTOR}.service": implementation.render_collector_service(cfg),
        f"{unit_dir}/{implementation.COLLECTOR}.timer": implementation.render_collector_timer(),
        f"{unit_dir}/{cfg.service_name}.service": implementation.render_endpoint_unit(cfg, BIND),
        **files,
    }
    responses: dict[Any, Any] = {
        **fakehost.UBUNTU,
        **fakehost.accounts({"metrics": "/home/metrics"}),
        **fakehost.deb_installed(*cfg.packages),
        **fakehost.directory(unit_dir),
        **fakehost.directory(str(implementation.SCRIPT_PATH.parent)),
        **fakehost.directory(str(implementation.CONFIG_PATH.parent)),
        **fakehost.stat(str(cfg.site_path), group="metrics", mode="drwxr-x---"),
        **fakehost.stat(str(cfg.htpasswd_dir), group="metrics", mode="drwxr-x---"),
        **fakehost.file(str(cfg.htpasswd_path), f"nyxmon:{hash_password(VALUE)}\n"),
        **fakehost.stat(str(cfg.htpasswd_path), group="metrics", mode="-rw-r-----"),
        **fakehost.service(f"{implementation.COLLECTOR}.timer"),
        **fakehost.service(f"{cfg.service_name}.service"),
        **running(cfg.service_name),
        probe_command(f"if test -e {cfg.report_path}; then echo present; else echo absent; fi"): probe_output(report),
    }
    for path, content in contents.items():
        responses.update(fakehost.file(path, content))
    result = run_deploy_fake(deploy_timer_watch, cfg, SECRETS, responses=responses)
    assert result.succeeded, result.error
    return result


def test_a_converged_host_is_left_alone() -> None:
    assert deployed().mutating_changed_ops == []


@pytest.mark.parametrize("cause", ["missing report", "new config"])
def test_a_new_config_or_a_missing_report_runs_the_collector_once(cause: str) -> None:
    result = deployed("absent") if cause == "missing report" else deployed(**{str(implementation.CONFIG_PATH): "{}"})

    names = result.mutating_changed_ops
    assert sum("Write the timer report once" in name for name in names) == 1
    assert not any("Restart" in name for name in names)


def test_the_password_never_reaches_a_command_line() -> None:
    result = deployed("absent")

    assert not any(VALUE in command for command in result.executed_commands)


CHECK = JsonMetricsCheck(
    service_name="Timers",
    name="Timers example",
    check_interval=600,
    data={
        "url": "http://host.example.invalid:9111/.well-known/timers",
        "checks": watch_rules({"backup": TimerPolicy()}),
    },
    auth_username="nyxmon",
)
PROBE = " probe /home/nyxmon/site/db.sqlite3 Timers "


def test_a_missing_check_is_upserted_with_the_password_on_stdin_only() -> None:
    cfg = TimerWatchChecksConfig(secrets="secrets/fixture.yml", checks=(CHECK,))

    result = run_deploy_fake(deploy_timer_watch_checks, cfg, SECRETS, responses={PROBE: ["check absent"]})

    assert result.succeeded, result.error
    assert result.mutating_changed_ops == ["Timer watch Nyxmon checks | Upsert Nyxmon check Timers example"]
    (upsert,) = [(c, s) for c, s in result.stdin if " apply " in c]
    assert json.loads(upsert[1])["data"]["auth"] == {"username": "nyxmon", "password": VALUE}
    assert VALUE not in result.all_text()


@pytest.mark.parametrize(
    ("checks", "message"),
    [
        ((CHECK.model_copy(update={"auth_username": None}),), "auth_username"),
        ((CHECK, CHECK), "unique"),
        ((), "checks"),
    ],
)
def test_bad_checks_are_refused(checks: tuple[JsonMetricsCheck, ...], message: str) -> None:
    with pytest.raises(ConfigValidationError, match=message):
        TimerWatchChecksConfig(secrets="secrets/fixture.yml", checks=checks)
