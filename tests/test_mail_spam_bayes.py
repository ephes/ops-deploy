"""mail_spam: Bayes autolearn switch and the one-shot training (deploy step and host script)."""

from __future__ import annotations

import importlib.util
import io
import json
import re
import subprocess
import urllib.error
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, cast

import pytest
from pydantic import ValidationError
from pyinfra.api import deploy

from ops_deploy.core.config import ConfigValidationError
from ops_deploy.core.secrets import SecretRef, SecretValues
from ops_deploy.helpers.probes import FAILED
from ops_deploy.services.mail_spam import MailSpamConfig
from ops_deploy.services.mail_spam.config import BayesTraining, TrainingSource
from ops_deploy.services.mail_spam.deploy import _bayes_training, training_payload, training_pending
from ops_deploy.services.mail_spam.render import render_role
from ops_deploy.testing import run_deploy_fake

SCRIPT = Path(__file__).parents[1] / "src/ops_deploy/services/mail_spam/files/bayes_training.py"
# Synthetic values only.
REDIS_PASSWORD = "synthetic-redis-password"
SECRETS = SecretValues(SecretRef("mail-secrets.yml"), {"redis_password": REDIS_PASSWORD})
SPAM = TrainingSource(learn="spam", user="user@example.test", query=("mailbox", "Junk", "ALL"), limit=50)
HAM = TrainingSource(learn="ham", user="user@example.test", query=("mailbox", "INBOX", "SAVEDBEFORE", "2026-03-01"))


def training(**changes: Any) -> BayesTraining:
    return BayesTraining(**{"id": "retrain-1", "reset": True, "sources": (SPAM, HAM), "min_learns": 10, **changes})


def test_autolearn_renders_the_setting() -> None:
    for value, text in ((True, "autolearn = true;"), (False, "autolearn = false;")):
        body = render_role("local.d/classifier-bayes.conf.j2", MailSpamConfig(bayes_autolearn=value), SECRETS)
        assert text in body.splitlines()
        assert 'backend = "redis";' in body.splitlines()
    assert MailSpamConfig().bayes_autolearn is True


@pytest.mark.parametrize(
    "fields",
    [
        {"user": "no-at-sign"},
        {"user": "a b@example.test"},
        {"query": ()},
        {"query": ("-A",)},
        {"query": ("mailbox", "Junk\nALL")},
        {"query": ("x" * 201,)},
        {"limit": 0},
        {"limit": 10001},
        {"learn": "junk"},
    ],
)
def test_training_source_refuses_unsafe_or_empty_input(fields: dict[str, Any]) -> None:
    values: dict[str, Any] = {"learn": "spam", "user": "user@example.test", "query": ("ALL",), **fields}
    with pytest.raises(ValidationError, match="TrainingSource"):
        TrainingSource(**values)


@pytest.mark.parametrize(
    "fields",
    [
        {"id": "Upper"},
        {"id": "../x"},
        {"sources": ()},
        {"sources": (SPAM,)},  # a reset must relearn both classes
        {"min_learns": 51},  # SPAM can learn only 50
        {"min_learns": -1},
        {"sources": (*tuple(SPAM.model_copy(update={"limit": 10000}) for _ in range(3)), HAM)},
    ],
)
def test_training_refuses_unsafe_or_one_sided_input(fields: dict[str, Any]) -> None:
    with pytest.raises(ValidationError, match="BayesTraining"):
        training(**fields)


def test_training_without_reset_may_learn_one_class() -> None:
    assert training(reset=False, sources=(SPAM,)).sources == (SPAM,)


def test_training_needs_redis_and_the_controller() -> None:
    MailSpamConfig(bayes_training=training())
    for changes in ({"redis_enabled": False}, {"web_enabled": False}):
        with pytest.raises(ConfigValidationError, match="MailSpamConfig"):
            MailSpamConfig(bayes_training=training(), **changes)
    with pytest.raises(ConfigValidationError, match="MailSpamConfig"):
        MailSpamConfig(bayes_training_state_dir="/var/lib/../etc")


