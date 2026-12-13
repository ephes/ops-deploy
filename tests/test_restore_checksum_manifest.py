"""Both restore entry points validate the same on-disk GNU manifest format."""

import hashlib
from pathlib import Path

import pytest

from ops_deploy.services.nyxmon import NyxmonRestoreConfig
from ops_deploy.services.nyxmon.lifecycle import FILES as NYXMON_FILES
from tests import test_homelab_backup_restore as homelab
from tests import test_nyxmon_lifecycle as nyxmon
from tests.lifecycle_scripts import calls, repack, run_script
from tests.sqlite_restore_archive import make_archive


@pytest.mark.parametrize("service", ["homelab", "nyxmon"])
@pytest.mark.parametrize("case", ["valid", "missing", "malformed", "truncated", "tampered", "unchecked", "duplicate"])
def test_checksum_manifest(tmp_path: Path, service: str, case: str) -> None:
    paths = homelab.tree(tmp_path)
    archive = make_archive(paths["backups"], "valid")
    payload = archive.parent / "snapshot"
    nested = payload / "name with spaces\\and\na newline"
    nested.mkdir()
    content = nested / "manifest.sha256"
    content.write_bytes(b"nested payload")
    digest = hashlib.sha256(content.read_bytes()).hexdigest()
    manifest = payload / "manifest.sha256"
    original = manifest.read_bytes()
    # GNU sha256sum marks escaped names with a backslash before the digest.
    entry = f"\\{digest}  ./name with spaces\\\\and\\na newline/manifest.sha256\n".encode()
    manifest.write_bytes(original + entry)
    if case in ("missing", "unchecked"):
        manifest.unlink()
    elif case == "malformed":
        with manifest.open("ab") as lines:
            lines.write(b"broken checksum record\n")
    elif case == "truncated":
        manifest.write_bytes(original)
    elif case == "tampered":
        content.write_bytes(b"changed")
    elif case == "duplicate":
        with manifest.open("ab") as lines:
            lines.write(entry)
    repack(payload)

    if service == "homelab":
        command = homelab.restore_command(
            paths, archive=archive.name, dry_run=True, validate_checksums=case != "unchecked"
        )
        result = homelab.run_restore(command, tmp_path)
    else:
        cfg = NyxmonRestoreConfig(
            host_name="m",
            site_path=str(paths["site"]),
            archive=archive.name,
            search_root=str(archive.parent),
            staging_dir=str(paths["staging"]),
            validate_checksums=case != "unchecked",
            check_disk_space=False,
            dry_run=True,
        )
        result = run_script(
            nyxmon.restore(cfg).executed_commands[0],
            NYXMON_FILES / "restore.sh",
            tmp_path,
            stubs="du() { echo 4096; }\n",
        )
    assert (result.returncode == 0) == (case in ("valid", "unchecked")), result.stderr
    assert calls(tmp_path) == []
