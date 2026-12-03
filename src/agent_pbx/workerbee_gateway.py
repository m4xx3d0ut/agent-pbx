from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import threading
import time
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from datetime import timedelta
from functools import wraps
from pathlib import Path, PurePosixPath
from typing import Any, AsyncIterator, Callable, Mapping
from uuid import UUID

from mcp import ClientSession, types
from mcp.client.streamable_http import streamablehttp_client
from mcp.server.fastmcp.server import StreamableHTTPASGIApp
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from pydantic import ValidationError
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from .security import constant_time_equal, generate_token, hash_secret
from .workerbee_access import WorkerBeeAccessPolicyError
from .workerbee_cutover import WorkerBeeCutoverError, wait_workerbee_thread
from .workerbee_edge_composition import ManagedEdgeWorkspaceService
from .workerbee_managed_edge import (
    CAPABILITIES, EXEC, PROJECT_STATUS, SESSION_START, EdgeReadResult, NativeProjectScope,
    OssEffectScope, OssExec, OssSessionStart, ReadOperation,
)
from .workerbee_profile import WorkerBeeProfileIntentError, resolve_workerbee_profile_intent
from .workerbee_project_route import WorkerBeeProjectRoute
from .workerbee_runtime import (
    WORKERBEE_WORKSPACE_DIRECT_HOST,
    WorkerBeeRuntimeRegistry,
    WorkerBeeRuntimeSelection,
)
from .workerbee_mcp import pinned_workerbee_http_client
from .workerbee_policy import (
    WORKERBEE_WORKSPACE_REQUEST_APPROVAL,
    WorkerBeeWorkspacePolicyError,
    WorkerBeeWorkspacePolicyService,
    WorkerBeeWorkspaceTarget,
)
from .workerbee_snapshot_policy import (
    WorkerBeeSnapshotPolicyError,
    WorkerBeeSnapshotPolicyService,
)
from .workerbee_workspace import (
    WorkerBeeWorkspaceBinding,
    WorkerBeeWorkspaceError,
    WorkerBeeWorkspaceIncludePolicyError,
    WorkerBeeWorkspaceService,
    configured_workerbee_workspace_include_paths,
)
from .workerbee_modes import (
    WORKERBEE_EXECUTION_INTERACTIVE,
    WORKERBEE_HIGH_RISK_TOOLS,
    WORKERBEE_K1S_PROFILE_EVIDENCE_OPERATIONS,
    WORKERBEE_PROFILE_LOCAL_DEPLOY,
    WORKERBEE_PROFILE_OBSERVE,
    WORKERBEE_PROFILE_REVIEW,
    WORKERBEE_PROFILE_TRUSTED_WORKBENCH,
    WORKERBEE_SOURCE_NATIVE_DIRECT,
    WORKERBEE_SOURCE_TRUSTED_DIRECT_BIND,
    WORKERBEE_TOOL_K1S_PROFILE_EVIDENCE,
    WorkerBeeModeError,
    capability_families_for_profile,
    canonical_workerbee_execution_lane,
    reviewed_tools_for_access_profile,
    resolve_workerbee_tool_surface,
    tools_for_access_profile,
)

WORKERBEE_GATEWAY_API_VERSION = "agent-pbx.workerbee-gateway/v3"
WORKERBEE_GATEWAY_V2_API_VERSION = "agent-pbx.workerbee-gateway/v2"
WORKERBEE_GATEWAY_LEGACY_API_VERSION = "agent-pbx.workerbee-gateway/v1"
WORKERBEE_GATEWAY_TOKEN_ENV = "AGENT_PBX_WORKERBEE_GATEWAY_TOKEN"
WORKERBEE_OBSERVE_TOOLS = tools_for_access_profile(WORKERBEE_PROFILE_OBSERVE)
WORKERBEE_LOCAL_DEPLOY_TOOLS = tools_for_access_profile(
    WORKERBEE_PROFILE_LOCAL_DEPLOY
)
WORKERBEE_PROFILE_TOOLS = {
    profile: reviewed_tools_for_access_profile(profile, "platform_debug")
    for profile in (
        WORKERBEE_PROFILE_OBSERVE,
        WORKERBEE_PROFILE_REVIEW,
        WORKERBEE_PROFILE_LOCAL_DEPLOY,
        WORKERBEE_PROFILE_TRUSTED_WORKBENCH,
    )
}
WORKERBEE_MUTATING_TOOLS = frozenset(
    {
        "workerbee_v1_session_start",
        "workerbee_v1_project_mode_set",
        "workerbee_v1_project_start",
        "workerbee_v1_project_stop",
        "workerbee_v1_project_runbook_update",
        "workerbee_v1_project_runbook_import",
        "workerbee_v1_profile_start",
        "workerbee_v1_profile_stop",
        "workerbee_v1_profile_validate",
        "workerbee_v1_profile_workload_validate",
        "workerbee_v1_edge_link_start",
        "workerbee_v1_edge_link_stop",
        "workerbee_v1_edge_link_validate",
        "workerbee_v1_image_build",
        "workerbee_v1_manifest_prepare",
        "workerbee_v1_manifest_deploy_local",
        "workerbee_v1_workload_restart",
        "workerbee_v1_ingress_route_apply",
        "workerbee_v1_exec",
        "workerbee_v1_project_runbook_export",
        "workerbee_v1_bundle_export",
    }
)
WORKERBEE_PROJECT_SCOPED_TOOLS = frozenset(
    tool
    for tools in WORKERBEE_PROFILE_TOOLS.values()
    for tool in tools
    if tool
    not in {
        "workerbee_v1_capabilities",
        "workerbee_v1_ingress_status",
        WORKERBEE_TOOL_K1S_PROFILE_EVIDENCE,
    }
)
_MANAGED_READ_TOOLS = (CAPABILITIES, PROJECT_STATUS)
_MANAGED_OSS_TOOLS = (SESSION_START, EXEC)
_LEASE_ID = re.compile(r"^[a-f0-9]{32}$")
_CURRENT_LEASE: ContextVar[WorkerBeeGatewayLease | None] = ContextVar(
    "agent_pbx_workerbee_gateway_lease", default=None
)


class WorkerBeeGatewayError(RuntimeError):
    def __init__(self, code: str, message: str, remediation: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.remediation = remediation

    def public_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "remediation": self.remediation,
        }


@dataclass(frozen=True, slots=True)
class WorkerBeeGatewayLease:
    lease_id: str
    token_hash: str
    agent_id: str
    codex_session_id: str
    profile: str
    capability_families: tuple[str, ...]
    requested_tools: tuple[str, ...]
    allowed_tools: tuple[str, ...]
    source_mode: str
    execution_lane: str
    backend: str
    backend_instance_id: str
    backend_generation: int
    backend_fingerprint: str
    workspace_binding_id: str
    path_domain_receipt_sha256: str
    project: str
    status: str
    created_at: float
    expires_at: float | None
    revoked_at: float | None = None
    source_project: str = ""
    working_subpath: str = "."
    scenario_label: str | None = None
    project_id: str | None = None
    route_revision: int | None = None
    native_catalog_mode: str | None = None
    caller_admission_sha256: str | None = None

    def private_dict(self) -> dict[str, Any]:
        fields = asdict(self)
        if self.project_id is None and self.route_revision is None:
            del fields["project_id"], fields["route_revision"]
        if self.native_catalog_mode is None:
            del fields["native_catalog_mode"]
        if self.caller_admission_sha256 is None:
            del fields["caller_admission_sha256"]
        return {
            "api_version": WORKERBEE_GATEWAY_API_VERSION,
            **fields,
            "capability_families": list(self.capability_families),
            "requested_tools": list(self.requested_tools),
            "allowed_tools": list(self.allowed_tools),
        }

    def public_dict(self) -> dict[str, Any]:
        result = self.private_dict()
        result.pop("token_hash", None)
        return result


