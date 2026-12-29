"""Who may enter the Paperless storage."""

import pytest
from pydantic import SecretStr

from ops_deploy.services.paperless import operations, scanner
from ops_deploy.services.paperless.config import PaperlessConfig, PaperlessCredentials
from ops_deploy.services.paperless.layout import directories
from ops_deploy.testing import run_deploy_fake
from tests import fakehost

ROOT = "/mnt/cryptdata/paperless"
CHILDREN = ("media", "media/documents", "media/documents/originals", "media/documents/thumbnails")


@pytest.mark.parametrize("with_scanner", [False, True])
def test_the_storage_root_closes_the_documents(with_scanner: bool) -> None:
    cfg = PaperlessConfig(
        traefik_domain="home.example.test",
        external_storage_root=ROOT,
        scanner_enabled=with_scanner,
        manage_symlinks=False,
        manage_tmpdir=False,
    )
    responses = dict(fakehost.LINUX)
    site = ("", "/bin", "/staticfiles", "/logs")
    for path in (*(cfg.site_root + part for part in site), f"{cfg.home_path}/.config", ROOT):
        responses.update(fakehost.directory(path, user=cfg.username))
    for child in (*CHILDREN, "data", "consume", "export", "backup", "tmp"):
        responses.update(fakehost.directory(f"{ROOT}/{child}", user=cfg.username))
    run = run_deploy_fake(lambda: directories(cfg), responses=responses)

    assert run.succeeded, run.error
    # Paperless reads the scanner account's files as "other": 770 would lock it out.
    inbox = [f"chmod 775 {ROOT}/consume"] if with_scanner else []
    assert [c for c in run.executed_commands if c.startswith("chmod")] == [f"chmod 750 {ROOT}", *inbox]


def test_only_the_scanner_enters_its_sftp_root(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = PaperlessConfig(traefik_domain="home.example.test", external_storage_root=ROOT, scanner_enabled=True)
    credentials = PaperlessCredentials(
        **{name: SecretStr(f"synthetic-{name}-" + "x" * 50) for name in PaperlessCredentials.model_fields}
    )
    # Only the directories matter here; the helpers behind these have their own tests.
    for helper in ("scanner_password", "scanner_mount", "scanner_ssh", "scanner_acl"):
        monkeypatch.setattr(operations, helper, lambda **_: None)
    monkeypatch.setattr(scanner, "restart_changed_ssh", lambda **_: None)
    monkeypatch.setattr(scanner, "scanner_password_payload", lambda *_, **__: "{}")
    monkeypatch.setattr(scanner, "render", lambda *_: "")
    monkeypatch.setattr(scanner, "probe", lambda *_, **__: "mounted")
    responses = dict(fakehost.LINUX)
    for path in (cfg.sftp_chroot_dir, f"{cfg.sftp_chroot_dir}/inbox", "/etc/ssh/sshd_config.d"):
        responses.update(fakehost.directory(path))
    run = run_deploy_fake(lambda: scanner.configure_scanner(cfg, credentials), responses=responses)

    assert run.succeeded, run.error
    commands = [c for c in run.executed_commands if c.startswith(("chmod", "chown", "chgrp"))]
    assert commands == [f"chmod 750 {cfg.sftp_chroot_dir}", f"chown root:{cfg.scanner_group} {cfg.sftp_chroot_dir}"]


@pytest.mark.parametrize(("bind", "owner"), [(True, "root:root"), (False, "scanner:scanner")])
def test_directory_under_the_inbox_mount_is_not_the_scanners(
    bind: bool, owner: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the storage the inbox is not mounted: an upload must fail, not land on the system disk."""

    cfg = PaperlessConfig(
        traefik_domain="home.example.test",
        external_storage_root=ROOT,
        scanner_enabled=True,
        scanner_bind_mount_enabled=bind,
    )
    credentials = PaperlessCredentials(
        **{name: SecretStr(f"synthetic-{name}-" + "x" * 50) for name in PaperlessCredentials.model_fields}
    )
    for helper in ("scanner_password", "scanner_mount", "scanner_ssh", "scanner_acl"):
        monkeypatch.setattr(operations, helper, lambda **_: None)
    monkeypatch.setattr(scanner, "restart_changed_ssh", lambda **_: None)
    monkeypatch.setattr(scanner, "scanner_password_payload", lambda *_, **__: "{}")
    monkeypatch.setattr(scanner, "render", lambda *_: "")
    monkeypatch.setattr(scanner, "probe", lambda *_, **__: "absent")
    run = run_deploy_fake(lambda: scanner.configure_scanner(cfg, credentials), responses=dict(fakehost.LINUX))

    assert run.succeeded, run.error
    assert f"chown {owner} {cfg.sftp_chroot_dir}/inbox" in run.executed_commands