def test_payload_carries_the_redis_credential_only_for_a_reset() -> None:
    assert training_payload(MailSpamConfig(), SECRETS) is None
    reset = training_payload(MailSpamConfig(bayes_training=training()), SECRETS)
    assert reset is not None
    assert REDIS_PASSWORD not in repr(reset)
    values = json.loads(reset.get_secret_value())
    assert values["redis_password"] == REDIS_PASSWORD
    assert values["min_learns"] == 10
    assert values["controller"] == "127.0.0.1:11334"
    assert values["sources"][0] == {
        "learn": "spam",
        "user": "user@example.test",
        "query": ["mailbox", "Junk", "ALL"],
        "limit": 50,
    }
    plain = training_payload(MailSpamConfig(bayes_training=training(reset=False)), SECRETS)
    assert plain is not None
    assert "redis_password" not in json.loads(plain.get_secret_value())


def applies(run: Any) -> list[str]:
    return [command for command in run.executed_commands if "' apply" in command]


def _run(answer: dict[str, Any] | None) -> Any:
    cfg = MailSpamConfig(bayes_training=training())
    payload = training_payload(cfg, SECRETS)
    assert payload is not None

    @deploy("Bayes training")
    def step() -> None:
        _bayes_training(name="Run one-shot Bayes training", payload=payload, pending=training_pending(cfg, payload))

    check = re.compile(r"python3 -I -c .* check", re.DOTALL)
    # None: the check itself failed (probe_command's marker line).
    response: Any = ["", FAILED] if answer is None else json.dumps(answer)
    return run_deploy_fake(step, responses={check: response})


def test_a_recorded_training_does_not_run_again() -> None:
    run = _run({"state": "done"})
    assert run.succeeded, run.error
    assert not applies(run)


def test_a_pending_training_runs_with_the_payload_on_stdin_only() -> None:
    run = _run({"state": "pending", "selected": [3, 7], "enough": True})
    assert run.succeeded, run.error
    found = applies(run)
    assert len(found) == 1
    assert not any(REDIS_PASSWORD in command for command in [*run.executed_commands, *run.fact_commands])
    assert any(REDIS_PASSWORD in text for _, text in run.stdin)


@pytest.mark.parametrize(
    "answer",
    [
        None,
        {"state": "odd"},
        {"state": "pending", "selected": [3, 0], "enough": True},
        {"state": "pending", "selected": [3], "enough": True},
        {"state": "pending", "selected": [3, 7], "enough": False},
    ],
)
def test_an_unknown_state_or_an_empty_source_stops_before_any_change(answer: dict[str, Any] | None) -> None:
    run = _run(answer)
    assert run.error is not None
    assert "nothing was changed" in str(run.error)
    assert not run.executed_commands


# The host script, with doveadm, rspamadm, the controller and Redis replaced.