def _atomic_private_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.parent.chmod(0o700)
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    try:
        with temporary.open("w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), 0o600)
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        path.chmod(0o600)
    finally:
        temporary.unlink(missing_ok=True)


def _gated(kind: str):
    def decorate(method):
        @wraps(method)
        def guarded(self, *args, **kwargs):
            if kind == "lease_issue":
                self.require_scope(kwargs["agent_id"], kwargs["workspace_binding_id"])
            with self.runtime_registry.admission(kind):
                if isinstance(self.workspace_service, ManagedEdgeWorkspaceService):
                    with self._lease_lock:
                        return method(self, *args, **kwargs)
                return method(self, *args, **kwargs)
        return guarded
    return decorate


class WorkerBeeGatewayService:
    """Bind one Codex session to one selected backend generation and workspace."""

    def __init__(
        self,
        state_root: Path,
        runtime_registry: WorkerBeeRuntimeRegistry,
        workspace_service: WorkerBeeWorkspaceService,
        *,
        clock: Callable[[], float] = time.time,
        binding_refreshed: Callable[
            [WorkerBeeGatewayLease, WorkerBeeGatewayLease, WorkerBeeWorkspaceBinding],
            None,
        ]
        | None = None,
        binding_validated: Callable[
            [WorkerBeeGatewayLease, WorkerBeeWorkspaceBinding],
            None,
        ]
        | None = None,
        workspace_policy: WorkerBeeWorkspacePolicyService | None = None,
        snapshot_policy: WorkerBeeSnapshotPolicyService | None = None,
        project_id: UUID | None = None,
        project_route: Callable[[], WorkerBeeProjectRoute | None] | None = None,
        binding_scope: Callable[[str, str], None] | None = None,
        target_scope: Callable[[str, str, str], object] | None = None,
        argument_scope: Callable[[Mapping[str, Any]], None] | None = None,
    ) -> None:
        if (project_id is None) != (project_route is None) or (
            project_id is not None and (
                not isinstance(project_id, UUID)
                or not isinstance(workspace_service, ManagedEdgeWorkspaceService)
                or runtime_registry.cutover is None
            )
        ):
            raise ValueError("A project gateway requires its own managed route and cutover")
        self.state_root = state_root.expanduser().resolve()
        self.runtime_registry = runtime_registry
        self.workspace_service = workspace_service
        self.clock = clock
        self.binding_refreshed = binding_refreshed
        self.binding_validated = binding_validated
        self.workspace_policy = workspace_policy
        self.snapshot_policy = snapshot_policy
        self.project_id = project_id
        self.project_route = project_route
        self.binding_scope = binding_scope
        self.target_scope = target_scope
        self.argument_scope = argument_scope
        self.effect_access = None
        self._lease_lock = threading.RLock()
        self._mutation_lock = threading.Lock()
        self._active_mutations: dict[str, int] = {}

    @_gated("lease_issue")
    def issue(
        self,
        *,
        agent_id: str,
        codex_session_id: str,
        profile: str,
        workspace_binding_id: str,
        execution_lane: str = WORKERBEE_EXECUTION_INTERACTIVE,
        ttl_seconds: float | None = None,
    ) -> tuple[WorkerBeeGatewayLease, str]:
        selected_profile = str(profile or "").strip().lower()
        try:
            requested_tools = tools_for_access_profile(selected_profile)
            families = capability_families_for_profile(selected_profile)
            selected_lane = canonical_workerbee_execution_lane(execution_lane)
        except WorkerBeeModeError as exc:
            raise WorkerBeeGatewayError(
                exc.code, exc.message, exc.remediation
            ) from exc
        if selected_lane != WORKERBEE_EXECUTION_INTERACTIVE:
            raise WorkerBeeGatewayError(
                "WORKERBEE_GATEWAY_EXECUTION_LANE_DENIED",
                "Gateway leases use only the interactive-gateway lane.",
                "Request controlled-run through its root-owned immutable workflow.",
            )
        runtime = self.runtime_registry.selected()
        if runtime is None:
            raise WorkerBeeGatewayError(
                "WORKERBEE_RUNTIME_UNSELECTED",
                "No verified WorkerBee runtime is selected.",
                "Refresh WorkerBee runtime posture before issuing a session binding.",
            )
        allowed_tools = reviewed_tools_for_access_profile(
            selected_profile, runtime.backend
        )
        binding = self.workspace_service.load(workspace_binding_id)
        route = self._current_project_route(runtime, binding.project)
        caller_admission = self._caller_admission(runtime, binding, agent_id, selected_profile)
        full_native = self.native_mode(runtime) == "full" and (
            selected_profile == WORKERBEE_PROFILE_TRUSTED_WORKBENCH or caller_admission is not None
        )
        try:
            self.workspace_service.verify_runtime(binding, runtime)
            if isinstance(self.workspace_service, ManagedEdgeWorkspaceService):
                if self.native_mode(runtime) != "off":
                    native_scope = self._native_scope(
                        runtime, binding, agent_id=agent_id, profile=selected_profile, working_subpath=".",
                    )
                    catalog = self.workspace_service.edge.project_tools(runtime, scope=native_scope).catalog
                    advertised = tuple(tool.name for tool in catalog or ())
                    if any(self.uses_typed_native_tool(runtime, tool) for tool in advertised):
                        oss_scope = self._oss_effect_scope(
                            route, binding, agent_id=agent_id, profile=selected_profile, working_subpath=".",
                        )
                        options = {"oss_scope": oss_scope} if oss_scope is not None else {}
                        oss_catalog = self.workspace_service.edge.read(runtime, operation="catalog", **options)
                        verified = {*oss_catalog.tools, *oss_catalog.oss_effects}
                        advertised = tuple(
                            tool for tool in advertised
                            if not self.uses_typed_native_tool(runtime, tool) or tool in verified
                        )
                    if full_native:
                        allowed_tools = tuple(tool for tool in advertised if self._native_full_tool(runtime, tool))
                else:
                    scope = self._oss_effect_scope(
                        route, binding, agent_id=agent_id, profile=selected_profile, working_subpath=".",
                    )
                    options = {"oss_scope": scope} if scope is not None else {}
                    observed = self.workspace_service.edge.read(runtime, operation="catalog", **options)
                    advertised = (*observed.tools, *observed.oss_effects)
                allowed_tools = tuple(tool for tool in allowed_tools if tool in advertised)
                if not allowed_tools:
                    raise WorkerBeeGatewayError(
                        "WORKERBEE_EDGE_TOOL_UNAVAILABLE",
                        "The verified edge has no reviewed read tools for this profile.",
                    )
        except Exception as exc:
            code = str(getattr(exc, "code", "WORKERBEE_WORKSPACE_BINDING_INVALID"))
            raise WorkerBeeGatewayError(code, str(exc)) from exc
        lease_id = secrets.token_hex(16)
        token = generate_token()
        now = self.clock()
        lease = WorkerBeeGatewayLease(
            lease_id=lease_id,
            token_hash=hash_secret(token),
            agent_id=self._identity(agent_id, "agent_id"),
            codex_session_id=str(codex_session_id or "").strip(),
            profile=selected_profile,
            capability_families=tuple(families),
            requested_tools=tuple(requested_tools),
            allowed_tools=tuple(allowed_tools),
            source_mode=binding.source_mode,
            execution_lane=selected_lane,
            backend=runtime.backend,
            backend_instance_id=runtime.instance_id,
            backend_generation=runtime.generation,
            backend_fingerprint=runtime.fingerprint,
            workspace_binding_id=binding.binding_id,
            path_domain_receipt_sha256=binding.path_domain.receipt_sha256,
            project=binding.project,
            status="active",
            created_at=now,
            expires_at=(now + max(30.0, ttl_seconds) if ttl_seconds else None),
            source_project=binding.project,
            working_subpath=".",
            project_id=str(route.project_id) if route else None,
            route_revision=route.revision if route else None,
            native_catalog_mode="full" if full_native else None,
            caller_admission_sha256=caller_admission,
        )
        with self._lease_lock:
            _atomic_private_json(self._lease_path(lease_id), lease.private_dict())
        return lease, token

    def load(self, lease_id: str) -> WorkerBeeGatewayLease:
        path = self._lease_path(lease_id)
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise WorkerBeeGatewayError(
                "WORKERBEE_GATEWAY_LEASE_NOT_FOUND",
                "WorkerBee gateway lease was not found.",
            ) from exc
        except (OSError, json.JSONDecodeError) as exc:
            raise WorkerBeeGatewayError(
                "WORKERBEE_GATEWAY_LEASE_INVALID",
                "WorkerBee gateway lease is unreadable.",
            ) from exc
        api_version = payload.pop("api_version", "")
        if api_version == WORKERBEE_GATEWAY_LEGACY_API_VERSION:
            profile = str(payload.get("profile") or "")
            try:
                payload["capability_families"] = capability_families_for_profile(
                    profile
                )
                payload["requested_tools"] = tuple(payload.get("allowed_tools") or ())
            except WorkerBeeModeError as exc:
                raise WorkerBeeGatewayError(
                    "WORKERBEE_GATEWAY_LEASE_INVALID",
                    "Legacy WorkerBee gateway lease has an unknown profile.",
                ) from exc
            try:
                legacy_binding = self.workspace_service.load(
                    str(payload.get("workspace_binding_id") or "")
                )
                payload["source_mode"] = legacy_binding.source_mode
                payload["path_domain_receipt_sha256"] = (
                    legacy_binding.path_domain.receipt_sha256
                )
            except WorkerBeeWorkspaceError as exc:
                raise WorkerBeeGatewayError(exc.code, exc.message, exc.remediation) from exc
            payload["execution_lane"] = WORKERBEE_EXECUTION_INTERACTIVE
        elif api_version == WORKERBEE_GATEWAY_V2_API_VERSION:
            try:
                legacy_binding = self.workspace_service.load(
                    str(payload.get("workspace_binding_id") or "")
                )
                payload["path_domain_receipt_sha256"] = (
                    legacy_binding.path_domain.receipt_sha256
                )
            except WorkerBeeWorkspaceError as exc:
                raise WorkerBeeGatewayError(exc.code, exc.message, exc.remediation) from exc
        elif api_version != WORKERBEE_GATEWAY_API_VERSION:
            raise WorkerBeeGatewayError(
                "WORKERBEE_GATEWAY_LEASE_VERSION_UNSUPPORTED",
                "WorkerBee gateway lease has an unsupported version.",
            )
        payload["capability_families"] = tuple(
            payload.get("capability_families") or ()
        )
        payload["requested_tools"] = tuple(payload.get("requested_tools") or ())
        payload["allowed_tools"] = tuple(payload.get("allowed_tools") or ())
        payload.setdefault("source_project", str(payload.get("project") or ""))
        payload.setdefault("working_subpath", ".")
        payload.setdefault("scenario_label", None)
        try:
            lease = WorkerBeeGatewayLease(**payload)
            if lease.project_id is not None or lease.route_revision is not None:
                if (
                    type(lease.project_id) is not str
                    or str(UUID(lease.project_id)) != lease.project_id
                    or type(lease.route_revision) is not int
                    or not 0 < lease.route_revision < 2**63 - 1
                ):
                    raise ValueError("Invalid project lease coordinates")
            if lease.native_catalog_mode is not None and (
                lease.native_catalog_mode != "full" or lease.backend != "oss"
                or lease.project_id is None
                or (
                    lease.profile != WORKERBEE_PROFILE_TRUSTED_WORKBENCH
                    and lease.caller_admission_sha256 is None
                )
            ):
                raise ValueError("Invalid native catalog mode")
            if lease.caller_admission_sha256 is not None and (
                lease.native_catalog_mode != "full"
                or lease.profile != WORKERBEE_PROFILE_LOCAL_DEPLOY
                or not re.fullmatch(r"[a-f0-9]{64}", lease.caller_admission_sha256)
            ):
                raise ValueError("Invalid caller admission digest")
            return lease
        except (TypeError, ValueError) as exc:
            raise WorkerBeeGatewayError(
                "WORKERBEE_GATEWAY_LEASE_INVALID",
                "WorkerBee gateway lease has invalid fields.",
            ) from exc

    def require_scope(self, agent_id: str, binding_id: str) -> None:
        if self.binding_scope is not None:
            self.binding_scope(agent_id, binding_id)

    def authenticate(self, lease_id: str, token: str) -> WorkerBeeGatewayLease:
        lease = self.load(lease_id)
        if not token or not constant_time_equal(hash_secret(token), lease.token_hash):
            raise WorkerBeeGatewayError(
                "WORKERBEE_GATEWAY_AUTH_FAILED",
                "WorkerBee gateway lease token is invalid.",
            )
        if lease.status != "active" or lease.revoked_at is not None:
            raise WorkerBeeGatewayError(
                "WORKERBEE_GATEWAY_LEASE_REVOKED",
                "WorkerBee gateway lease is no longer active.",
            )
        if lease.expires_at is not None and self.clock() >= lease.expires_at:
            raise WorkerBeeGatewayError(
                "WORKERBEE_GATEWAY_LEASE_EXPIRED",
                "WorkerBee gateway lease expired.",
            )
        self.require_scope(lease.agent_id, lease.workspace_binding_id)
        project_id = str(self.project_id) if self.project_id is not None else None
        if lease.project_id != project_id:
            raise WorkerBeeGatewayError(
                "WORKERBEE_PROJECT_ROUTE_REBIND_REQUIRED",
                "This lease belongs to another WorkerBee project scope.",
            )
        return lease

    def validate(self, lease_id: str, token: str) -> WorkerBeeGatewayLease:
        lease = self.authenticate(lease_id, token)
        runtime = self.runtime_registry.selected()
        if runtime is None:
            raise WorkerBeeGatewayError(
                "WORKERBEE_RUNTIME_UNSELECTED",
                "No verified WorkerBee runtime is selected.",
            )
        self._require_project_lease(lease, runtime)
        if (
            lease.backend != runtime.backend
            or lease.backend_instance_id != runtime.instance_id
            or lease.backend_generation != runtime.generation
            or lease.backend_fingerprint != runtime.fingerprint
        ):
            raise WorkerBeeGatewayError(
                "WORKERBEE_BACKEND_REBIND_REQUIRED",
                (
                    f"This session is bound to {lease.backend} generation "
                    f"{lease.backend_generation}; the selected runtime is "
                    f"{runtime.backend} generation {runtime.generation}."
                ),
                "Restart or resume the session through Agent PBX after reviewing its workspace binding.",
            )
        binding = self.workspace_service.load(lease.workspace_binding_id)
        if binding.source_mode != lease.source_mode:
            raise WorkerBeeGatewayError(
                "WORKERBEE_SOURCE_MODE_DRIFT",
                "Gateway lease and workspace binding source modes differ.",
            )
        try:
            self.workspace_service.verify_runtime(binding, runtime)
        except Exception as exc:
            raise WorkerBeeGatewayError(
                str(getattr(exc, "code", "WORKERBEE_WORKSPACE_BINDING_INVALID")),
                str(exc),
            ) from exc
        self._validate_binding_scope(lease, binding)
        self._validate_caller_admission(lease, runtime, binding)
        self._validate_current_path_policy(lease, binding)
        self._notify_binding_validated(lease, binding)
        return lease

    def current_binding(
        self,
        lease_id: str,
        *,
        reconcile_metadata: bool = True,
    ) -> tuple[WorkerBeeGatewayLease, WorkerBeeWorkspaceBinding]:
        """Return one active internal lease/binding pair after full revalidation."""

        lease = self.load(lease_id)
        if lease.status != "active" or lease.revoked_at is not None:
            raise WorkerBeeGatewayError(
                "WORKERBEE_GATEWAY_LEASE_REVOKED",
                "WorkerBee gateway lease is no longer active.",
            )
        if lease.expires_at is not None and self.clock() >= lease.expires_at:
            raise WorkerBeeGatewayError(
                "WORKERBEE_GATEWAY_LEASE_EXPIRED",
                "WorkerBee gateway lease expired.",
            )
        _runtime, binding = self._refresh_context(lease, reconcile_metadata=reconcile_metadata)
        return lease, binding

    def _caller_admission(self, runtime, binding, agent_id: str, profile: str) -> str | None:
        if (
            profile != WORKERBEE_PROFILE_LOCAL_DEPLOY or runtime.backend != "oss"
            or not self.project_id or self.native_mode(runtime) != "full"
            or self.effect_access is None or not self.effect_access.caller_admissions
            or self.workspace_policy is None or binding.source_mode != WORKERBEE_SOURCE_NATIVE_DIRECT
            or binding.source_root != binding.runtime_workspace_path
        ):
            return None
        view = self.workspace_policy.get_policy(agent_id)
        if (
            view["effective"]["policy"] != "scoped-workbench"
            or not view["effective"]["allowed_roots"] or view["constrained"]
            or view["effective_digest"] != binding.path_domain.workspace_policy_digest
        ):
            return None
        return self.effect_access.caller_admission(
            agent_id=agent_id, project_id=str(self.project_id), source_root=binding.source_root,
            workspace_policy_digest=binding.path_domain.workspace_policy_digest,
        )

    def _validate_caller_admission(self, lease, runtime, binding) -> None:
        if (
            lease.caller_admission_sha256 is not None
            and self._caller_admission(runtime, binding, lease.agent_id, lease.profile)
            != lease.caller_admission_sha256
        ):
            self.revoke(lease.lease_id)
            raise WorkerBeeGatewayError(
                "WORKERBEE_CALLER_ADMISSION_REVOKED",
                "The caller's owner-approved OSS admission is no longer current.",
            )

    @_gated("lease_revoke")
    def revoke(self, lease_id: str) -> WorkerBeeGatewayLease:
        with self._lease_lock:
            lease = self.load(lease_id)
            if lease.revoked_at is not None:
                return lease
            updated = WorkerBeeGatewayLease(
                **{
                    **asdict(lease),
                    "status": "revoked",
                    "revoked_at": self.clock(),
                }
            )
            _atomic_private_json(self._lease_path(lease_id), updated.private_dict())
            return updated

    def active_leases(self) -> tuple[WorkerBeeGatewayLease, ...]:
        """Return active lease records in deterministic creation order."""

        leases: list[WorkerBeeGatewayLease] = []
        root = self.state_root / "leases"
        with self._lease_lock:
            if root.is_dir():
                for path in sorted(root.glob("*.json")):
                    try:
                        lease = self.load(path.stem)
                    except WorkerBeeGatewayError:
                        continue
                    if lease.status == "active" and lease.revoked_at is None:
                        leases.append(lease)
        return tuple(sorted(leases, key=lambda item: (item.created_at, item.lease_id)))

    def revoke_superseded_for_agent(
        self,
        agent_id: str,
        *,
        keep_lease_id: str,
    ) -> tuple[WorkerBeeGatewayLease, ...]:
        """Revoke every active predecessor for one durable Agent lease."""

        target = self._identity(agent_id, "agent_id")
        keep = self._identity(keep_lease_id, "keep_lease_id")
        revoked: list[WorkerBeeGatewayLease] = []
        with self._lease_lock:
            for lease in self.active_leases():
                if lease.agent_id == target and lease.lease_id != keep:
                    revoked.append(self.revoke(lease.lease_id))
        return tuple(revoked)

    def reconcile_active_references(
        self,
        current_by_agent: Mapping[str, str],
    ) -> dict[str, Any]:
        """Revoke active leases not named by their Agent's durable record."""

        normalized = {
            str(agent_id).strip(): str(lease_id).strip()
            for agent_id, lease_id in current_by_agent.items()
            if str(agent_id).strip() and str(lease_id).strip()
        }
        kept: list[str] = []
        revoked: list[str] = []
        expired: list[str] = []
        now = self.clock()
        with self._lease_lock:
            for lease in self.active_leases():
                is_expired = lease.expires_at is not None and now >= lease.expires_at
                if not is_expired and normalized.get(lease.agent_id) == lease.lease_id:
                    kept.append(lease.lease_id)
                    continue
                self.revoke(lease.lease_id)
                revoked.append(lease.lease_id)
                if is_expired:
                    expired.append(lease.lease_id)
        return {
            "active_before": len(kept) + len(revoked),
            "kept_count": len(kept),
            "revoked_count": len(revoked),
            "expired_count": len(expired),
            "kept_lease_ids": kept,
            "revoked_lease_ids": revoked,
        }

    def impact(self) -> dict[str, Any]:
        leases = [lease.public_dict() for lease in self.active_leases()]
        with self._mutation_lock:
            mutations = dict(self._active_mutations)
        return {
            "api_version": WORKERBEE_GATEWAY_API_VERSION,
            "active_leases": leases,
            "active_mutations": mutations,
            "mutation_count": sum(mutations.values()),
        }

    def switch_impact(self, controlled: Mapping[str, Any]) -> dict[str, Any]:
        """Build the preview inventory from durable bindings and effective policy."""
        gateway = self.impact()
        leases = gateway["active_leases"]
        policy = []
        if self.workspace_policy is not None:
            policy.append(self.workspace_policy.get_policy())
            policy.extend(
                self.workspace_policy.get_policy(lease["agent_id"])
                for lease in leases
            )
        return {
            "api_version": "agent-pbx.workerbee-switch-impact/v1",
            "active_leases": leases,
            "active_mutations": gateway["active_mutations"],
            "active_controlled_runs": controlled["active_controlled_runs"],
            "mutation_count": gateway["mutation_count"] + controlled["mutation_count"],
            "workspace_bindings": self.workspace_service.cutover_inventory_digest(),
            "workspace_policy": hashlib.sha256(json.dumps(
                policy, sort_keys=True, separators=(",", ":"),
            ).encode()).hexdigest(),
        }

    def prepare_arguments(
        self,
        lease: WorkerBeeGatewayLease,
        tool_name: str,
        arguments: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        if tool_name not in lease.allowed_tools:
            raise WorkerBeeGatewayError(
                "WORKERBEE_TOOL_NOT_ALLOWED",
                f"WorkerBee tool {tool_name!r} is not allowed by profile {lease.profile!r}.",
            )
        binding = self.workspace_service.load(lease.workspace_binding_id)
        if (
            binding.source_mode == WORKERBEE_SOURCE_TRUSTED_DIRECT_BIND
            and (
                tool_name == "workerbee_v1_session_start"
                or tool_name in WORKERBEE_PROJECT_SCOPED_TOOLS
            )
        ):
            runtime = self.runtime_registry.selected()
            if runtime is None:
                raise WorkerBeeGatewayError(
                    "WORKERBEE_RUNTIME_UNSELECTED",
                    "No verified WorkerBee runtime is selected.",
                )
            try:
                # The workspace service owns both the approved roots and the
                # administrator ceiling.  Callers cannot substitute either;
                # every operation-time check derives them from service state.
                self.workspace_service.revalidate_trusted_direct(binding, runtime)
            except WorkerBeeWorkspaceError as exc:
                raise WorkerBeeGatewayError(exc.code, exc.message, exc.remediation) from exc
        supplied = dict(arguments or {})
        if self.argument_scope is not None:
            self.argument_scope(supplied)
        if tool_name == WORKERBEE_TOOL_K1S_PROFILE_EVIDENCE:
            allowed_arguments = {"operation", "profile", "component"}
            unexpected = sorted(set(supplied) - allowed_arguments)
            operation = supplied.get("operation")
            if unexpected:
                raise WorkerBeeGatewayError(
                    "WORKERBEE_K1S_PROFILE_EVIDENCE_ARGUMENT_INVALID",
                    "WorkerBee K1s profile evidence received unsupported arguments: "
                    + ", ".join(unexpected),
                )
            if (
                not isinstance(operation, str)
                or operation not in WORKERBEE_K1S_PROFILE_EVIDENCE_OPERATIONS
            ):
                raise WorkerBeeGatewayError(
                    "WORKERBEE_K1S_PROFILE_EVIDENCE_OPERATION_INVALID",
                    "WorkerBee K1s profile evidence operation must be one of: "
                    + ", ".join(WORKERBEE_K1S_PROFILE_EVIDENCE_OPERATIONS),
                )
            for optional in ("profile", "component"):
                value = supplied.get(optional)
                if value is not None and not isinstance(value, str):
                    raise WorkerBeeGatewayError(
                        "WORKERBEE_K1S_PROFILE_EVIDENCE_ARGUMENT_INVALID",
                        f"WorkerBee K1s profile evidence {optional} must be a string or null.",
                    )
            return supplied
        supplied_project = str(supplied.get("project") or "").strip()
        if (
            tool_name != "workerbee_v1_session_start"
            and supplied_project
            and supplied_project != lease.project
        ):
            raise WorkerBeeGatewayError(
                "WORKERBEE_PROJECT_SCOPE_MISMATCH",
                "WorkerBee tool call targets a project outside this session binding.",
            )
        if tool_name == "workerbee_v1_session_start":
            goal = str(supplied.get("goal") or "Agent PBX managed session").strip()
            prepared = binding.session_start_args(goal=goal)
            working_subpath = str(lease.working_subpath or ".").strip() or "."
            if working_subpath != ".":
                prepared["cwd"] = str(
                    PurePosixPath(binding.runtime_workspace_path) / working_subpath
                )
            prepared["project"] = lease.project
            return prepared
        if tool_name in WORKERBEE_PROJECT_SCOPED_TOOLS:
            supplied.setdefault("project", lease.project)
        return supplied

    def _oss_effect_scope(
        self, route, binding, *, agent_id, profile, working_subpath, require_scoped_oss=True,
    ):
        workspace = self.workspace_service
        if (
            not isinstance(workspace, ManagedEdgeWorkspaceService) or self.effect_access is None
            or route is None or route.runtime.backend != "oss"
            or route.transport_identity_sha256 != workspace.edge.config.oss.server_sha256
            or (require_scoped_oss and not workspace.edge.config.oss.scoped_oss_effects)
            or profile not in (WORKERBEE_PROFILE_LOCAL_DEPLOY, WORKERBEE_PROFILE_TRUSTED_WORKBENCH)
            or binding.source_mode != WORKERBEE_SOURCE_NATIVE_DIRECT
            or binding.source_root != binding.runtime_workspace_path
        ):
            return None
        try:
            access = self.effect_access.get_profile(agent_id, selected_backend="oss")
            if (
                access["effective_profile"] != profile or access["source_mode_constrained"]
                or access["source_mode"] != WORKERBEE_SOURCE_NATIVE_DIRECT
                or access["execution_lane"] != WORKERBEE_EXECUTION_INTERACTIVE
            ):
                return None
            if profile == WORKERBEE_PROFILE_TRUSTED_WORKBENCH:
                entity = self.effect_access.store.get_agent(agent_id)
                if entity is None:
                    return None
                metadata = dict(entity.get("metadata") or {})
                metadata["agent_type"] = entity["agent_type"]
                intent = resolve_workerbee_profile_intent(agent_id, metadata)
                if intent.profile != profile or intent.workspace_policy_digest != binding.path_domain.workspace_policy_digest:
                    return None
            root = Path(binding.source_root)
            cwd = root / working_subpath
            if not cwd.is_dir() or cwd.resolve(strict=True) != cwd:
                return None
            return OssEffectScope(
                project_id=str(route.project_id), route_revision=route.revision,
                project=route.runtime_project, binding_id=binding.binding_id,
                path_domain_sha256=binding.path_domain.receipt_sha256,
                checkout=str(root), cwd=str(cwd),
            )
        except (OSError, ValidationError, WorkerBeeAccessPolicyError, WorkerBeeProfileIntentError):
            return None

    def native_mode(self, runtime: WorkerBeeRuntimeSelection) -> str:
        workspace = self.workspace_service
        if self.project_id is None or not isinstance(workspace, ManagedEdgeWorkspaceService):
            return "off"
        return workspace.edge.peers[runtime.backend].native_project_tools

    def native_uses_oss_effect(self, runtime: WorkerBeeRuntimeSelection) -> bool:
        return runtime.backend == "oss" and self.workspace_service.edge.config.oss.scoped_oss_effects

    def uses_typed_native_tool(self, runtime: WorkerBeeRuntimeSelection, tool: str) -> bool:
        return tool == PROJECT_STATUS or (tool in _MANAGED_OSS_TOOLS and self.native_uses_oss_effect(runtime))

    def native_allowed_tools(self, lease: WorkerBeeGatewayLease, runtime: WorkerBeeRuntimeSelection) -> set[str]:
        surface = self._profile_surface(lease, list(lease.allowed_tools))
        if self.native_mode(runtime) == "full" and lease.native_catalog_mode == "full":
            return {tool for tool in lease.allowed_tools if self._native_full_tool(runtime, tool)}
        return set(surface.effective_tools) & set(lease.allowed_tools)

    def _native_full_tool(self, runtime: WorkerBeeRuntimeSelection, tool: str) -> bool:
        if tool.startswith("workerbee_v1_controlled_run_"):
            return False
        if tool not in WORKERBEE_HIGH_RISK_TOOLS:
            return True
        workspace = self.workspace_service
        return (
            runtime.backend == "oss"
            and isinstance(workspace, ManagedEdgeWorkspaceService)
            and tool in workspace.edge.config.oss.oss_admin_tools
        )

    def _native_scope(self, runtime, binding, *, agent_id, profile, working_subpath) -> NativeProjectScope:
        unavailable = WorkerBeeGatewayError(
            "WORKERBEE_EDGE_TOOL_UNAVAILABLE", "Native tools require the current project access and workspace.",
        )
        route = self._current_project_route(runtime, binding.project)
        if route is None or self.effect_access is None:
            raise unavailable
        try:
            access = self.effect_access.get_profile(agent_id, selected_backend=runtime.backend)
            if (
                access["effective_profile"] != profile or access["source_mode_constrained"]
                or access["source_mode"] != binding.source_mode
                or access["execution_lane"] != WORKERBEE_EXECUTION_INTERACTIVE
            ):
                raise unavailable
            if (
                self.native_mode(runtime) == "full" and profile == WORKERBEE_PROFILE_TRUSTED_WORKBENCH
                and self._oss_effect_scope(
                    route, binding, agent_id=agent_id, profile=profile, working_subpath=working_subpath,
                    require_scoped_oss=False,
                ) is None
            ):
                raise unavailable
            checkout = Path(binding.source_root)
            cwd = checkout / working_subpath
            if cwd.resolve(strict=True) != cwd or not cwd.is_dir():
                raise unavailable
            return NativeProjectScope(
                project_id=str(route.project_id), route_revision=route.revision, project=route.runtime_project,
                binding_id=binding.binding_id, path_domain_sha256=binding.path_domain.receipt_sha256,
                checkout=str(checkout), cwd=str(cwd), runtime_workspace=binding.runtime_workspace_path,
            )
        except (OSError, ValidationError, WorkerBeeAccessPolicyError):
            raise unavailable from None

    def native_project_tools(self, lease, runtime, *, tool=None, arguments=None):
        unavailable = WorkerBeeGatewayError(
            "WORKERBEE_EDGE_TOOL_UNAVAILABLE", "This native tool is unavailable on the current project lease.",
        )
        with self._lease_lock:
            current, binding = self.current_binding(lease.lease_id, reconcile_metadata=False)
            if current != lease or (tool is not None and tool not in self.native_allowed_tools(lease, runtime)):
                raise unavailable
            coordinates = dict(
                agent_id=lease.agent_id, profile=lease.profile, working_subpath=lease.working_subpath,
            )
            scope = self._native_scope(runtime, binding, **coordinates)
            supplied = dict(arguments or {})
            if tool == SESSION_START:
                prepared = self.prepare_arguments(lease, tool, supplied)
                for key in ("project", "cwd", "open_dashboard"):
                    if key in supplied and supplied[key] != prepared.get(key):
                        raise WorkerBeeGatewayError(
                            "WORKERBEE_PROJECT_SCOPE_MISMATCH", "Native Session Start is limited to the lease workspace.",
                        )
                supplied = prepared
            elif tool == WORKERBEE_TOOL_K1S_PROFILE_EVIDENCE:
                supplied = self.prepare_arguments(lease, tool, supplied)
            for key in ("project", "namespace"):
                if key in supplied and supplied[key] is not None and supplied[key] != scope.project:
                    raise WorkerBeeGatewayError(
                        "WORKERBEE_PROJECT_SCOPE_MISMATCH", "Native tool call targets a different project.",
                    )
            if runtime.backend == "oss" and tool == "workerbee_v1_image_build":
                tag = supplied.get("tag")
                if tag is not None and (
                    not isinstance(tag, str)
                    or not re.fullmatch(
                        rf"localhost/workerbee-{re.escape(scope.project)}"
                        r"(?:-[a-z0-9][a-z0-9._-]*)?:[a-z0-9][a-z0-9._-]*",
                        tag,
                    )
                ):
                    raise WorkerBeeGatewayError(
                        "WORKERBEE_EDGE_ARGUMENT_INVALID",
                        "The image tag must use the exact OSS project image prefix.",
                        f"Use localhost/workerbee-{scope.project}:<tag>.",
                    )
            if tool in WORKERBEE_MUTATING_TOOLS:
                self.require_current_workspace(lease)

            def validate_dispatch():
                self.require_scope(lease.agent_id, lease.workspace_binding_id)
                if (
                    self.load(lease.lease_id) != lease
                    or self.workspace_service.load(binding.binding_id) != binding
                    or (lease.expires_at is not None and self.clock() >= lease.expires_at)
                    or self._native_scope(runtime, binding, **coordinates) != scope
                ):
                    raise unavailable
                self._validate_current_path_policy(lease, binding)
                if tool is not None:
                    if (
                        binding.source_mode == WORKERBEE_SOURCE_NATIVE_DIRECT and self.native_mode(runtime) == "full"
                    ):
                        self._require_current_native_binding(runtime, binding)
                    self.runtime_registry.cutover.authorize_project_effect(scope, lease.lease_id, backend=runtime.backend)

            return self.workspace_service.edge.project_tools(
                runtime, scope=scope, lease_id=lease.lease_id, tool=tool,
                arguments=supplied, before_dispatch=validate_dispatch,
            )

    def _lease_oss_effect_scope(self, lease, runtime, binding):
        if not any(tool in lease.allowed_tools for tool in _MANAGED_OSS_TOOLS):
            return None
        return self._oss_effect_scope(
            self._current_project_route(runtime, binding.project), binding,
            agent_id=lease.agent_id, profile=lease.profile, working_subpath=lease.working_subpath,
        )

    def run_managed_oss_effect(self, lease, runtime, name, arguments):
        unavailable = WorkerBeeGatewayError(
            "WORKERBEE_EDGE_TOOL_UNAVAILABLE", "This managed OSS effect is unavailable for the current lease.",
        )
        with self._lease_lock:
            current, binding = self.current_binding(lease.lease_id, reconcile_metadata=False)
            if current != lease or name not in self._profile_surface(lease, [name]).effective_tools:
                raise unavailable
            scope = self._lease_oss_effect_scope(lease, runtime, binding)
            if scope is None or name not in lease.allowed_tools:
                raise unavailable
            supplied = dict(arguments or {})
            for key, value in (("project", scope.project), ("namespace", scope.project), ("cwd", scope.cwd)):
                if key in supplied:
                    if supplied[key] != value or (key == "namespace" and name != EXEC) or (
                        key == "cwd" and name != SESSION_START
                    ):
                        raise WorkerBeeGatewayError(
                            "WORKERBEE_PROJECT_SCOPE_MISMATCH", "Managed OSS effect is outside the lease scope.",
                        )
                    del supplied[key]
            try:
                if name == SESSION_START:
                    if supplied.pop("open_dashboard", False) is not False or supplied.keys() - {"goal"}:
                        raise ValueError
                    call = OssSessionStart(goal=supplied.get("goal", "Agent PBX managed session"))
                else:
                    if supplied.keys() != {"app", "command"}:
                        raise ValueError
                    call = OssExec(app=supplied["app"], command=supplied["command"])
            except (TypeError, ValueError):
                raise WorkerBeeGatewayError(
                    "WORKERBEE_EDGE_ARGUMENT_INVALID", "Managed OSS effect received unsupported arguments.",
                ) from None

            def validate_dispatch():
                self.require_scope(lease.agent_id, lease.workspace_binding_id)
                if (
                    self.load(lease.lease_id) != lease
                    or self.workspace_service.load(binding.binding_id) != binding
                    or (lease.expires_at is not None and self.clock() >= lease.expires_at)
                    or self._lease_oss_effect_scope(lease, runtime, binding) != scope
                ):
                    raise unavailable
                self._validate_current_path_policy(lease, binding)
                self.runtime_registry.cutover.authorize_oss_effect(scope, lease.lease_id)

            return self.workspace_service.edge.oss_effect(
                runtime, scope=scope, call=call, lease_id=lease.lease_id, before_dispatch=validate_dispatch,
            )

    def read_managed_tool(
        self, lease: WorkerBeeGatewayLease, runtime: WorkerBeeRuntimeSelection,
        operation: ReadOperation, *, project: str | None = None,
    ) -> EdgeReadResult:
        workspace = self.workspace_service
        if not isinstance(workspace, ManagedEdgeWorkspaceService):
            raise WorkerBeeGatewayError("WORKERBEE_EDGE_OPERATION_UNSUPPORTED", "Managed edge is not selected.")
        with self._lease_lock:
            current, binding = self.current_binding(lease.lease_id, reconcile_metadata=False)
            if current != lease:
                raise WorkerBeeGatewayError("WORKERBEE_CUTOVER_PIN_MISMATCH", "Lease changed before read dispatch.")
            if project is not None and project != lease.project:
                raise WorkerBeeGatewayError("WORKERBEE_PROJECT_SCOPE_MISMATCH", "Lease project differs.")

            def validate_dispatch():
                self.require_scope(lease.agent_id, lease.workspace_binding_id)
                self._require_project_lease(lease, runtime)
                if lease.expires_at is not None and self.clock() >= lease.expires_at:
                    raise WorkerBeeCutoverError("WORKERBEE_GATEWAY_LEASE_EXPIRED", "WorkerBee gateway lease expired.")
                self._validate_current_path_policy(lease, binding)
                if scope is not None and self._lease_oss_effect_scope(lease, runtime, binding) != scope:
                    raise WorkerBeeGatewayError(
                        "WORKERBEE_EDGE_TOOL_UNAVAILABLE", "Managed OSS catalog scope changed before dispatch.",
                    )

            scope = self._lease_oss_effect_scope(lease, runtime, binding) if operation == "catalog" else None
            options = {"oss_scope": scope} if scope is not None else {}
            return workspace.edge.read(
                runtime, operation=operation, project=project, lease_id=lease.lease_id,
                binding_id=lease.workspace_binding_id, before_dispatch=validate_dispatch, **options,
            )

    def _profile_surface(
        self,
        lease: WorkerBeeGatewayLease,
        backend_tools: tuple[str, ...] | list[str],
    ):
        surface = resolve_workerbee_tool_surface(
            lease.profile,
            backend_tools,
            backend=lease.backend,
        )
        if tuple(surface.requested_families) != tuple(lease.capability_families):
            raise WorkerBeeGatewayError(
                "WORKERBEE_CAPABILITY_FAMILY_DRIFT",
                "Gateway lease capability families drifted from the reviewed profile registry.",
            )
        if tuple(surface.requested_tools) != tuple(lease.requested_tools):
            raise WorkerBeeGatewayError(
                "WORKERBEE_TOOL_REGISTRY_DRIFT",
                "Gateway lease tool registry drifted from the reviewed profile registry.",
            )
        return surface

    def resolve_tool_surface(
        self, lease: WorkerBeeGatewayLease, backend_tools: tuple[str, ...] | list[str],
    ) -> tuple[str, ...]:
        surface = self._profile_surface(lease, backend_tools)
        if not surface.compatible:
            detail = surface.public_dict()
            raise WorkerBeeGatewayError(
                "WORKERBEE_TOOL_SURFACE_INCOMPATIBLE",
                (
                    "Selected WorkerBee backend tool surface is incompatible: "
                    f"missing={detail['missing_tools']}; "
                    f"high_risk_allowed={sorted(set(detail['effective_tools']) & set(detail['denied_high_risk_tools']))}."
                ),
                str(detail["remediation"]),
            )
        return tuple(surface.effective_tools)

    @_gated("workspace_transition")
    def transition_workspace(
        self,
        lease: WorkerBeeGatewayLease,
        arguments: Mapping[str, Any] | None,
        *,
        controller_approved: bool = False,
        requested_by: str | None = None,
        transition_id: str | None = None,
    ) -> tuple[WorkerBeeGatewayLease, WorkerBeeWorkspaceBinding, bool]:
        """Move one lease to an allowed Git checkout without changing its identity."""

        current = self.load(lease.lease_id)
        runtime, binding = self._refresh_context(current, allow_policy_drift=True)
        if self.workspace_policy is None:
            return self.refresh_workspace(current)
        supplied = dict(arguments or {})
        try:
            target = self.workspace_policy.resolve_target(
                agent_id=current.agent_id,
                binding=binding,
                candidate_cwd=str(supplied.get("cwd") or "").strip() or None,
                requested_project=str(supplied.get("project") or "").strip() or None,
                current_working_subpath=current.working_subpath,
                allow_disabled=controller_approved,
            )
        except WorkerBeeWorkspacePolicyError as exc:
            raise WorkerBeeGatewayError(exc.code, exc.message, exc.remediation) from exc
        if not target.requires_transition:
            return self.refresh_workspace(current)
        if self.target_scope is not None:
            self.target_scope(current.agent_id, target.runtime_project, str(target.source_root))

        transition: dict[str, Any] | None = None
        if transition_id:
            transition = self.workspace_policy.get_transition(transition_id)
            if (
                transition is None
                or transition.get("agent_id") != current.agent_id
                or transition.get("lease_id") != current.lease_id
            ):
                raise WorkerBeeGatewayError(
                    "WORKERBEE_WORKSPACE_TRANSITION_NOT_FOUND",
                    "Workspace transition does not belong to this session lease.",
                )
        if target.request_mode == WORKERBEE_WORKSPACE_REQUEST_APPROVAL and not controller_approved:
            transition = transition or self.workspace_policy.find_open_transition(
                agent_id=current.agent_id,
                lease_id=current.lease_id,
                target=target,
            )
            if transition is None:
                transition = self.workspace_policy.create_transition(
                    agent_id=current.agent_id,
                    lease_id=current.lease_id,
                    from_binding_id=current.workspace_binding_id,
                    target=target,
                    status="pending",
                    requested_by=requested_by or current.agent_id,
                    reason=str(supplied.get("reason") or "").strip() or None,
                    metadata=self._transition_metadata(current),
                )
                raise WorkerBeeGatewayError(
                    "WORKERBEE_WORKSPACE_APPROVAL_REQUIRED",
                    "WorkerBee workspace transition requires controller approval.",
                    f"Approve transition {transition['transition_id']} in the WorkerBee tab, then retry.",
                )
            if transition.get("status") != "approved":
                raise WorkerBeeGatewayError(
                    "WORKERBEE_WORKSPACE_APPROVAL_REQUIRED",
                    "WorkerBee workspace transition is awaiting controller approval.",
                    f"Approve transition {transition['transition_id']} in the WorkerBee tab, then retry.",
                )
        elif transition is None:
            transition = self.workspace_policy.create_transition(
                agent_id=current.agent_id,
                lease_id=current.lease_id,
                from_binding_id=current.workspace_binding_id,
                target=target,
                status="approved",
                requested_by=requested_by or current.agent_id,
                approved_by=(requested_by or "policy:auto"),
                reason=str(supplied.get("reason") or "").strip() or None,
                metadata=self._transition_metadata(current),
            )
        elif transition.get("status") == "pending" and controller_approved:
            transition = self.workspace_policy.approve_transition(
                str(transition["transition_id"]), requested_by or "controller"
            )

        try:
            include_paths = self._target_include_paths(current, target)
            path_policy = self.workspace_policy.resolve_path_domain(
                agent_id=current.agent_id,
                source_root=target.source_root,
            )
            next_binding = self.workspace_service.prepare(
                runtime=runtime,
                project=target.runtime_project,
                source_root=target.source_root,
                include_paths=include_paths,
                allowed_host_root=path_policy.allowed_host_root,
                workspace_policy_digest=path_policy.policy_digest,
            )
            self.workspace_service.verify_runtime(next_binding, runtime)
        except (WorkerBeeWorkspaceError, WorkerBeeGatewayError) as exc:
            self.workspace_policy.update_transition(
                str(transition["transition_id"]),
                status="failed",
                reason=str(getattr(exc, "message", exc)),
            )
            if isinstance(exc, WorkerBeeGatewayError):
                raise
            raise WorkerBeeGatewayError(exc.code, exc.message, exc.remediation) from exc
        updated = WorkerBeeGatewayLease(
            **{
                **asdict(current),
                "workspace_binding_id": next_binding.binding_id,
                "path_domain_receipt_sha256": (
                    next_binding.path_domain.receipt_sha256
                ),
                "project": target.runtime_project,
                "source_project": target.base_project,
                "working_subpath": target.working_subpath,
                "scenario_label": target.scenario_label,
            }
        )
        lease_path = self._lease_path(current.lease_id)
        _atomic_private_json(lease_path, updated.private_dict())
        try:
            if self.binding_refreshed is not None:
                self.binding_refreshed(current, updated, next_binding)
        except Exception as exc:  # noqa: BLE001
            _atomic_private_json(lease_path, current.private_dict())
            self.workspace_policy.update_transition(
                str(transition["transition_id"]),
                status="failed",
                reason="Agent PBX mapping reconciliation failed",
            )
            raise WorkerBeeGatewayError(
                "WORKERBEE_WORKSPACE_TRANSITION_RECONCILE_FAILED",
                "WorkerBee workspace changed but Agent PBX could not reconcile its session mapping.",
                "The prior lease binding was restored; review daemon events before retrying.",
            ) from exc
        self.workspace_policy.update_transition(
            str(transition["transition_id"]),
            status="applied",
            to_binding_id=next_binding.binding_id,
        )
        return updated, next_binding, True

    @_gated("workspace_transition")
    def apply_transition(
        self,
        transition_id: str,
        *,
        approved_by: str,
    ) -> tuple[WorkerBeeGatewayLease, WorkerBeeWorkspaceBinding, bool]:
        if self.workspace_policy is None:
            raise WorkerBeeGatewayError(
                "WORKERBEE_WORKSPACE_POLICY_UNAVAILABLE",
                "WorkerBee workspace policy service is unavailable.",
            )
        transition = self.workspace_policy.get_transition(transition_id)
        if transition is None:
            raise WorkerBeeGatewayError(
                "WORKERBEE_WORKSPACE_TRANSITION_NOT_FOUND",
                "Workspace transition was not found.",
            )
        if transition.get("status") not in {"pending", "approved"}:
            raise WorkerBeeGatewayError(
                "WORKERBEE_WORKSPACE_TRANSITION_NOT_PENDING",
                "Only a pending or approved workspace transition can be applied.",
            )
        if transition["status"] == "pending":
            transition = self.workspace_policy.approve_transition(
                transition_id, approved_by
            )
        target_args = {
            "cwd": str(
                Path(str(transition["source_root"]))
                / str(transition["working_subpath"])
            ),
            "project": transition.get("scenario_label")
            or transition["runtime_project"],
        }
        return self.transition_workspace(
            self.load(str(transition["lease_id"])),
            target_args,
            controller_approved=True,
            requested_by=approved_by,
            transition_id=transition_id,
        )

    @_gated("workspace_revert")
    def revert_transition(
        self,
        transition_id: str,
        *,
        reverted_by: str,
    ) -> tuple[WorkerBeeGatewayLease, WorkerBeeWorkspaceBinding]:
        if self.workspace_policy is None:
            raise WorkerBeeGatewayError(
                "WORKERBEE_WORKSPACE_POLICY_UNAVAILABLE",
                "WorkerBee workspace policy service is unavailable.",
            )
        transition = self.workspace_policy.get_transition(transition_id)
        if transition is None or transition.get("status") != "applied":
            raise WorkerBeeGatewayError(
                "WORKERBEE_WORKSPACE_TRANSITION_NOT_APPLIED",
                "Only the current applied workspace transition can be reverted.",
            )
        current = self.load(str(transition["lease_id"]))
        if current.workspace_binding_id != transition.get("to_binding_id"):
            raise WorkerBeeGatewayError(
                "WORKERBEE_WORKSPACE_REVERT_STALE",
                "A newer workspace binding is active on this lease.",
                "Revert the newest applicable transition instead.",
            )
        runtime, _binding = self._refresh_context(current)
        previous = self.workspace_service.load(str(transition["from_binding_id"]))
        self.require_scope(current.agent_id, previous.binding_id)
        metadata = transition.get("metadata") if isinstance(transition.get("metadata"), dict) else {}
        if self.target_scope is not None:
            self.target_scope(
                current.agent_id, str(metadata.get("from_project") or previous.project), previous.source_root,
            )
        try:
            self.workspace_service.verify_runtime(previous, runtime)
            self._validate_current_path_policy(current, previous)
            # Re-apply current policy and administrator ceilings before restoring.
            self.workspace_policy.resolve_target(
                agent_id=current.agent_id,
                binding=self.workspace_service.load(current.workspace_binding_id),
                candidate_cwd=previous.source_root,
                requested_project=None,
                current_working_subpath=current.working_subpath,
                allow_disabled=True,
            )
        except (WorkerBeeWorkspaceError, WorkerBeeWorkspacePolicyError) as exc:
            raise WorkerBeeGatewayError(
                str(getattr(exc, "code", "WORKERBEE_WORKSPACE_REVERT_DENIED")),
                str(getattr(exc, "message", exc)),
                str(getattr(exc, "remediation", "")),
            ) from exc
        updated = WorkerBeeGatewayLease(
            **{
                **asdict(current),
                "workspace_binding_id": previous.binding_id,
                "path_domain_receipt_sha256": (
                    previous.path_domain.receipt_sha256
                ),
                "project": str(metadata.get("from_project") or previous.project),
                "source_project": str(
                    metadata.get("from_source_project") or previous.project
                ),
                "working_subpath": str(
                    metadata.get("from_working_subpath") or "."
                ),
                "scenario_label": metadata.get("from_scenario_label"),
            }
        )
        lease_path = self._lease_path(current.lease_id)
        _atomic_private_json(lease_path, updated.private_dict())
        try:
            if self.binding_refreshed is not None:
                self.binding_refreshed(current, updated, previous)
        except Exception as exc:  # noqa: BLE001
            _atomic_private_json(lease_path, current.private_dict())
            raise WorkerBeeGatewayError(
                "WORKERBEE_WORKSPACE_REVERT_RECONCILE_FAILED",
                "The prior binding was restored but Agent PBX mapping reconciliation failed.",
                "The newer lease binding remains active.",
            ) from exc
        self.workspace_policy.update_transition(
            transition_id,
            status="reverted",
            reason=f"Reverted by {reverted_by}",
        )
        return updated, previous

    @_gated("workspace_refresh")
    def refresh_workspace(
        self,
        lease: WorkerBeeGatewayLease,
    ) -> tuple[WorkerBeeGatewayLease, WorkerBeeWorkspaceBinding, bool]:
        """Refresh a local-deploy snapshot without replacing its session lease."""

        current = self.load(lease.lease_id)
        runtime, binding = self._refresh_context(current)
        if (
            current.profile
            not in {WORKERBEE_PROFILE_LOCAL_DEPLOY, WORKERBEE_PROFILE_TRUSTED_WORKBENCH}
            or binding.source_mode == WORKERBEE_SOURCE_TRUSTED_DIRECT_BIND
            or binding.workspace_strategy == WORKERBEE_WORKSPACE_DIRECT_HOST
        ):
            return current, binding, False
        include_paths = self._workspace_include_paths(current, binding)
        expected_binding_id = self.workspace_service.expected_binding_id(
            runtime=runtime,
            project=binding.project,
            source_root=binding.source_root,
            include_paths=include_paths,
            source_mode=binding.source_mode,
            source_mode_version=binding.source_mode_version,
        )
        if expected_binding_id == binding.binding_id:
            return current, binding, False
        try:
            path_policy = self._path_policy(current, binding.source_root)
            refreshed_binding = self.workspace_service.prepare(
                runtime=runtime,
                project=binding.project,
                source_root=binding.source_root,
                include_paths=include_paths,
                source_mode=binding.source_mode,
                allowed_host_root=path_policy[0],
                workspace_policy_digest=path_policy[1],
            )
            self.workspace_service.verify_runtime(refreshed_binding, runtime)
            verified_binding_id = self.workspace_service.expected_binding_id(
                runtime=runtime,
                project=binding.project,
                source_root=binding.source_root,
                include_paths=include_paths,
                source_mode=binding.source_mode,
                source_mode_version=binding.source_mode_version,
            )
        except WorkerBeeWorkspaceError as exc:
            raise WorkerBeeGatewayError(exc.code, exc.message, exc.remediation) from exc
        if (
            refreshed_binding.binding_id != expected_binding_id
            or refreshed_binding.binding_id != verified_binding_id
            or refreshed_binding.project != current.project
            or refreshed_binding.source_root != binding.source_root
        ):
            raise WorkerBeeGatewayError(
                "WORKERBEE_WORKSPACE_REFRESH_INVALID",
                "WorkerBee workspace refresh returned different session scope.",
                "Retain the current binding and review the materializer receipt.",
            )
        refreshed_lease = WorkerBeeGatewayLease(
            **{
                **asdict(current),
                "workspace_binding_id": refreshed_binding.binding_id,
                "path_domain_receipt_sha256": (
                    refreshed_binding.path_domain.receipt_sha256
                ),
            }
        )
        lease_path = self._lease_path(current.lease_id)
        _atomic_private_json(lease_path, refreshed_lease.private_dict())
        try:
            if self.binding_refreshed is not None:
                self.binding_refreshed(current, refreshed_lease, refreshed_binding)
        except Exception as exc:  # noqa: BLE001 - preserve the known-good lease
            _atomic_private_json(lease_path, current.private_dict())
            raise WorkerBeeGatewayError(
                "WORKERBEE_WORKSPACE_REFRESH_RECONCILE_FAILED",
                "WorkerBee workspace refreshed but Agent PBX could not reconcile its session mapping.",
                "The prior lease binding was restored; review daemon events before retrying.",
            ) from exc
        return refreshed_lease, refreshed_binding, True

    def _require_current_native_binding(
        self, runtime: WorkerBeeRuntimeSelection, binding: WorkerBeeWorkspaceBinding,
    ) -> None:
        try:
            expected = self.workspace_service.expected_binding_id(
                runtime=runtime,
                project=binding.project,
                source_root=binding.source_root,
                source_mode=binding.source_mode,
                source_mode_version=binding.source_mode_version,
            )
        except WorkerBeeWorkspaceError as exc:
            raise WorkerBeeCutoverError(exc.code, exc.message) from exc
        if expected != binding.binding_id:
            raise WorkerBeeCutoverError(
                "WORKERBEE_WORKSPACE_REFRESH_REQUIRED",
                "The checkout changed after binding. Rebind WorkerBee after staging the intended workspace inputs.",
            )

    def require_current_workspace(self, lease: WorkerBeeGatewayLease) -> None:
        """Reject appliance mutations when the host checkout changed after binding."""

        current = self.load(lease.lease_id)
        runtime, binding = self._refresh_context(current)
        if (
            current.profile
            not in {WORKERBEE_PROFILE_LOCAL_DEPLOY, WORKERBEE_PROFILE_TRUSTED_WORKBENCH}
            or binding.source_mode == WORKERBEE_SOURCE_TRUSTED_DIRECT_BIND
            or binding.workspace_strategy == WORKERBEE_WORKSPACE_DIRECT_HOST
        ):
            return
        include_paths = self._workspace_include_paths(current, binding)
        try:
            expected_binding_id = self.workspace_service.expected_binding_id(
                runtime=runtime,
                project=binding.project,
                source_root=binding.source_root,
                include_paths=include_paths,
                source_mode=binding.source_mode,
                source_mode_version=binding.source_mode_version,
            )
        except WorkerBeeWorkspaceError as exc:
            raise WorkerBeeGatewayError(exc.code, exc.message, exc.remediation) from exc
        if expected_binding_id != binding.binding_id:
            raise WorkerBeeGatewayError(
                "WORKERBEE_WORKSPACE_REFRESH_REQUIRED",
                "The host checkout changed after this WorkerBee workspace snapshot was bound.",
                (
                    "Call workerbee_v1_session_start again to refresh the same session "
                    "lease before running a mutating WorkerBee tool."
                ),
            )

    def _current_project_route(
        self, runtime: WorkerBeeRuntimeSelection, runtime_project: str,
    ) -> WorkerBeeProjectRoute | None:
        if self.project_route is None:
            return None
        route = self.project_route()
        if (
            route is None or route.project_id != self.project_id
            or route.runtime != runtime or route.runtime_project != runtime_project
        ):
            raise WorkerBeeGatewayError(
                "WORKERBEE_PROJECT_ROUTE_UNAVAILABLE",
                "The admitted runtime and workspace differ from the committed project route.",
            )
        return route

    def _require_project_lease(
        self, lease: WorkerBeeGatewayLease, runtime: WorkerBeeRuntimeSelection,
    ) -> None:
        route = self._current_project_route(runtime, lease.project)
        expected = (str(route.project_id), route.revision) if route else (None, None)
        if (lease.project_id, lease.route_revision) != expected:
            raise WorkerBeeGatewayError(
                "WORKERBEE_PROJECT_ROUTE_REBIND_REQUIRED",
                "The WorkerBee project route changed. Review the project and issue a new binding.",
            )

    def _refresh_context(
        self,
        lease: WorkerBeeGatewayLease,
        *,
        allow_policy_drift: bool = False,
        reconcile_metadata: bool = True,
    ) -> tuple[WorkerBeeRuntimeSelection, WorkerBeeWorkspaceBinding]:
        self.require_scope(lease.agent_id, lease.workspace_binding_id)
        runtime = self.runtime_registry.selected()
        if runtime is None:
            raise WorkerBeeGatewayError(
                "WORKERBEE_RUNTIME_UNSELECTED",
                "No verified WorkerBee runtime is selected.",
            )
        self._require_project_lease(lease, runtime)
        if (
            lease.backend != runtime.backend
            or lease.backend_instance_id != runtime.instance_id
            or lease.backend_generation != runtime.generation
            or lease.backend_fingerprint != runtime.fingerprint
        ):
            raise WorkerBeeGatewayError(
                "WORKERBEE_BACKEND_REBIND_REQUIRED",
                "The selected WorkerBee backend no longer matches this session lease.",
                "Restart or resume the session through Agent PBX after reviewing the backend change.",
            )
        binding = self.workspace_service.load(lease.workspace_binding_id)
        try:
            self.workspace_service.verify_runtime(binding, runtime)
        except WorkerBeeWorkspaceError as exc:
            raise WorkerBeeGatewayError(exc.code, exc.message, exc.remediation) from exc
        if binding.project != lease.project:
            raise WorkerBeeGatewayError(
                "WORKERBEE_PROJECT_SCOPE_MISMATCH",
                "WorkerBee lease and workspace binding target different projects.",
            )
        self._validate_binding_scope(lease, binding)
        self._validate_caller_admission(lease, runtime, binding)
        if not allow_policy_drift:
            self._validate_current_path_policy(lease, binding)
        if reconcile_metadata:
            self._notify_binding_validated(lease, binding)
        return runtime, binding

    def _validate_current_path_policy(
        self,
        lease: WorkerBeeGatewayLease,
        binding: WorkerBeeWorkspaceBinding,
    ) -> None:
        if self.workspace_policy is None:
            return
        try:
            current = self.workspace_policy.resolve_path_domain(
                agent_id=lease.agent_id,
                source_root=binding.source_root,
            )
        except WorkerBeeWorkspacePolicyError as exc:
            raise WorkerBeeGatewayError(exc.code, exc.message, exc.remediation) from exc
        if (
            binding.path_domain.workspace_policy_digest != current.policy_digest
            or binding.path_domain.allowed_host_root != current.allowed_host_root
        ):
            raise WorkerBeeGatewayError(
                "WORKERBEE_WORKSPACE_POLICY_DIGEST_DRIFT",
                "WorkerBee workspace binding no longer matches effective root policy.",
                "Prepare or transition to a fresh binding under the current policy.",
            )

    @staticmethod
    def _validate_binding_scope(
        lease: WorkerBeeGatewayLease,
        binding: WorkerBeeWorkspaceBinding,
    ) -> None:
        if binding.source_mode != lease.source_mode:
            raise WorkerBeeGatewayError(
                "WORKERBEE_SOURCE_MODE_DRIFT",
                "Gateway lease and workspace binding source modes differ.",
            )
        if (
            lease.path_domain_receipt_sha256
            != binding.path_domain.receipt_sha256
        ):
            raise WorkerBeeGatewayError(
                "WORKERBEE_PATH_DOMAIN_RECEIPT_DRIFT",
                "Gateway lease and workspace path-domain receipts differ.",
                "Issue a fresh reviewed lease for the current workspace binding.",
            )

    def _notify_binding_validated(
        self,
        lease: WorkerBeeGatewayLease,
        binding: WorkerBeeWorkspaceBinding,
    ) -> None:
        if self.binding_validated is None:
            return
        try:
            self.binding_validated(lease, binding)
        except WorkerBeeGatewayError:
            raise
        except Exception as exc:  # noqa: BLE001 - fail closed at controller boundary
            raise WorkerBeeGatewayError(
                "WORKERBEE_BINDING_RECONCILE_FAILED",
                "The active WorkerBee lease could not reconcile durable Agent metadata.",
                "Review lease and entity generation evidence before retrying.",
            ) from exc

    def _workspace_include_paths(
        self,
        lease: WorkerBeeGatewayLease,
        binding: WorkerBeeWorkspaceBinding,
    ) -> tuple[str, ...]:
        if self.snapshot_policy is not None:
            try:
                return self.snapshot_policy.resolve_include_paths(
                    agent_id=lease.agent_id,
                    source_root=binding.source_root,
                    backend=lease.backend,
                )
            except WorkerBeeSnapshotPolicyError as exc:
                raise WorkerBeeGatewayError(
                    exc.code, exc.message, exc.remediation
                ) from exc
        try:
            return configured_workerbee_workspace_include_paths(
                agent_id=lease.agent_id,
                source_root=binding.source_root,
            )
        except WorkerBeeWorkspaceIncludePolicyError as exc:
            raise WorkerBeeGatewayError(
                "WORKERBEE_WORKSPACE_INCLUDE_INVALID",
                f"WorkerBee workspace include policy {exc}.",
                "Correct the host-owned include policy before refreshing this session.",
            ) from exc

    def _path_policy(
        self,
        lease: WorkerBeeGatewayLease,
        source_root: str,
    ) -> tuple[str, str]:
        if self.workspace_policy is None:
            return source_root, self.workspace_service._canonical_sha256(
                {
                    "api_version": "agent-pbx.workerbee-workspace-root-policy/v1",
                    "allowed_host_root": source_root,
                }
            )
        try:
            policy = self.workspace_policy.resolve_path_domain(
                agent_id=lease.agent_id,
                source_root=source_root,
            )
        except WorkerBeeWorkspacePolicyError as exc:
            raise WorkerBeeGatewayError(exc.code, exc.message, exc.remediation) from exc
        return policy.allowed_host_root, policy.policy_digest

    def _target_include_paths(
        self,
        lease: WorkerBeeGatewayLease,
        target: WorkerBeeWorkspaceTarget,
    ) -> tuple[str, ...]:
        if self.snapshot_policy is not None:
            try:
                return self.snapshot_policy.resolve_include_paths(
                    agent_id=lease.agent_id,
                    source_root=target.source_root,
                    backend=lease.backend,
                )
            except WorkerBeeSnapshotPolicyError as exc:
                raise WorkerBeeGatewayError(
                    exc.code, exc.message, exc.remediation
                ) from exc
        try:
            return configured_workerbee_workspace_include_paths(
                agent_id=lease.agent_id,
                source_root=target.source_root,
            )
        except WorkerBeeWorkspaceIncludePolicyError as exc:
            raise WorkerBeeGatewayError(
                "WORKERBEE_WORKSPACE_INCLUDE_INVALID",
                f"WorkerBee workspace include policy {exc}.",
                "Correct the host-owned include policy for the requested checkout.",
            ) from exc

    @staticmethod
    def _transition_metadata(lease: WorkerBeeGatewayLease) -> dict[str, Any]:
        return {
            "from_project": lease.project,
            "from_source_project": lease.source_project,
            "from_working_subpath": lease.working_subpath,
            "from_scenario_label": lease.scenario_label,
        }

    @asynccontextmanager
    async def mutation(
        self, lease: WorkerBeeGatewayLease, tool_name: str, *, native: bool = False,
    ) -> AsyncIterator[None]:
        mutating = native or tool_name in WORKERBEE_MUTATING_TOOLS
        if mutating:
            with self._mutation_lock:
                self._active_mutations[lease.lease_id] = (
                    self._active_mutations.get(lease.lease_id, 0) + 1
                )
        try:
            yield
        finally:
            if mutating:
                with self._mutation_lock:
                    remaining = self._active_mutations.get(lease.lease_id, 0) - 1
                    if remaining > 0:
                        self._active_mutations[lease.lease_id] = remaining
                    else:
                        self._active_mutations.pop(lease.lease_id, None)

    def _lease_path(self, lease_id: str) -> Path:
        if not _LEASE_ID.fullmatch(str(lease_id or "")):
            raise WorkerBeeGatewayError(
                "WORKERBEE_GATEWAY_LEASE_ID_INVALID",
                "WorkerBee gateway lease ID is invalid.",
            )
        return self.state_root / "leases" / f"{lease_id}.json"

    @staticmethod
    def _identity(value: str, label: str) -> str:
        selected = str(value or "").strip()
        if not selected or len(selected) > 255:
            raise WorkerBeeGatewayError(
                "WORKERBEE_GATEWAY_IDENTITY_INVALID",
                f"WorkerBee gateway {label} is missing or invalid.",
            )
        return selected


class WorkerBeeGatewayProxy:
    def __init__(self, service: WorkerBeeGatewayService) -> None:
        self.service = service
        self._lease_locks: dict[str, asyncio.Lock] = {}

    @asynccontextmanager
    async def _pin(self, lease: WorkerBeeGatewayLease, kind: str):
        await wait_workerbee_thread(self.service.require_scope, lease.agent_id, lease.workspace_binding_id)
        registry = self.service.runtime_registry
        with registry.admission(
            kind, lease_id=lease.lease_id, binding_id=lease.workspace_binding_id
        ) as ticket:
            current, _binding = await wait_workerbee_thread(
                self.service.current_binding, lease.lease_id,
            )
            if current != lease:
                raise WorkerBeeGatewayError(
                    "WORKERBEE_CUTOVER_PIN_MISMATCH", "Lease or workspace changed before dispatch"
                )
            runtime = registry.selected()
            if runtime is None:
                raise WorkerBeeGatewayError(
                    "WORKERBEE_RUNTIME_UNSELECTED", "No WorkerBee runtime is selected."
                )
            if ticket is not None:
                registry.cutover.pin_workspace(
                    current.lease_id, current.workspace_binding_id, current.path_domain_receipt_sha256,
                )
            yield current, runtime, ticket

    def _managed_catalog(self, lease: WorkerBeeGatewayLease, tools: list[str]) -> tuple[str, ...]:
        # An old lease cannot gain permissions from a newly capable peer.
        surface = self.service._profile_surface(lease, tools)
        return tuple(
            tool for tool in (*_MANAGED_READ_TOOLS, *_MANAGED_OSS_TOOLS)
            if tool in lease.allowed_tools and tool in surface.effective_tools
        )

    async def _managed_read(self, lease, runtime, operation, *, project=None):
        try:
            return await wait_workerbee_thread(
                self.service.read_managed_tool, lease, runtime, operation, project=project,
            )
        except WorkerBeeCutoverError as exc:
            raise WorkerBeeGatewayError(exc.code, str(exc)) from None

    async def _managed_call(self, current, runtime, name, arguments):
        supplied = dict(arguments or {})
        if name in _MANAGED_OSS_TOOLS:
            if name not in current.allowed_tools:
                raise WorkerBeeGatewayError(
                    "WORKERBEE_EDGE_TOOL_UNAVAILABLE", "This managed OSS effect is unavailable for the current lease.",
                )
            try:
                async with self.service.mutation(current, name):
                    result = await wait_workerbee_thread(
                        self.service.run_managed_oss_effect, current, runtime, name, supplied,
                    )
            except WorkerBeeCutoverError as exc:
                raise WorkerBeeGatewayError(exc.code, str(exc)) from None
            if result.outcome != "completed":
                raise WorkerBeeGatewayError(
                    "WORKERBEE_EDGE_EFFECT_REFUSED", "The managed OSS peer refused before dispatch.",
                )
            data = result.result.model_dump(exclude={"tool", "retirement_sha256"})
            data["project"] = current.project
            if name == SESSION_START:
                data.update(cwd=result.scope.cwd, source_mode=WORKERBEE_SOURCE_NATIVE_DIRECT)
            else:
                data.update(namespace=current.project, app=supplied["app"])
                if result.result.returncode:
                    return types.CallToolResult(content=[], isError=True, structuredContent={
                        "ok": False, "data": data,
                        "error": {"code": "EXEC_COMMAND_FAILED", "retryable": False},
                    })
            return types.CallToolResult(content=[], structuredContent={"ok": True, "data": data})
        if name not in _MANAGED_READ_TOOLS or name not in current.allowed_tools:
            raise WorkerBeeGatewayError(
                "WORKERBEE_EDGE_TOOL_UNAVAILABLE", "This tool is outside the reviewed managed read surface.",
            )
        project = None
        if name == PROJECT_STATUS:
            if "project" in supplied and supplied["project"] != current.project:
                raise WorkerBeeGatewayError(
                    "WORKERBEE_PROJECT_SCOPE_MISMATCH", "Managed WorkerBee status is limited to the lease project.",
                )
            project = current.project
            supplied.pop("project", None)
        if supplied:
            raise WorkerBeeGatewayError(
                "WORKERBEE_EDGE_ARGUMENT_INVALID", "Managed WorkerBee read received unsupported arguments.",
            )
        # Check stored profile integrity before dispatch, not only when projecting results.
        allowed = self._managed_catalog(current, [CAPABILITIES, PROJECT_STATUS])
        if name not in allowed:
            raise WorkerBeeGatewayError(
                "WORKERBEE_EDGE_TOOL_UNAVAILABLE", "This tool is unavailable under the current WorkerBee profile.",
            )
        operation = "catalog" if name == CAPABILITIES and any(
            tool in current.allowed_tools for tool in _MANAGED_OSS_TOOLS
        ) else name
        result = await self._managed_read(current, runtime, operation, project=project)
        effective = self._managed_catalog(current, [*result.tools, *result.oss_effects])
        if name not in effective:
            raise WorkerBeeGatewayError(
                "WORKERBEE_EDGE_TOOL_UNAVAILABLE", "The verified peer does not advertise this read tool.",
            )
        if name == CAPABILITIES:
            data = {
                "mcp_tools": list(effective),
                "surface": "managed-edge-scoped-oss" if any(tool in effective for tool in _MANAGED_OSS_TOOLS)
                else "managed-edge-read-only",
                "access_profile": current.profile,
                "profile_complete": set(current.requested_tools).issubset(effective),
            }
        else:
            assert result.status is not None
            data = result.status.model_dump()
        return types.CallToolResult(content=[], structuredContent={"ok": True, "data": data})

    @staticmethod
    def _managed_tool_schema(name, project):
        properties = {"project": {"type": "string", "enum": [project]}}
        required = []
        if name == SESSION_START:
            properties.update(goal={"type": "string", "maxLength": 512})
        elif name == EXEC:
            schema = OssExec.model_json_schema()["properties"]
            properties.update(
                app=schema["app"],
                command=schema["command"],
                namespace={"type": "string", "enum": [project]},
            )
            required = ["app", "command"]
        elif name != PROJECT_STATUS:
            properties = {}
        return {"type": "object", "properties": properties, "additionalProperties": False,
                **({"required": required} if required else {})}

    async def _native_catalog(self, current, runtime, catalog: list[types.Tool]) -> list[types.Tool]:
        allowed = self.service.native_allowed_tools(current, runtime)
        projected = [item for item in catalog if item.name in allowed]
        if not any(self.service.uses_typed_native_tool(runtime, item.name) for item in projected):
            return projected
        observed = await self._managed_read(current, runtime, "catalog")
        typed = {*observed.tools, *observed.oss_effects}
        result = []
        for item in projected:
            if not self.service.uses_typed_native_tool(runtime, item.name):
                result.append(item)
            elif item.name in typed:
                result.append(types.Tool(
                    name=item.name, description=item.description,
                    inputSchema=self._managed_tool_schema(item.name, current.project),
                ))
        return result

    async def list_tools(self, lease: WorkerBeeGatewayLease) -> list[types.Tool]:
        lock = self._lease_locks.setdefault(lease.lease_id, asyncio.Lock())
        async with lock:
            async with self._pin(lease, "gateway_catalog") as (current, runtime, ticket):
                workspace = self.service.workspace_service
                if isinstance(workspace, ManagedEdgeWorkspaceService):
                    if self.service.native_mode(runtime) != "off":
                        discovery = await wait_workerbee_thread(self.service.native_project_tools, current, runtime)
                        return await self._native_catalog(current, runtime, discovery.catalog or [])
                    self.service._profile_surface(current, [CAPABILITIES, PROJECT_STATUS])
                    observed = await self._managed_read(current, runtime, "catalog")
                    return [
                        types.Tool(
                            name=name, inputSchema=self._managed_tool_schema(name, current.project),
                        )
                        for name in self._managed_catalog(current, [*observed.tools, *observed.oss_effects])
                    ]
                transport = {"httpx_client_factory": pinned_workerbee_http_client} if ticket else {}
                async with streamablehttp_client(runtime.endpoint, **transport) as (read, write, _):
                    async with ClientSession(read, write) as session:
                        identity = await session.initialize()
                        if ticket:
                            ticket.verify_connection(identity)
                            ticket.dispatch()
                        result = await session.list_tools()
                        if ticket:
                            ticket.terminal()
                effective = set(self.service.resolve_tool_surface(
                    current, [tool.name for tool in result.tools]
                ))
                return [tool for tool in result.tools if tool.name in effective]

    async def call_tool(
        self,
        lease: WorkerBeeGatewayLease,
        tool_name: str,
        arguments: Mapping[str, Any] | None,
    ) -> types.CallToolResult:
        lock = self._lease_locks.setdefault(lease.lease_id, asyncio.Lock())
        async with lock:
            async with self._pin(lease, "gateway_call") as (current, runtime, ticket):
                workspace = self.service.workspace_service
                if isinstance(workspace, ManagedEdgeWorkspaceService):
                    if self.service.native_mode(runtime) != "off" and not self.service.uses_typed_native_tool(
                        runtime, tool_name,
                    ):
                        async with self.service.mutation(current, tool_name, native=True):
                            receipt = await wait_workerbee_thread(
                                self.service.native_project_tools, current, runtime, tool=tool_name, arguments=arguments,
                            )
                        if receipt.completion is None:
                            raise WorkerBeeGatewayError(
                                "WORKERBEE_EDGE_EFFECT_REFUSED", "The native peer refused before dispatch.",
                            )
                        value = receipt.completion.value
                        payload = dict(value.structuredContent or {})
                        data = payload.get("data")
                        if payload.get("ok") is False or (isinstance(data, dict) and data.get("ok") is False):
                            value = value.model_copy(update={"isError": True})
                        if tool_name == CAPABILITIES and isinstance(data, dict):
                            catalog = await self._native_catalog(current, runtime, receipt.catalog or [])
                            payload["data"] = {**data, "mcp_tools": [item.name for item in catalog]}
                            value = value.model_copy(update={
                                "structuredContent": payload,
                                "content": [types.TextContent(type="text", text=json.dumps(payload))],
                            })
                        return value
                    return await self._managed_call(current, runtime, tool_name, arguments)
                self.service.prepare_arguments(current, tool_name, arguments)
                async with self.service.mutation(current, tool_name):
                    if tool_name == "workerbee_v1_session_start":
                        prior_binding_id = current.workspace_binding_id
                        current, _binding, _changed = await wait_workerbee_thread(
                            self.service.transition_workspace, current, arguments,
                        )
                        if ticket is not None:
                            self.service.runtime_registry.cutover.pin_workspace(
                                current.lease_id, current.workspace_binding_id,
                                current.path_domain_receipt_sha256,
                                replacing_binding_id=prior_binding_id,
                            )
                    elif tool_name in WORKERBEE_MUTATING_TOOLS:
                        await wait_workerbee_thread(self.service.require_current_workspace, current)
                    prepared = self.service.prepare_arguments(current, tool_name, arguments)
                    transport = {"httpx_client_factory": pinned_workerbee_http_client} if ticket else {}
                    async with streamablehttp_client(runtime.endpoint, **transport) as (read, write, _):
                        async with ClientSession(read, write) as session:
                            identity = await session.initialize()
                            if ticket:
                                ticket.verify_connection(identity)
                                ticket.dispatch()
                            result = await session.call_tool(
                                tool_name,
                                prepared,
                                read_timeout_seconds=timedelta(seconds=300),
                            )
                            if ticket:
                                ticket.terminal()
                            return result


class WorkerBeeGatewayAuthMiddleware:
    def __init__(self, app: ASGIApp, service: WorkerBeeGatewayService) -> None:
        self.app = app
        self.service = service

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        lease_id = self._route_lease_id(scope)
        token = self._bearer_token(scope)
        try:
            if getattr(self.service, "binding_scope", None) is not None:
                await wait_workerbee_thread(self.service.authenticate, lease_id, token or "")
            with self.service.runtime_registry.admission(
                "gateway_auth", lease_id=lease_id, require_runtime=False
            ):
                lease = await wait_workerbee_thread(self.service.validate, lease_id, token or "")
        except (WorkerBeeGatewayError, WorkerBeeCutoverError) as exc:
            status = 409 if isinstance(exc, WorkerBeeCutoverError) or (
                exc.code in {
                    "WORKERBEE_BACKEND_REBIND_REQUIRED", "WORKERBEE_EDGE_DRIFT",
                    "WORKERBEE_PROJECT_ROUTE_REBIND_REQUIRED", "WORKERBEE_PROJECT_ROUTE_UNAVAILABLE",
                }
            ) else 403
            await JSONResponse(exc.public_dict(), status_code=status)(scope, receive, send)
            return
        rewritten = dict(scope)
        root_path = str(scope.get("root_path") or "").rstrip("/")
        rewritten_path = f"{root_path}/" if root_path else "/"
        rewritten["path"] = rewritten_path
        rewritten["raw_path"] = rewritten_path.encode("utf-8")
        context_token = _CURRENT_LEASE.set(lease)
        try:
            await self.app(rewritten, receive, send)
        finally:
            _CURRENT_LEASE.reset(context_token)

    @staticmethod
    def _route_lease_id(scope: Scope) -> str:
        """Extract one lease segment from mounted or standalone ASGI scopes."""

        path = str(scope.get("path") or "")
        root_path = str(scope.get("root_path") or "").rstrip("/")
        if root_path and (path == root_path or path.startswith(f"{root_path}/")):
            path = path[len(root_path) :]
        segments = [segment for segment in path.split("/") if segment]
        return segments[0] if len(segments) == 1 else ""

    @staticmethod
    def _bearer_token(scope: Scope) -> str | None:
        for key, value in scope.get("headers", []):
            if key.lower() != b"authorization":
                continue
            text = value.decode("latin1")
            if text.lower().startswith("bearer "):
                return text[7:].strip()
        return None


@dataclass(slots=True)
class WorkerBeeGatewayApp:
    app: ASGIApp
    server: Server[Any]
    session_manager: StreamableHTTPSessionManager


def create_workerbee_gateway_app(
    service: WorkerBeeGatewayService,
    *,
    proxy: WorkerBeeGatewayProxy | None = None,
) -> WorkerBeeGatewayApp:
    selected_proxy = proxy or WorkerBeeGatewayProxy(service)
    server: Server[Any] = Server(
        "Agent PBX WorkerBee Gateway",
        version="1",
        instructions="WorkerBee tools scoped to one Agent PBX session and backend generation.",
    )

    def current_lease() -> WorkerBeeGatewayLease:
        lease = _CURRENT_LEASE.get()
        if lease is None:
            raise WorkerBeeGatewayError(
                "WORKERBEE_GATEWAY_CONTEXT_MISSING",
                "WorkerBee gateway request has no session lease context.",
            )
        return lease

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        return await selected_proxy.list_tools(current_lease())

    @server.call_tool(validate_input=False)
    async def call_tool(name: str, arguments: dict[str, Any]) -> types.CallToolResult:
        return await selected_proxy.call_tool(current_lease(), name, arguments)

    manager = StreamableHTTPSessionManager(
        app=server,
        stateless=True,
        json_response=True,
    )
    transport = StreamableHTTPASGIApp(manager)
    return WorkerBeeGatewayApp(
        app=WorkerBeeGatewayAuthMiddleware(transport, service),
        server=server,
        session_manager=manager,
    )
