"""Read-only source snapshots for separately qualified build supervisors."""
from __future__ import annotations

import hashlib
import io
import os
import re
import selectors
import stat
import subprocess
import tarfile
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Protocol
from urllib.parse import unquote, urlsplit

from .contracts import ContractError
from .packages import inspect_wheel
from .runner import RunnerQualification

MAX_SOURCE = 8 * 1024 * 1024
NAME = re.compile(r"[A-Za-z0-9_.-]{1,120}")
PIN = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
DENIED = {".git", ".venv", ".ssh", ".aws", "state", "__pycache__", "node_modules"}


@dataclass(frozen=True)
class SourceSnapshot:
    kind: str
    origin: str
    contents: bytes
    sha256: str
    commit: str | None = None


class QualifiedSourceSupervisor(Protocol):
    """Builds and fetches only inside the separately reviewed host boundaries."""

    def qualification(self) -> RunnerQualification | None: ...

    def fetch_https_git(self, repository: str, ref: str) -> tuple[bytes, str]: ...

    def build(self, source: SourceSnapshot, dependency_sha256: str) -> tuple[str, bytes]: ...


def _safe_name(name: str) -> bool:
    parts = PurePosixPath(name).parts
    return bool(parts) and "/".join(parts) == name and all(
        NAME.fullmatch(part) and part not in DENIED | {".", ".."}
        and not part.startswith(".env") and part.casefold() not in {"credentials", "secrets"}
        for part in parts
    )


def _safe_root(path: Path, allowed_root: Path) -> Path:
    resolved = path.absolute()
    boundary = allowed_root.resolve(strict=True)
    if resolved.resolve(strict=True) != resolved or not resolved.is_relative_to(boundary) or not resolved.is_dir():
        raise ContractError("source not within the exact canonical allowed root")
    return resolved


def _archive(entries: dict[str, tuple[bytes, int]]) -> bytes:
    if not 0 < len(entries) <= 256 or sum(len(raw) for raw, _ in entries.values()) > MAX_SOURCE:
        raise ContractError("source exceeds staging bounds")
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w") as output:
        for path, (raw, mode) in sorted(entries.items()):
            member = tarfile.TarInfo(path)
            member.size = len(raw)
            member.mode = 0o755 if mode & 0o111 else 0o644
            output.addfile(member, io.BytesIO(raw))
    data = archive.getvalue()
    if len(data) > MAX_SOURCE:
        raise ContractError("source archive exceeds staging bounds")
    return data


