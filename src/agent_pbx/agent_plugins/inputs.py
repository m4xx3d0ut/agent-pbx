"""Owner-authored metadata and synthetic inputs beneath the private daemon root."""
from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path

from .contracts import MAX_DOCUMENT, ContractError, decode


class LocalInputs:
    def __init__(self, root: Path) -> None:
        self.root = root

    def catalog(self, project: str) -> dict:
        return self._read(project, "catalog-summary.json")

    def opportunity(self, project: str) -> dict:
        return self._read(project, "opportunity-inbox.json")

    @staticmethod
    def _private(descriptor: int, kind: int) -> None:
        info = os.fstat(descriptor)
        if stat.S_IFMT(info.st_mode) != kind or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ContractError("plugin input must belong to the private daemon owner")

    def _read(self, project: str, file: str) -> dict:
        project_digest = hashlib.sha256(project.encode("utf-8")).hexdigest()
        root = os.open(self.root, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
        try:
            self._private(root, stat.S_IFDIR)
            directory = os.open(project_digest, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=root)
            try:
                self._private(directory, stat.S_IFDIR)
                fd = os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                with os.fdopen(fd, "rb") as handle:
                    self._private(handle.fileno(), stat.S_IFREG)
                    data = decode(handle.read(MAX_DOCUMENT + 1))
            finally:
                os.close(directory)
        finally:
            os.close(root)
        if not isinstance(data, dict) or data.get("project_id") != project:
            raise ContractError("plugin input project does not match")
        return data
