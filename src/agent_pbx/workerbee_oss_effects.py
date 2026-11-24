"""The released OSS Session Start and Exec contract under a private peer owner."""

from dataclasses import dataclass
from hashlib import sha256
import json
import re
from typing import Callable, Mapping, Protocol

from .workerbee_managed_edge import (
    EXEC, SESSION_START, EdgeRefusal, OssCall, OssEffectScope, OssExec,
    OssExecResult, OssSessionResult, OssTool, OssToolResult, now_ms,
)


@dataclass(frozen=True, slots=True)
class ResidentWorkload:
    """Independent live measurement from the private containerd owner."""

    project: str
    app: str
    runtime_namespace: str
    owner_sha256: str
    container_id: str
    image_sha256: str
    task_pid: int
    task_start_ticks: int
    matching_tasks: int
    healthy: bool
    exec_prefix: tuple[str, ...]
    lookup_id: str

    def require(self, project: str, app: str, namespace: str) -> None:
        if (
            (self.project, self.app, self.runtime_namespace) != (project, app, namespace)
            or self.healthy is not True or type(self.matching_tasks) is not int or self.matching_tasks != 1
            or self.task_pid <= 0 or self.task_start_ticks <= 0
            or not re.fullmatch(r"workerbee-[a-z0-9-]+", self.runtime_namespace)
            or not all(re.fullmatch(r"[0-9a-f]{64}", item) for item in (
                self.owner_sha256, self.container_id, self.image_sha256,
            ))
            or not re.fullmatch(r"[0-9a-f]{12,64}", self.lookup_id)
            or not self.container_id.startswith(self.lookup_id)
            or not self.exec_prefix or self.exec_prefix[-2:] != ("exec", self.lookup_id)
        ):
            raise EdgeRefusal("managed OSS workload is not an exact healthy resident task")

    def digest(self) -> str:
        record = (self.project, self.app, self.runtime_namespace, self.owner_sha256,
                  self.container_id, self.image_sha256, self.task_pid, self.task_start_ticks)
        return sha256(json.dumps(record, separators=(",", ":")).encode()).hexdigest()


class ReleasedOssOwner(Protocol):
    """Supplied by the named owner under the edge's existing upstream fence.

    Resolve only the owner's current route, checkout identity and scoped
    namespace, independently of the incoming request. A non-unique, absent
    or reparented workload must be refused. The fence must cover all writers,
    including changes WorkerBee could see while resolving the Exec target.
    """

    def scoped_binding(self, project_id: str) -> OssEffectScope | None: ...

    def session_mode(self, project: str) -> str:
        """Measure the stock project mode without changing it."""
        ...

    def runtime_namespace(self, project: str) -> str:
        """Use the release derivation with the owned private WorkerBee state root."""
        ...

    def resident_workload(self, project: str, app: str, deadline_ms: int) -> ResidentWorkload: ...

    def call_stock(self, tool: OssTool, arguments: dict, deadline_ms: int) -> Mapping:
        """Run the exact WorkerBee 1.0.2 handler, within the deadline.

        The isolated owner must retain custody through completion or abort
        and reap, including subprocesses and any work sent to containerd.
        Return the native method result, after validating the stock envelope.
        Session Start may only operate within the exact private project scope.
        A client-only timeout or a shared runtime does not qualify.
        """
        ...


