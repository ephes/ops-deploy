"""Publish a controller-side archive only after its connector transfer succeeds."""

from __future__ import annotations

import os
import stat
from collections.abc import Generator
from pathlib import Path
from tempfile import TemporaryDirectory

from pyinfra import logger
from pyinfra.api import operation
from pyinfra.api.arguments import ConnectorArguments
from pyinfra.api.command import FileDownloadCommand, PyinfraCommand
from pyinfra.api.host import Host
from pyinfra.api.state import State


class ArchiveDownload(PyinfraCommand):
    def __init__(self, src: str, dest: Path) -> None:
        super().__init__()
        self.src = src
        self.dest = dest

    def __repr__(self) -> str:
        return f"ArchiveDownload({self.src!r}, {self.dest!s})"

    def execute(self, state: State, host: Host, connector_arguments: ConnectorArguments) -> bool:
        try:
            existing = self.dest.lstat()
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISREG(existing.st_mode) or existing.st_nlink != 1:
                logger.error("Local archive destination must be a regular, singly-linked file")
                return False

        with TemporaryDirectory(dir=self.dest.parent, prefix=".fetch-") as directory:
            staged = Path(directory) / "payload"
            staged.touch(mode=0o600)
            remote_temp = host.get_temp_filename(temp_directory=connector_arguments.get("_temp_dir"))
            if not FileDownloadCommand(self.src, str(staged), remote_temp_filename=remote_temp).execute(
                state, host, connector_arguments
            ):
                return False
            if staged.stat().st_size == 0:
                logger.error("Downloaded backup archive is empty")
                return False
            staged.chmod(0o600)
            os.replace(staged, self.dest)
        return True


@operation()
def fetch_archive(src: str, dest: Path) -> Generator[ArchiveDownload, None, None]:
    yield ArchiveDownload(src, dest)