def local_snapshot(path: Path, allowed_root: Path, origin: str) -> SourceSnapshot:
    root = _safe_root(path, allowed_root)
    files: dict[str, tuple[bytes, int]] = {}
    remaining = MAX_SOURCE
    for directory, names, filenames in os.walk(root, followlinks=False):
        names[:] = [name for name in names if name != ".git"]
        for name in names:
            full = Path(directory, name)
            if full.is_symlink() or not _safe_name(full.relative_to(root).as_posix()):
                raise ContractError("unsafe source member")
        for name in filenames:
            if name == ".git" and Path(directory) == root:
                continue
            full = Path(directory, name)
            leaf = full.relative_to(root).as_posix()
            if not _safe_name(leaf):
                raise ContractError("unsafe source member")
            with os.fdopen(os.open(full, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as handle:
                info = os.fstat(handle.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size > remaining or len(files) >= 256:
                    raise ContractError("source exceeds staging bounds")
                raw = handle.read(remaining + 1)
            remaining -= len(raw)
            if remaining < 0:
                raise ContractError("source exceeds staging bounds")
            files[leaf] = (raw, info.st_mode)
    data = _archive(files)
    return SourceSnapshot("local", origin, data, hashlib.sha256(data).hexdigest())


def _normalize_git_tar(raw: bytes) -> bytes:
    if len(raw) > MAX_SOURCE:
        raise ContractError("Git archive exceeds staging bounds")
    entries: dict[str, tuple[bytes, int]] = {}
    remaining = MAX_SOURCE
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as source:
        for member in source:
            path = member.name
            if not _safe_name(path):
                raise ContractError("unsafe Git source member")
            if member.isdir():
                continue
            if not member.isreg() or path in entries or member.size > remaining or len(entries) >= 256:
                raise ContractError("unsafe or oversized Git source member")
            stream = source.extractfile(member)
            if stream is None:
                raise ContractError("Git source member unavailable")
            with stream:
                data = stream.read()
            remaining -= len(data)
            entries[path] = (data, member.mode)
    return _archive(entries)


def _git(root: Path, *arguments: str) -> bytes:
    argv = [
        "/usr/bin/git", "--no-pager", "-C", str(root), "-c", "core.hooksPath=/dev/null",
        "-c", "protocol.allow=never", "-c", "core.fsmonitor=false", *arguments,
    ]
    env = {
        "PATH": "/usr/bin:/bin", "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_NO_REPLACE_OBJECTS": "1", "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1",
    }
    with subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env) as process:
        deadline = time.monotonic() + 5
        data = bytearray()
        try:
            with selectors.DefaultSelector() as ready:
                if process.stdout is None:
                    raise ContractError("Git stdout unavailable")
                ready.register(process.stdout, selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not ready.select(remaining):
                        raise ContractError("Git source read timed out")
                    piece = os.read(process.stdout.fileno(), min(65536, MAX_SOURCE + 1 - len(data)))
                    if not piece:
                        break
                    data.extend(piece)
                    if len(data) > MAX_SOURCE:
                        raise ContractError("Git source exceeds staging bounds")
            if process.wait(timeout=max(0.1, deadline - time.monotonic())):
                raise ContractError("Git source read failed")
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
    return bytes(data)


def _git_tree(root: Path, commit: str) -> bytes:
    entries = {}
    listing = _git(root, "ls-tree", "-rz", commit).split(b"\0")
    if len(listing) > 257:
        raise ContractError("Git source exceeds staging bounds")
    remaining = MAX_SOURCE
    for item in filter(None, listing):
        header, name = item.split(b"\t", 1)
        mode, kind, object_id = header.decode("ascii").split()
        name = name.decode("utf-8")
        if kind != "blob" or mode not in ("100644", "100755") or not _safe_name(name) or name in entries:
            raise ContractError("unsafe Git source member")
        if not PIN.fullmatch(object_id):
            raise ContractError("Git member object identity unavailable")
        blob = _git(root, "cat-file", "blob", object_id)
        remaining -= len(blob)
        if remaining < 0:
            raise ContractError("Git source exceeds staging bounds")
        entries[name] = (blob, int(mode, 8))
    return _archive(entries)


def git_snapshot(source: str, allowed_root: Path, origin: str,
                 qualified_supervisor: QualifiedSourceSupervisor | None = None, *,
                 executor_sha256: str = "", now: int = 0) -> SourceSnapshot:
    uri, separator, ref = source.rpartition("@")
    parsed = urlsplit(uri)
    if (
        not separator or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._/-]{0,119}", ref)
        or ".." in ref or parsed.username is not None or parsed.password is not None
        or parsed.query or parsed.fragment
    ):
        raise ContractError("Git source requires a named exact revision and a credential-free URL")
    if parsed.scheme == "git+file" and not parsed.netloc:
        root = _safe_root(Path(unquote(parsed.path)), allowed_root)
        commit = _git(root, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode().strip()
        if not PIN.fullmatch(commit):
            raise ContractError("Git object identity is unavailable")
        data = _git_tree(root, commit)
    elif parsed.scheme == "git+https" and parsed.hostname:
        qualification = qualified_supervisor.qualification() if qualified_supervisor else None
        if (
            qualified_supervisor is None or qualification is None
            or not qualification.admits(executor_sha256, now)
        ):
            raise ContractError("qualified HTTPS fetch supervisor unavailable")
        raw, commit = qualified_supervisor.fetch_https_git(uri.removeprefix("git+"), ref)
        if not PIN.fullmatch(commit):
            raise ContractError("HTTPS fetch did not pin a full commit")
        if PIN.fullmatch(ref) and commit != ref:
            raise ContractError("HTTPS fetch returned a different commit")
        data = _normalize_git_tar(raw)
    else:
        raise ContractError("unsupported Git source")
    return SourceSnapshot(parsed.scheme, origin, data, hashlib.sha256(data).hexdigest(), commit)


def build_reviewed_source(source: SourceSnapshot, *, supervisor: QualifiedSourceSupervisor | None,
                          executor_sha256: str, dependency_sha256: str, now: int) -> tuple[str, bytes, dict]:
    qualification = supervisor.qualification() if supervisor is not None else None
    if supervisor is None or qualification is None or not qualification.admits(executor_sha256, now):
        raise ContractError("qualified isolated source builder unavailable")
    if (
        not re.fullmatch("[0-9a-f]{64}", dependency_sha256)
        or hashlib.sha256(source.contents).hexdigest() != source.sha256
    ):
        raise ContractError("source or dependency identity failed verification")
    filename, wheel = supervisor.build(source, dependency_sha256)
    inspect_wheel(wheel, filename)
    provenance = {
        "kind": source.kind, "origin": source.origin, "source_sha256": source.sha256,
        "executor_sha256": executor_sha256, "dependency_sha256": dependency_sha256,
    }
    if source.commit:
        provenance["commit"] = source.commit
    return filename, wheel, provenance
