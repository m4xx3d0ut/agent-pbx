"""The daemon-owned identity and revision of one explicitly routed project."""

from dataclasses import dataclass
import re
from uuid import UUID

from .workerbee_runtime_identity import WorkerBeeRuntimeSelection


@dataclass(frozen=True, slots=True)
class WorkerBeeProjectRoute:
    project_id: UUID
    revision: int
    runtime: WorkerBeeRuntimeSelection
    runtime_project: str

    def __post_init__(self) -> None:
        if (
            not isinstance(self.project_id, UUID)
            or type(self.revision) is not int
            or not 0 < self.revision < 2**63 - 1
            or not isinstance(self.runtime, WorkerBeeRuntimeSelection)
            or type(self.runtime_project) is not str
            or not re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", self.runtime_project
            )
        ):
            raise ValueError("Invalid WorkerBee project route")