@pytest.fixture
def trainer() -> ModuleType:
    spec = importlib.util.spec_from_file_location("owned_bayes_training", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


GUID = "a80a3b035ff0986953e60000a0a76237"


def dump(note: str = "x") -> bytes:
    """A statistics_dump of FakeRedis: its counters and its two token hashes."""

    return (
        f'"BAYES_SPAM_keys": ["RS"]\n"note": "{note}"\n'
        '"RS": {"learns_spam":"206","version":"2","learns_ham":"565"}\n'
        '"RS_123": {"S":"1"}\n"RS_456": {"H":"2"}\n'
    ).encode()


class Host:
    """doveadm search/fetch and rspamadm statistics_dump, recorded in call order."""

    def __init__(
        self,
        found: dict[str, int],
        dump: bytes | None = None,
        redis: dict[str, Any] | None = None,
        bayes: dict[str, Any] | None = None,
        statistics_dump: dict[str, Any] | None = None,
    ) -> None:
        self.found = found
        self.dump = globals()["dump"]() if dump is None else dump
        self.sections: dict[str, Any] = {
            "redis": {"servers": "localhost:6379", "password": "x"} if redis is None else redis,
            "classifier": {"bayes": {"backend": "redis", "cache": {}, "min_learns": 1, **(bayes or {})}},
            "statistics_dump": statistics_dump,
        }
        self.calls: list[str] = []

    def run(self, command: list[str], **kwargs: Any) -> SimpleNamespace:
        if command[:2] == ["doveadm", "search"]:
            mailbox = command[command.index("mailbox") + 1]
            self.calls.append("search " + mailbox)
            lines = "".join(f"{GUID} {uid}\n" for uid in range(1, self.found[mailbox] + 1))
            return SimpleNamespace(returncode=0, stdout=lines.encode())
        if command[:4] == ["doveadm", "-f", "pager", "fetch"]:
            return SimpleNamespace(returncode=0, stdout=b"text:\nSubject: " + command[-1].encode() + b"\n\nbody\n")
        if command[:3] == ["rspamadm", "configdump", "-j"]:
            section = self.sections[command[3]]
            if section is None:
                return SimpleNamespace(returncode=0, stdout=f"Section {command[3]} NOT FOUND\n".encode())
            return SimpleNamespace(returncode=0, stdout=json.dumps(section).encode())
        if command[:2] == ["rspamadm", "statistics_dump"]:
            self.calls.append("backup")
            kwargs["stdout"].write(self.dump)
            return SimpleNamespace(returncode=0 if self.dump else 1)
        raise AssertionError(command)


class FakeRedis:
    def __init__(
        self, members: set[bytes] | None = None, learns: tuple[int, int] = (206, 565), after: tuple[int, int] = (9, 9)
    ) -> None:
        self.members = {b"RS"} if members is None else members
        self.learns = learns
        self.after = after  # the learn counters once the reset deleted them and the training learned
        self.keys = [b"RS_123", b"RS_456", b"RS_keys_custom", b"learned_ids", b"learned_idsX", b"learned_ids_other"]
        self.deleted: list[bytes] = []

    def call(self, *args: bytes) -> Any:
        if args[0] == b"HMGET":
            return [str(value).encode() for value in self.learns]
        if args[0] == b"SMEMBERS":
            return list(self.members)
        if args[0] == b"DEL":
            self.deleted += args[1:]
            self.learns = self.after
            return len(args) - 1
        raise AssertionError(args)

    def scan(self, pattern: bytes) -> list[bytes]:
        prefix = pattern.rstrip(b"*")
        return [key for key in self.keys if key.startswith(prefix)]


def payload(tmp_path: Path, **changes: Any) -> dict[str, Any]:
    return {
        "id": "retrain-1",
        "reset": True,
        "sources": [
            {"learn": "spam", "user": "u@example.test", "query": ["mailbox", "Junk", "ALL"], "limit": 2},
            {"learn": "ham", "user": "u@example.test", "query": ["mailbox", "INBOX", "ALL"], "limit": 10},
        ],
        "state_dir": str(tmp_path / "state"),
        "controller": "127.0.0.1:11334",
        "redis_host": "localhost",
        "redis_port": 6379,
        "redis_password": REDIS_PASSWORD,
        "min_learns": 1,
        **changes,
    }


def run_main(
    trainer: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    values: dict[str, Any],
    mode: str,
    host: Host,
    outcome: str = "learned",
    redis: FakeRedis | None = None,
) -> tuple[dict[str, Any] | None, list[tuple[str, str]], int]:
    learned: list[tuple[str, str]] = []
    redis = redis or FakeRedis()

    def learn(controller: str, learn_class: str, message: bytes) -> str:
        host.calls.append("learn " + learn_class)
        learned.append((learn_class, message.decode()))
        return outcome

    monkeypatch.setattr(trainer.subprocess, "run", host.run)
    monkeypatch.setattr(trainer, "learn", learn)
    monkeypatch.setattr(trainer, "Redis", lambda *args: redis)
    # Rspamd reports the same learn counts as the default fake Redis holds.
    monkeypatch.setattr(
        trainer,
        "controller_learns",
        lambda controller: dict(zip(("BAYES_SPAM", "BAYES_HAM"), redis.learns, strict=True)),
    )

    # The tests do not run as root: the ownership check has its own test.
    def state_directory(path: Path, create: bool = True) -> Path | None:
        if not create and not path.exists():
            return None
        path.mkdir(mode=0o700, exist_ok=True)
        return path

    monkeypatch.setattr(trainer, "state_directory", state_directory)
    monkeypatch.setattr(trainer.sys, "stdin", io.StringIO(json.dumps(values)))
    code = 0
    try:
        trainer.main(mode)
    except trainer.Refused:
        code = 1
    out = capsys.readouterr().out.strip().splitlines()
    return (json.loads(out[-1]) if out else None), learned, code


def test_check_reports_selected_counts_and_changes_nothing(
    trainer: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    host = Host({"Junk": 5, "INBOX": 3})
    result, learned, code = run_main(trainer, monkeypatch, capsys, payload(tmp_path), "check", host)
    assert code == 0
    assert result == {"state": "pending", "selected": [2, 3], "enough": True}  # Junk limited to its newest two
    assert learned == []
    assert host.calls == ["search Junk", "search INBOX"]
    assert not (tmp_path / "state").exists()


def test_apply_backs_up_before_the_reset_then_learns_the_newest_and_records(
    trainer: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    host = Host({"Junk": 5, "INBOX": 3})
    redis = FakeRedis()
    result, learned, code = run_main(trainer, monkeypatch, capsys, payload(tmp_path), "apply", host, redis=redis)
    assert code == 0
    assert host.calls[:3] == ["search Junk", "search INBOX", "backup"]
    assert sorted(redis.deleted) == sorted(
        [b"RS_123", b"RS_456", b"learned_ids", b"learned_idsX", b"RS", b"BAYES_SPAM_keys", b"BAYES_HAM_keys"]
    )
    assert sorted(learned) == sorted(
        [("spam", "Subject: 4\n\nbody\n"), ("spam", "Subject: 5\n\nbody\n")]
        + [("ham", f"Subject: {uid}\n\nbody\n") for uid in (1, 2, 3)]
    )
    assert result is not None
    assert result["counts"] == [{"learned": 2, "skipped": 0, "failed": 0}, {"learned": 3, "skipped": 0, "failed": 0}]
    assert REDIS_PASSWORD not in json.dumps(result)
    record = tmp_path / "state" / "retrain-1.json"
    assert json.loads(record.read_text())["deleted_keys"] == 7
    assert record.stat().st_mode & 0o777 == 0o600
    assert Path(json.loads(record.read_text())["backup"]).read_bytes() == dump()
    again, learned, code = run_main(trainer, monkeypatch, capsys, payload(tmp_path), "apply", Host({}))
    assert (again, learned, code) == ({"state": "done"}, [], 0)


def test_apply_without_reset_touches_no_statistics(
    trainer: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    host = Host({"Junk": 1, "INBOX": 1})
    redis = FakeRedis()
    values = payload(tmp_path, reset=False)
    _, learned, code = run_main(trainer, monkeypatch, capsys, values, "apply", host, redis=redis)
    assert code == 0
    assert "backup" not in host.calls
    assert redis.deleted == []
    assert len(learned) == 2


@pytest.mark.parametrize(
    "case",
    [
        "empty source",
        "too few",
        "failed backup",
        "per-user statistics",
        "other database",
        "other redis",
        "classifier redis",
        "dump redis",
        "rspamd min_learns",
        "short backup",
        "repeated token",
        "two counters",
        "cache prefix",
    ],
)
def test_apply_refuses_before_deleting(
    case: str, trainer: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    host = Host(
        {"Junk": 0 if case == "empty source" else 2, "INBOX": 2},
        dump={
            "failed backup": b"",
            "short backup": dump().replace(b'"RS_456": {"H":"2"}\n', b""),
            "repeated token": dump().replace(b'"RS_456": {"H":"2"}\n', b'"RS_123": {"S":"1"}\n'),
            "two counters": b'"RS": {"learns_spam":"1","learns_ham":"1"}\n' + dump(),
        }.get(case),
        redis={"servers": "localhost:6379", "db": "1"} if case == "other redis" else None,
        bayes=cast(
            dict[str, dict[str, Any]],
            {
                "classifier redis": {"redis": {"servers": "localhost:6379", "db": "1"}},
                "rspamd min_learns": {"min_learns": 200},
                "cache prefix": {"cache": {"cache_prefix": "other_ids"}},
            },
        ).get(case),
        statistics_dump={"redis": {"servers": "10.0.0.1:6379"}} if case == "dump redis" else None,
    )
    redis = FakeRedis(
        {b"RS", b"RSuser1"} if case == "per-user statistics" else None,
        learns=(0, 0) if case == "other database" else (206, 565),
    )
    values = payload(tmp_path, min_learns=3 if case == "too few" else 1)
    _, learned, code = run_main(trainer, monkeypatch, capsys, values, "apply", host, redis=redis)
    assert code == 1
    assert redis.deleted == []
    if case == "too few":
        assert "backup" not in host.calls
    assert learned == []
    assert not (tmp_path / "state" / "retrain-1.json").exists()


def test_a_reset_is_done_only_when_rspamd_counts_min_learns_per_class(
    trainer: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    # Duplicates: two spam messages selected, the counter says one.
    redis = FakeRedis(after=(1, 30))
    host = Host({"Junk": 3, "INBOX": 30})
    _, learned, code = run_main(
        trainer, monkeypatch, capsys, payload(tmp_path, min_learns=2), "apply", host, redis=redis
    )
    assert code == 1
    assert len(learned) == 12
    assert not (tmp_path / "state" / "retrain-1.json").exists()


def test_state_directory_must_belong_to_root(trainer: ModuleType, tmp_path: Path) -> None:
    with pytest.raises(trainer.Refused):
        trainer.state_directory(tmp_path / "state")  # below directories of the test user
    assert not (tmp_path / "state").exists()  # refused before creating anything
    with pytest.raises(trainer.Refused):
        trainer.state_directory(tmp_path / "state", create=False)


def test_too_many_failures_leave_the_training_pending(
    trainer: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    host = Host({"Junk": 2, "INBOX": 2})
    _, _, code = run_main(trainer, monkeypatch, capsys, payload(tmp_path), "apply", host, outcome="failed")
    assert code == 1
    assert not (tmp_path / "state" / "retrain-1.json").exists()


def test_search_output_must_be_guid_and_uid_lines(trainer: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    def run(command: list[str], **kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(returncode=0, stdout=b"unexpected\n")

    monkeypatch.setattr(trainer.subprocess, "run", run)
    with pytest.raises(trainer.Refused):
        trainer.select({"user": "u@example.test", "query": ["ALL"], "limit": 1})


class Response:
    def __init__(self, status: int, body: bytes) -> None:
        self.status, self.body = status, body

    def __enter__(self) -> Response:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def read(self, size: int = -1) -> bytes:
        return self.body


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (200, b'{"success": true}', "learned"),
        (200, b'{"success": false}', "failed"),
        (208, b'{"error": "<id> has been already learned as spam, ignore it"}', "skipped"),
        (404, b'{"error": "too few tokens"}', "failed"),
        (500, b"not json", "failed"),
    ],
)
def test_controller_answers_are_classified(
    trainer: ModuleType, monkeypatch: pytest.MonkeyPatch, status: int, body: bytes, expected: str
) -> None:
    seen: list[str] = []

    def urlopen(request: Any, timeout: float) -> Response:
        seen.append(request.full_url)
        assert request.get_header("Learn-type") == "bulk"
        if status != 200:
            raise urllib.error.HTTPError(request.full_url, status, "x", None, io.BytesIO(body))  # type: ignore[arg-type]
        return Response(status, body)

    monkeypatch.setattr(trainer.OPENER, "open", urlopen)
    assert trainer.learn("127.0.0.1:11334", "spam", b"message") == expected
    assert seen == ["http://127.0.0.1:11334/learnspam"]


def test_unreachable_controller_counts_as_failed(trainer: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    def urlopen(request: Any, timeout: float) -> Response:
        raise ConnectionRefusedError

    monkeypatch.setattr(trainer.OPENER, "open", urlopen)
    assert trainer.learn("127.0.0.1:11334", "ham", b"message") == "failed"


def test_the_controller_is_never_reached_through_a_proxy(trainer: ModuleType) -> None:
    # build_opener drops its default (environment) ProxyHandler when given an empty one.
    assert not [handler for handler in trainer.OPENER.handlers if getattr(handler, "proxies", None)]
    assert not [handler for handler in trainer.OPENER.handlers if type(handler).__name__ == "ProxyHandler"]


def test_script_runs_as_a_standalone_program_with_fixed_errors(tmp_path: Path) -> None:
    proc = subprocess.run(["python3", "-I", str(SCRIPT), "bogus"], capture_output=True, check=False)
    assert proc.returncode == 64
    proc = subprocess.run(["python3", "-I", str(SCRIPT), "check"], input=b"{not json", capture_output=True, check=False)
    assert proc.returncode == 1
    assert proc.stderr == b"Bayes training failed: JSONDecodeError\n"


def test_every_attempt_keeps_its_own_backup(
    trainer: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    first = Host({"Junk": 2, "INBOX": 2}, dump=dump("first"))
    _, _, code = run_main(trainer, monkeypatch, capsys, payload(tmp_path), "apply", first, outcome="failed")
    assert code == 1
    # The first attempt deleted the statistics and learned a little before it failed.
    retry = Host({"Junk": 2, "INBOX": 2}, dump=dump("second"))
    _, _, code = run_main(trainer, monkeypatch, capsys, payload(tmp_path), "apply", retry, redis=FakeRedis())
    assert code == 0
    dumps = sorted(path for path in (tmp_path / "state").iterdir() if path.name.endswith(".dump"))
    assert [path.name for path in dumps] == ["retrain-1.001.dump", "retrain-1.002.dump"]
    assert [path.read_bytes() for path in dumps] == [dump("first"), dump("second")]
    assert all(path.stat().st_mode & 0o777 == 0o600 for path in dumps)
    assert not [path for path in (tmp_path / "state").iterdir() if path.name.endswith(".partial")]


def test_a_stale_partial_dump_is_replaced_by_a_fresh_file(
    trainer: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    # An interrupted attempt left its partial dump; a writer it orphaned may still hold that file.
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    stale = state / "retrain-1.001.dump.partial"
    stale.write_bytes(b"orphaned writer")
    with stale.open("ab") as orphan:
        host = Host({"Junk": 2, "INBOX": 2}, dump=dump("fresh"))
        _, _, code = run_main(trainer, monkeypatch, capsys, payload(tmp_path), "apply", host)
        orphan.write(b" keeps writing")
    assert code == 0
    assert sorted(path.name for path in state.iterdir() if ".dump" in path.name) == ["retrain-1.001.dump"]
    assert (state / "retrain-1.001.dump").read_bytes() == dump("fresh")


def test_empty_statistics_need_no_backup(
    trainer: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    # An earlier attempt deleted everything and stopped before it learned anything.
    redis = FakeRedis(learns=(0, 0), after=(9, 9))
    redis.keys = [b"learned_ids"]
    host = Host({"Junk": 2, "INBOX": 2})
    result, _, code = run_main(trainer, monkeypatch, capsys, payload(tmp_path), "apply", host, redis=redis)
    assert code == 0
    assert "backup" not in host.calls
    assert result is not None
    assert result["backup"] is None
