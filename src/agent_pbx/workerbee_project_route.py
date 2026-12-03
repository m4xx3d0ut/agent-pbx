"""The daemon-owned identity and revision of one explicitly routed project."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from typing import TYPE_CHECKING
from uuid import UUID

from .workerbee_runtime_identity import WorkerBeeRuntimeSelection

if TYPE_CHECKING:
    from .workerbee_edge_composition import ManagedEdgeConfig


@dataclass(frozen=True, slots=True)
class WorkerBeeProjectRoute:
    project_id: UUID
    revision: int
    runtime: WorkerBeeRuntimeSelection
    runtime_project: str
    transport_identity_sha256: str = ""

    def __post_init__(self) -> None:
        if (
            (
                self.transport_identity_sha256
                and not re.fullmatch(r"[0-9a-f]{64}", self.transport_identity_sha256)
            )
            or not isinstance(self.project_id, UUID)
            or type(self.revision) is not int
            or not 0 < self.revision < 2**63 - 1
            or not isinstance(self.runtime, WorkerBeeRuntimeSelection)
            or type(self.runtime_project) is not str
            or not re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", self.runtime_project
            )
        ):
            raise ValueError("Invalid WorkerBee project route")


def project_namespace(project_id: UUID) -> str:
    return f"pbx-{project_id.hex}"


@dataclass(frozen=True, slots=True)
class WorkerBeeProjectScope:
    """Owner-supplied scope declaration, separate from caller/display metadata."""

    project_id: UUID
    source_root: Path
    agent_ids: tuple[str, ...]
    initial_backend: str
    edge: ManagedEdgeConfig | None = None
