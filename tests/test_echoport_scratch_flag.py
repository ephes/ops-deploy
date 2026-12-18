"""``_echoport/files/echoport_scratch_flag.py`` against a stand-in for Echoport's ``BackupTarget``."""

from __future__ import annotations

import contextlib
import io
import sys
import types
from typing import Any, ClassVar, Literal

import pytest

from ops_deploy.services._echoport import SCRATCH_FLAG_SCRIPT, target_code, target_shell


class Target:
    rows: ClassVar[dict[str, Target]] = {}
    fields = ("name", "fastdeploy_service", "db_path", "scratch_restore_enabled")

    def __init__(self, name: str, service: str = "echoport-backup", db_path: str = "/home/app/site/db.sqlite3") -> None:
        self.name, self.fastdeploy_service, self.db_path = name, service, db_path
        self.scratch_restore_enabled = False
        self.backup_files: list[str] = []
        self.saved: list[list[str]] = []

    def save(self, update_fields: list[str]) -> None:
        self.saved.append(update_fields)


class Manager:
    def filter(self, name: str) -> Any:
        row = Target.rows.get(name)
        return types.SimpleNamespace(first=lambda: row)


def run(params: dict[str, Any], mode: Literal["check", "apply"], *, fields: tuple[str, ...] = Target.fields) -> str:
    models = types.ModuleType("backups.models")
    target_cls: Any = types.SimpleNamespace(
        objects=Manager(),
        _meta=types.SimpleNamespace(get_fields=lambda: [types.SimpleNamespace(name=f) for f in fields]),
    )
    models.BackupTarget = target_cls  # type: ignore[attr-defined]
    sys.modules["backups"] = types.ModuleType("backups")
    sys.modules["backups.models"] = models
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.suppress(SystemExit):
            exec(target_code(params, mode, script=SCRATCH_FLAG_SCRIPT), {})
    finally:
        sys.modules.pop("backups.models")
        sys.modules.pop("backups")
    return out.getvalue().strip()


@pytest.fixture(autouse=True)
def rows() -> Any:
    Target.rows = {
        "work_app": Target("work_app"),
        "other": Target("other", service="marina-staging"),
        "files": Target("files", db_path=""),
        "mixed": Target("mixed"),
    }
    return Target.rows


PARAMS = {"name": "work_app", "fastdeploy_service": "echoport-backup"}


def test_check_then_apply_sets_only_the_flag(rows: Any) -> None:
    assert run(PARAMS, "check") == "pending"
    assert rows["work_app"].scratch_restore_enabled is False
    assert run(PARAMS, "apply") == "updated"
    assert rows["work_app"].scratch_restore_enabled is True
    assert rows["work_app"].saved == [["scratch_restore_enabled"]]
    assert run(PARAMS, "check") == "unchanged"
    assert run(PARAMS, "apply") == "unchanged"


@pytest.mark.parametrize(
    ("params", "fields", "message"),
    [
        ({**PARAMS, "name": "missing"}, Target.fields, "no Echoport target"),
        ({**PARAMS, "name": "other"}, Target.fields, "is not served by"),
        ({**PARAMS, "name": "files"}, Target.fields, "has no db_path"),
        ({**PARAMS, "name": "mixed"}, Target.fields, "has backup_files"),
        (PARAMS, Target.fields[:-1], "migration 0013"),
    ],
)
def test_refusals_write_nothing(rows: Any, params: dict[str, Any], fields: tuple[str, ...], message: str) -> None:
    rows["mixed"].backup_files = ["/home/app/site/media"]
    with pytest.raises(RuntimeError, match=message):
        run(params, "apply", fields=fields)
    assert all(not row.saved for row in rows.values())


def test_the_shell_runs_as_echoport_in_its_site() -> None:
    shell = target_shell(PARAMS, "check", script=SCRATCH_FLAG_SCRIPT)
    assert shell.startswith("(cd /home/echoport/site && ")
    assert "scratch_restore_enabled" in shell
