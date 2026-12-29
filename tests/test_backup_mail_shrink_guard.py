"""The mail pull never replaces a good copy with an empty or much smaller source.

The rendered pull and the rendered forced command of the source run for real,
with rsync, on invented mail. Only ssh, zfs and the staging command are stand-ins.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from ops_deploy.infra.backup import MailReplicationConfig
from ops_deploy.infra.backup.render import render
from ops_deploy.infra.backup.source import BackupSourceConfig, source_render
from tests import stubs

BASH = shutil.which("bash") or "/bin/bash"
RSYNC = shutil.which("rsync") or "/usr/bin/rsync"


def _missing() -> str:
    if subprocess.run([BASH, "-c", "((BASH_VERSINFO[0] >= 5))"], check=False).returncode:
        return "the forced command needs bash 4.3 or newer"
    version = subprocess.run([RSYNC, "--version"], capture_output=True, text=True, check=False).stdout
    return "" if version.startswith("rsync  version 3") else "needs rsync 3, as on the hosts"


pytestmark = pytest.mark.skipif(bool(_missing()), reason=_missing() or "tools present")

# Runs the forced command as sshd would: only SSH_ORIGINAL_COMMAND reaches it.
SSH = """#!/bin/sh
while [ "${1#-}" != "$1" ]; do shift 2; done
shift
SSH_ORIGINAL_COMMAND="$*" exec "$(dirname "$0")/allow.sh"
"""


class Hosts:
    def __init__(self, tmp: Path) -> None:
        self.bin = tmp / "bin"
        self.vmail = tmp / "macmini/vmail"
        self.source_stage = tmp / "macmini/stage"
        self.copy = tmp / "fractal/mail"
        self.status = tmp / "status"
        self.zfs_log = tmp / "zfs.log"
        for path in (self.bin, self.vmail, self.source_stage, self.copy):
            path.mkdir(parents=True)
        key, known_hosts = tmp / "key", tmp / "known_hosts"
        key.touch()
        known_hosts.touch()
        stage_command = self.bin / "stage.sh"
        pull = render(
            MailReplicationConfig(
                source_host="mail.example",
                source_vmail_path=str(self.vmail),
                source_stage_path=str(self.source_stage),
                source_stage_command=str(stage_command),
                ssh_key_path=str(key),
                ssh_known_hosts_path=str(known_hosts),
                destination_path=str(self.copy),
                status_dir=str(self.status),
            ),
            "mail-offsite-replication.sh",
        )
        for host_path, stand_in in (
            ("/usr/bin/ssh", self.bin / "ssh"),
            ("/usr/bin/rsync", RSYNC),
            ("/usr/sbin/zfs", self.bin / "zfs"),
        ):
            assert host_path in pull
            pull = pull.replace(host_path, str(stand_in))
        self.pull = tmp / "pull.sh"
        self.pull.write_text(pull)
        allow = source_render(
            BackupSourceConfig(
                mail_restore_host="copy.example",
                mail_vmail_path=str(self.vmail),
                mail_stage_path=str(self.source_stage),
                mail_stage_command=str(stage_command),
            ),
            "mail-offsite-allow.sh",
        )
        stubs.install(self.bin / "allow.sh", allow.replace("/usr/bin/rsync", RSYNC))
        stubs.install(self.bin / "ssh", SSH)
        stubs.install(self.bin / "zfs", '#!/bin/sh\necho "$@" >> "$ZFS_LOG"\n')
        for name in ("stage.sh", "logger", "touch"):
            stubs.install(self.bin / name, "#!/bin/sh\nexit 0\n")

    def mail(self, count: int, dump_bytes: int = 1000) -> None:
        """What the mail host holds now."""
        shutil.rmtree(self.vmail)
        box = self.vmail / "example.org/someone/cur"
        box.mkdir(parents=True)
        for number in range(count):
            (box / f"{number}.eml").write_text(f"invented mail {number}\n")
        (self.source_stage / "database.dump").write_bytes(b"d" * dump_bytes)

    def run(self, **env: str) -> subprocess.CompletedProcess[str]:
        path = f"{self.bin}:{Path(BASH).parent}:{os.environ['PATH']}"
        return subprocess.run(
            [BASH, str(self.pull)],
            env={"PATH": path, "ZFS_LOG": str(self.zfs_log), **env},
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def state(self) -> tuple[int, int, int]:
        """Mail files and dump bytes in the copy, snapshots made so far."""
        dump = self.copy / "stage/database.dump"
        log = self.zfs_log.read_text().splitlines() if self.zfs_log.exists() else []
        return (
            len(list((self.copy / "vmail").rglob("*.eml"))),
            dump.stat().st_size,
            sum(line.startswith("snapshot ") for line in log),
        )


@pytest.fixture
def hosts(tmp_path: Path) -> Hosts:
    result = Hosts(tmp_path)
    result.mail(20)
    first = result.run()
    assert first.returncode == 0, first.stderr
    assert result.state() == (20, 1000, 1)
    return result


@pytest.mark.parametrize(
    ("files", "dump_bytes", "reason"),
    [
        (0, 1000, "the number of mail files on mail.example shrank from 20 to 0"),
        (1, 1000, "the number of mail files on mail.example shrank from 20 to 1"),
        (15, 1000, "the number of mail files on mail.example shrank from 20 to 15"),
        (20, 300, "the size of the database dump on mail.example shrank from 1000 to 300"),
    ],
)
def test_an_empty_or_much_smaller_source_leaves_the_copy_alone(
    hosts: Hosts, files: int, dump_bytes: int, reason: str
) -> None:
    hosts.mail(files, dump_bytes)
    status = (hosts.status / "status.json").read_text()
    result = hosts.run()
    # The failed unit is what sends the alert (OnFailure), stderr is what it quotes.
    assert result.returncode == 1
    assert f"REFUSED: {reason}." in result.stderr
    assert hosts.state() == (20, 1000, 1)
    assert (hosts.status / "status.json").read_text() == status


def test_ordinary_change_is_copied(hosts: Hosts) -> None:
    hosts.mail(16, 900)
    result = hosts.run()
    assert result.returncode == 0, result.stderr
    assert hosts.state() == (16, 900, 2)


def test_a_wanted_shrink_is_accepted_by_hand_and_is_the_new_measure(hosts: Hosts) -> None:
    hosts.mail(2, 100)
    result = hosts.run(MAIL_OFFSITE_ACCEPT_SHRINK="yes")
    assert result.returncode == 0, result.stderr
    assert "Accepted by hand: the number of mail files shrank from 20 to 2." in result.stderr
    assert hosts.state() == (2, 100, 2)
    assert hosts.run().returncode == 0


def test_a_missing_dump_is_refused_even_by_hand(hosts: Hosts) -> None:
    (hosts.source_stage / "database.dump").unlink()
    result = hosts.run(MAIL_OFFSITE_ACCEPT_SHRINK="yes")
    assert result.returncode == 1
    assert "cannot compare the size of the database dump (source '', copy '1000')" in result.stderr
    assert hosts.state() == (20, 1000, 1)


def test_failure_of_the_pull_sends_the_alert() -> None:
    cfg = MailReplicationConfig(source_host="mail.example")
    unit = render(cfg, "mail-offsite-replication.service")
    assert "OnFailure=mail-offsite-replication-failure@%n.service" in unit
