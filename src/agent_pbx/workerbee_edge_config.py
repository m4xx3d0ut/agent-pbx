"""Strict, local configuration for the daemon-managed edge opt-in."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
import ssl
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BeforeValidator, Field, StrictBool

from .workerbee_edge_composition import ManagedEdgeConfig, ManagedEdgePeer
from .workerbee_managed_edge import (
    OSS_SESSION_COMPLETION_BUDGET_MS,
    Digest,
    EdgeIdentity,
    EdgeRecord,
    validate_oss_session_start_completion_ms,
)
from .workerbee_project_route import WorkerBeeProjectScope


EDGE_CONFIG_ERROR = "invalid managed WorkerBee edge configuration"
PathString = Annotated[str, Field(min_length=1, max_length=4096)]
MAX_MANIFEST_BYTES = 32_768
MAX_CERTIFICATE_BYTES = 16_384


class _PeerFile(EdgeRecord):
    endpoint: Annotated[str, Field(min_length=1, max_length=128)]
    identity: EdgeIdentity
    server_sha256: Digest
    server_cert_file: PathString
    ca_file: PathString
    cert_file: PathString
    key_file: PathString
    scoped_oss_effects: bool = False
    native_project_tools: Literal["off", "profile", "full"] = "off"
    oss_admin_tools: list[str] = Field(default_factory=list, max_length=32)
    oss_session_start_completion_ms: Annotated[
        int, BeforeValidator(validate_oss_session_start_completion_ms),
    ] = OSS_SESSION_COMPLETION_BUDGET_MS

    def resolve(self) -> ManagedEdgePeer:
        ca, cert, key = (
            _operator_file(Path(name), private=private)
            for name, private in ((self.ca_file, False), (self.cert_file, False), (self.key_file, True))
        )
        server_cert = Path(self.server_cert_file)
        if len({ca, cert, key, server_cert}) != 4:
            raise ValueError
        raw_certificate = _read_operator_file(server_cert, private=False)
        certificate = ssl.PEM_cert_to_DER_cert(raw_certificate.decode("ascii"))
        if sha256(certificate).hexdigest() != self.server_sha256:
            raise ValueError
        return ManagedEdgePeer(
            self.endpoint, self.identity, self.server_sha256, ca, cert, key,
            scoped_oss_effects=self.scoped_oss_effects,
            oss_session_start_completion_ms=self.oss_session_start_completion_ms,
            native_project_tools=self.native_project_tools,
            oss_admin_tools=tuple(self.oss_admin_tools),
        )


class _ProjectPeers(EdgeRecord):
    oss: _PeerFile
    platform_debug: _PeerFile

    def resolve(self, initial_backend: str, *, manage_default: bool = False) -> ManagedEdgeConfig:
        oss, debug = self.oss.resolve(), self.platform_debug.resolve()
        if oss.key == debug.key or oss.cert == debug.cert:
            raise ValueError
        return ManagedEdgeConfig(
            oss, debug, initial_backend=initial_backend, manage_default=manage_default,
        ).validated()


class _ProjectFile(EdgeRecord):
    project_id: Annotated[str, Field(min_length=36, max_length=36)]
    source_root: PathString
    agent_ids: Annotated[list[Annotated[str, Field(min_length=1, max_length=120)]], Field(min_length=1)]
    initial_backend: Literal["oss", "platform_debug"]
    edge: _ProjectPeers | None = None

    def resolve(self) -> WorkerBeeProjectScope:
        project_id = UUID(self.project_id)
        root = Path(self.source_root)
        if str(project_id) != self.project_id or str(root) != self.source_root:
            raise ValueError
        edge = self.edge.resolve(self.initial_backend) if self.edge else None
        return WorkerBeeProjectScope(project_id, root, tuple(self.agent_ids), self.initial_backend, edge=edge)


class _Manifest(_ProjectPeers):
    schema_version: Literal["agent-pbx.workerbee-managed-edge-config/v1"]
    initial_backend: Literal["oss", "platform_debug"] = "oss"
    manage_default: StrictBool = True
    projects: list[_ProjectFile] = Field(default_factory=list)


@dataclass(frozen=True, slots=True)
class ManagedEdgeManifest:
    edge: ManagedEdgeConfig | None = None
    project_scopes: tuple[WorkerBeeProjectScope, ...] = ()


def _operator_file(path: Path, *, private: bool) -> Path:
    if (
        not path.is_absolute() or ".." in path.parts
        or any(part == ".env" or part == ".envrc" or part.startswith(".env.") for part in path.parts)
        or path.resolve(strict=True) != path
    ):
        raise ValueError
    info = path.lstat()
    mode = stat.S_IMODE(info.st_mode)
    if (
        not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
        or info.st_nlink != 1 or mode & (0o077 if private else 0o022)
    ):
        raise ValueError
    return path


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _read_operator_file(
    path: Path, *, private: bool, max_bytes: int = MAX_CERTIFICATE_BYTES
) -> bytes:
    path = _operator_file(path, private=private)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(source.fileno())
        if (
            not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) & (0o077 if private else 0o022)
            or info.st_size > max_bytes
        ):
            raise ValueError
        raw = source.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ValueError
    return raw


def load_managed_edge_manifest(path: Path | None) -> ManagedEdgeManifest:
    if path is None:
        return ManagedEdgeManifest()
    try:
        raw = _read_operator_file(path, private=True, max_bytes=MAX_MANIFEST_BYTES)
        data = _Manifest.model_validate(json.loads(raw, object_pairs_hook=_unique_object))
        edge = data.resolve(data.initial_backend, manage_default=data.manage_default)
        return ManagedEdgeManifest(edge, tuple(project.resolve() for project in data.projects))
    except (OSError, RuntimeError, TypeError, ValueError):
        raise ValueError(EDGE_CONFIG_ERROR) from None
