from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from .packages import WheelReceipt


@dataclass(frozen=True)
class RunnerQualification:
    """Receipt from independently exercised containment for one exact runner."""

    executor_sha256: str
    filesystem_readonly: bool
    private_home: bool
    detached_network: bool
    bounded_scratch: bool
    memory_and_process_limits: bool
    owned_reap: bool
    expires_at: int

    def admits(self, digest: str, now: int) -> bool:
        return (
            self.executor_sha256 == digest and self.expires_at > now
            and all((self.filesystem_readonly, self.private_home, self.detached_network,
                     self.bounded_scratch, self.memory_and_process_limits, self.owned_reap))
        )


@dataclass(frozen=True)
class WorkerResult:
    status: str
    result: bytes | None
    cleanup_receipt: str | None


class IsolatedRunner(Protocol):
    """An owner-managed supervisor, never a daemon-local process fallback.

    Implementations qualify the exact interpreter, mounts, private scratch,
    network denial, limits and subtree reap. The supervisor must enforce the
    timeout and remain reconcilable by the admitted supervisor ID. Tests inject
    inert implementations without qualifying or starting a host runner.
    """

    def qualification(self) -> RunnerQualification | None: ...

    def execute(self, supervisor: str, wheel: Path, receipt: WheelReceipt,
                request: bytes, timeout_seconds: int) -> WorkerResult: ...

    def reconcile(self, supervisor: str) -> str | None: ...
