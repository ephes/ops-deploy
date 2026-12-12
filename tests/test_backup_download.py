"""Both lifecycle entry points publish only completed controller downloads."""

from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from pyinfra.connectors.fake import FakeConnector

from ops_deploy.backups.restore_upload import upload_restore_archives
from ops_deploy.infra import CertbotDnsBackupConfig, TraefikBackupConfig
from ops_deploy.testing import FakeRun
from tests.test_certbot_lifecycle import backup_response, fake_plan
from tests.test_infra_traefik_lifecycle import backup
from tests.test_restore_upload import TARGET, Calls


def run_backup(service: str, cache: Path, download: Any) -> FakeRun:
    if service == "traefik":
        return backup(TraefikBackupConfig(local_dir=cache), downloader=download)
    cfg = CertbotDnsBackupConfig(local_dir=cache)
    with patch.object(FakeConnector, "get_file", download):
        return fake_plan(cfg, backup_response(cfg))


@pytest.mark.parametrize("service", ["certbot", "traefik"])
def test_plan_leaves_no_download_files(tmp_path: Path, service: str) -> None:
    with patch("ops_deploy.testing.harness.run_ops"):
        plan = run_backup(service, tmp_path, None)
    assert plan.error is None
    assert any("Fetch the " in op.name for op in plan.ops)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("service", ["certbot", "traefik"])
@pytest.mark.parametrize("collision", [False, True])
def test_restore_sees_only_complete_downloads(tmp_path: Path, service: str, collision: bool) -> None:
    previous = tmp_path / "previous.tar.gz"
    previous.write_bytes(b"previous")
    stamp = "20261014T120000" if service == "traefik" else "20261030T010203"
    final = tmp_path / f"manual-{stamp}.tar.gz"
    if collision:
        final.write_bytes(b"old complete copy")
    expected = sorted(tmp_path.iterdir())

    def check_inventory() -> None:
        calls = Calls()
        upload_restore_archives(TARGET, tmp_path, "/backup", remote=calls, transfer=calls)
        argv = calls.calls[2][1]
        assert list(argv[argv.index("--") + 1 : -1]) == [str(path) for path in expected]
        if collision:
            assert final.read_bytes() == b"old complete copy"
        else:
            assert not final.exists()

    success = False

    def download(_connector: FakeConnector, src: str, dest: str, **_kwargs: Any) -> bool:
        assert Path(src).name == final.name
        staged = Path(dest)
        assert staged.stat().st_mode & 0o777 == 0o600
        staged.write_bytes(b"partial")
        check_inventory()
        if success:
            staged.write_bytes(b"complete download")
            staged.chmod(0o644)
        return success

    assert not run_backup(service, tmp_path, download).succeeded
    check_inventory()
    assert sorted(tmp_path.iterdir()) == expected

    success = True
    result = run_backup(service, tmp_path, download)
    assert result.succeeded, result.error
    assert final.read_bytes() == b"complete download"
    assert final.stat().st_mode & 0o777 == 0o600
    assert previous.read_bytes() == b"previous"
    assert set(tmp_path.iterdir()) == {previous, final}


def test_connector_success_without_payload_fails(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    run = run_backup("traefik", tmp_path, lambda *_args, **_kwargs: True)
    assert str(run.error) == "No hosts remaining!"
    assert "Downloaded backup archive is empty" in caplog.text
    assert list(tmp_path.iterdir()) == []