class ReleasedOssEffects:
    """Fixed stock projections and independent before/after scope readback."""

    def __init__(self, owner: ReleasedOssOwner, *, tested: frozenset[OssTool],
                 clock: Callable[[], int] = now_ms):
        if not tested <= {SESSION_START, EXEC}:
            raise ValueError("invalid tested OSS effect set")
        self.owner = owner
        self.tested = frozenset(tested)
        self.clock = clock

    def catalog(self, scope: OssEffectScope) -> tuple[OssTool, ...]:
        if self.owner.scoped_binding(scope.project_id) != scope:
            return ()
        return tuple(
            tool for tool in (SESSION_START, EXEC)
            if tool in self.tested and (tool != SESSION_START or self.owner.session_mode(scope.project) == "lazy")
        )

    def _check_scope(self, scope: OssEffectScope, deadline_ms: int) -> None:
        if self.clock() >= deadline_ms or self.owner.scoped_binding(scope.project_id) != scope:
            raise EdgeRefusal("managed OSS scope changed or expired")

    def prepare(self, scope: OssEffectScope, call: OssCall,
                deadline_ms: int) -> Callable[[], OssToolResult]:
        self._check_scope(scope, deadline_ms)
        if call.tool not in self.tested:
            raise EdgeRefusal("managed OSS effect handler is unavailable")
        if isinstance(call, OssExec):
            before = self.owner.resident_workload(scope.project, call.app, deadline_ms)
            before.require(scope.project, call.app, self.owner.runtime_namespace(scope.project))
            return lambda: self._exec(scope, call, before, deadline_ms)
        if self.owner.session_mode(scope.project) != "lazy":
            raise EdgeRefusal("managed OSS Session Start requires lazy project mode")
        return lambda: self._session_start(scope, call.goal, deadline_ms)

    def _session_start(self, scope: OssEffectScope, goal: str, deadline_ms: int) -> OssSessionResult:
        self._check_scope(scope, deadline_ms)
        if self.owner.session_mode(scope.project) != "lazy":
            raise EdgeRefusal("managed OSS Session Start requires lazy project mode")
        result = self.owner.call_stock(SESSION_START, {
            "cwd": scope.cwd, "goal": goal, "project": scope.project, "open_dashboard": False,
        }, deadline_ms)
        binding, status = result.get("source_binding"), result.get("project_status")
        if (
            result.get("project") != scope.project or result.get("cwd") != scope.cwd
            or result.get("browser_opened") is not False or result.get("mode") != "lazy"
            or result.get("explicit_project") is not True or result.get("git_root") != scope.checkout
            or not isinstance(binding, dict) or binding.get("source_mode") != "native-direct"
            or binding.get("schema") != "workerbee.native-direct-binding/v1"
            or binding.get("state") != "bound" or binding.get("project") != scope.project
            or binding.get("execution_lane") != "native-local" or binding.get("workspace_id") != scope.project
            or not isinstance(binding.get("checkout"), dict)
            or binding["checkout"].get("path_sha256") != sha256(scope.cwd.encode()).hexdigest()
            or not isinstance(status, dict) or type(status.get("running")) is not bool
        ):
            raise EdgeRefusal("managed OSS session readback differs from the scoped checkout")
        if self.owner.session_mode(scope.project) != "lazy":
            raise EdgeRefusal("managed OSS Session Start changed project mode")
        self._check_scope(scope, deadline_ms)
        return OssSessionResult(running=status["running"])

    def _exec(self, scope: OssEffectScope, call: OssExec, before: ResidentWorkload,
              deadline_ms: int) -> OssExecResult:
        self._check_scope(scope, deadline_ms)
        expected_argv = [*before.exec_prefix, *call.command]
        result = self.owner.call_stock(EXEC, {
            "project": scope.project, "namespace": scope.project,
            "app": call.app, "command": list(call.command),
        }, deadline_ms)
        self._check_scope(scope, deadline_ms)
        after = self.owner.resident_workload(scope.project, call.app, deadline_ms)
        if before != after or (
            result.get("source") != "containerd" or result.get("resolved_app") != call.app
            or result.get("resolved_namespace") != scope.project
            or result.get("cmd") != expected_argv
            or type(result.get("returncode")) is not int or result["returncode"] != 0
            or any(type(result.get(name)) is not str or len(result[name].encode()) > 2048
                   for name in ("stdout", "stderr"))
        ):
            raise EdgeRefusal("managed OSS Exec result lacks the same resident workload readback")
        self._check_scope(scope, deadline_ms)
        return OssExecResult(workload_sha256=before.digest(),
                             stdout=result["stdout"], stderr=result["stderr"])
