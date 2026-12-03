"""Opt-in daemon composition for two fixed, independently verified MCP peers."""

from __future__ import annotations

from dataclasses import dataclass, replace
from hashlib import sha256
from http.client import HTTPException
import json
from pathlib import Path
from typing import Callable, Literal

from .workerbee_backend_adapter import WorkerBeeSwitchBackend
from .workerbee_cutover import WorkerBeeCutoverError, current_workerbee_operation
from .workerbee_managed_edge import (
    OSS_SESSION_COMPLETION_BUDGET_MS,
    PROJECT_TOOL_COMPLETION_MS,
    EdgeClient,
    EdgeIdentity,
    EdgeObservation,
    EdgeReadRequest,
    EdgeReadResult,
    NativeProjectRequest,
    NativeProjectResult,
    NativeProjectScope,
    OssCall,
    OssEffectRequest,
    OssEffectResult,
    OssEffectScope,
    OssSessionStart,
    ReadOperation,
    RestoreRequest,
    RestoreReview,
    StageRequest,
    oss_completion_budget_ms,
    validate_oss_session_start_completion_ms,
)
from .workerbee_modes import WORKERBEE_SOURCE_NATIVE_DIRECT, WORKERBEE_SOURCE_SNAPSHOT_IMPORT
from .workerbee_modes import WORKERBEE_HIGH_RISK_TOOLS
from .workerbee_runtime_identity import WorkerBeeRuntimeSelection, runtime_fingerprint
from .workerbee_workspace import (
    WorkerBeeWorkspaceBinding,
    WorkerBeeWorkspaceError,
    WorkerBeeWorkspaceService,
    _atomic_private_json,
)


EDGE_CONFIG_PREFIX = "managed-edge:"


def _digest(value: object) -> str:
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _error(code: str, message: str) -> WorkerBeeCutoverError:
    return WorkerBeeCutoverError(f"WORKERBEE_EDGE_{code}", message)


@dataclass(frozen=True, slots=True)
class ManagedEdgePeer:
    endpoint: str
    identity: EdgeIdentity
    server_sha256: str
    ca: Path
    cert: Path
    key: Path
    scoped_oss_effects: bool = False
    oss_session_start_completion_ms: int = OSS_SESSION_COMPLETION_BUDGET_MS
    native_project_tools: Literal["off", "profile", "full"] = "off"
    oss_admin_tools: tuple[str, ...] = ()

    def client(self) -> EdgeClient:
        return EdgeClient(
            self.endpoint, server_sha256=self.server_sha256, ca=self.ca, cert=self.cert, key=self.key,
            oss_session_start_completion_ms=self.oss_session_start_completion_ms,
        )


@dataclass(frozen=True, slots=True)
class ManagedEdgeConfig:
    oss: ManagedEdgePeer
    platform_debug: ManagedEdgePeer
    initial_backend: str = "oss"
    manage_default: bool = True

    def validated(self) -> ManagedEdgeConfig:
        if self.initial_backend not in ("oss", "platform_debug") or type(self.manage_default) is not bool:
            raise ValueError("invalid managed WorkerBee edge configuration")
        try:
            for backend, peer in (("oss", self.oss), ("platform_debug", self.platform_debug)):
                if type(peer) is not ManagedEdgePeer or type(peer.identity) is not EdgeIdentity:
                    raise ValueError
                session_budget_ms = validate_oss_session_start_completion_ms(peer.oss_session_start_completion_ms)
                if (
                    peer.identity.backend != backend
                    or type(peer.scoped_oss_effects) is not bool
                    or (peer.scoped_oss_effects and backend != "oss")
                    or peer.native_project_tools not in ("off", "profile", "full")
                    or (peer.native_project_tools == "full" and backend != "oss")
                    or type(peer.oss_admin_tools) is not tuple
                    or len(set(peer.oss_admin_tools)) != len(peer.oss_admin_tools)
                    or not set(peer.oss_admin_tools) <= WORKERBEE_HIGH_RISK_TOOLS
                    or (
                        peer.oss_admin_tools
                        and (backend != "oss" or self.manage_default or peer.native_project_tools != "full")
                    )
                    or (session_budget_ms != OSS_SESSION_COMPLETION_BUDGET_MS and not peer.scoped_oss_effects)
                    or (peer.identity.posture == "native") != (backend == "oss")
                    or len(peer.server_sha256) != 64
                    or bytes.fromhex(peer.server_sha256).hex() != peer.server_sha256
                    or any(not path.is_absolute() for path in (peer.ca, peer.cert, peer.key))
                ):
                    raise ValueError
                EdgeIdentity.model_validate(peer.identity.model_dump())
                # Validate trust material and endpoint policy without contacting either peer.
                peer.client()
            if (
                self.oss.endpoint == self.platform_debug.endpoint
                or self.oss.server_sha256 == self.platform_debug.server_sha256
                or self.oss.identity.handle_sha256 == self.platform_debug.identity.handle_sha256
                or self.oss.identity.route_sha256 == self.platform_debug.identity.route_sha256
            ):
                raise ValueError
        except (AttributeError, OSError, TypeError, ValueError):
            raise ValueError("invalid managed WorkerBee edge configuration") from None
        return self


class ManagedEdgeAdapter:
    """The selector switches local publication between two fixed upstreams.

    The edge exposes the contained workspace-stage and restore effects. A
    forward selection needs an already prepared peer at the next generation.
    A separate host-wide activation command is outside this interface.
    """

    def __init__(self, config: ManagedEdgeConfig, selected: Callable[[], WorkerBeeRuntimeSelection | None]):
        self.config = config
        self.selected = selected
        self.peers = {"oss": config.oss, "platform_debug": config.platform_debug}
        self.platform_debug_posture = config.platform_debug.identity.posture

    def _peer(self, backend: str) -> ManagedEdgePeer:
        peer = self.peers.get(backend)
        if peer is None:
            raise _error("BACKEND_UNAVAILABLE", "This backend has no qualified managed edge.")
        return peer

    def _runtime(self, peer: ManagedEdgePeer, identity: EdgeIdentity) -> dict:
        immutable = identity.model_dump(exclude={"generation"})
        return {
            "ready": True, "backend": identity.backend, "endpoint": peer.endpoint,
            "server_name": "agent-pbx-managed-edge", "server_version": "1",
            "platform_debug_posture": identity.posture if identity.backend == "platform_debug" else "",
            "config_path": EDGE_CONFIG_PREFIX + _digest(immutable),
        }

    def qualification(self, backend: str, *, identity: EdgeIdentity | None = None) -> dict:
        peer = self._peer(backend)
        evidence = peer.identity if identity is None else identity
        return {
            "backend": backend,
            "artifact_sha256": evidence.artifact_sha256,
            "effective_config_sha256": evidence.effective_config_sha256,
            "route_sha256": evidence.route_sha256,
            "runtime_fingerprint": runtime_fingerprint(self._runtime(peer, evidence)),
            "transport_identity_sha256": peer.server_sha256,
        }

    def descriptors(self) -> tuple[WorkerBeeSwitchBackend, ...]:
        return tuple(
            WorkerBeeSwitchBackend(backend, "verified", peer.identity.effective_config_sha256)
            for backend, peer in self.peers.items()
        ) + (WorkerBeeSwitchBackend(
            "user_appliance", "unavailable", unavailable_reason="The managed appliance is unqualified.",
        ),)

    def preflight(self, target: str) -> str:
        return _digest(self.qualification(target))

    def discover(self) -> dict:
        current = self.selected()
        backend = current.backend if current else self.config.initial_backend
        generation = current.generation if current else 1
        try:
            return self.verify_selection(backend, generation)[0]
        except WorkerBeeCutoverError as exc:
            return {"ready": False, "backend": backend, "code": exc.code}

    @staticmethod
    def _expected(peer: ManagedEdgePeer, generation: int) -> EdgeIdentity:
        return EdgeIdentity.model_validate({**peer.identity.model_dump(), "generation": generation})

    def verify_selection(self, backend: str, generation: int) -> tuple[dict, dict, EdgeObservation]:
        peer = self._peer(backend)
        try:
            with peer.client() as client:
                proof = client.verify(self._expected(peer, generation))
        except (HTTPException, OSError, RuntimeError, ValueError):
            raise _error("DRIFT", "Managed WorkerBee peer or upstream verification failed.") from None
        observed = proof.observation
        return self._runtime(peer, observed.identity), self.qualification(backend, identity=observed.identity), observed

    def verify(self, target: str, *, expected_platform_debug_posture: str | None = None) -> dict:
        raise _error("OPERATION_UNSUPPORTED", "Managed verification requires an exact generation.")

    def activate(self, target: str) -> None:
        raise _error("OPERATION_UNSUPPORTED", "Managed selection uses verified daemon publication.")

    def restore(self, target: str, *, expected_platform_debug_posture: str | None = None) -> dict:
        raise _error("OPERATION_UNSUPPORTED", "Managed restore requires exact reviewed evidence.")

    def restore_review(
        self, current: WorkerBeeRuntimeSelection, former: WorkerBeeRuntimeSelection,
    ) -> RestoreReview:
        _, _, observed = self.verify_selection(current.backend, current.generation)
        return RestoreReview(
            former=self._expected(self._peer(former.backend), former.generation),
            source_identity=observed.identity, inventory_sha256=observed.inventory_sha256,
        )

    def restore_exact(self, review: RestoreReview) -> dict:
        source = self._peer(review.source_identity.backend)
        former = self._peer(review.former.backend)
        try:
            with source.client() as client:
                proof = client.verify(review.source_identity)
                if proof.observation.inventory_sha256 != review.inventory_sha256:
                    raise _error("DRIFT", "Reviewed WorkerBee restore inventory changed.")
                result = client.restore(RestoreRequest(proof=proof, review=review), former_peer=former.client())
        except WorkerBeeCutoverError:
            raise
        except (HTTPException, OSError, RuntimeError, ValueError):
            raise _error("EFFECT_RECOVERY", "Managed WorkerBee restore outcome requires recovery.") from None
        return self._runtime(former, result.observation.identity)

    def require_operation(self, runtime: WorkerBeeRuntimeSelection):
        ticket = current_workerbee_operation()
        if (
            ticket is None or ticket.closed or ticket.runtime != runtime
            or not runtime.config_path.startswith(EDGE_CONFIG_PREFIX)
            or (ticket.transport_identity and ticket.transport_identity != self._peer(runtime.backend).server_sha256)
        ):
            raise _error("ADMISSION_REQUIRED", "Managed WorkerBee work requires the exact admitted runtime.")
        return ticket

    def verify_runtime(self, runtime: WorkerBeeRuntimeSelection) -> None:
        self.require_operation(runtime)
        observed, _, _ = self.verify_selection(runtime.backend, runtime.generation)
        if runtime_fingerprint(observed) != runtime.fingerprint:
            raise _error("DRIFT", "Managed WorkerBee observation differs from the admitted runtime.")

    def read(
        self, runtime: WorkerBeeRuntimeSelection, *, operation: ReadOperation,
        project: str | None = None, lease_id: str = "", binding_id: str = "",
        before_dispatch: Callable[[], None] | None = None,
        oss_scope: OssEffectScope | None = None,
    ) -> EdgeReadResult:
        ticket = self.require_operation(runtime)
        if (lease_id or binding_id) and (ticket.lease_id, ticket.binding_id) != (lease_id, binding_id):
            raise _error("ADMISSION_REQUIRED", "Managed WorkerBee read requires the pinned lease and workspace.")
        if not (lease_id and binding_id) and operation != "catalog":
            raise _error("ADMISSION_REQUIRED", "Managed WorkerBee tool reads require a current lease.")
        peer = self._peer(runtime.backend)
        if oss_scope is not None and (not peer.scoped_oss_effects or operation != "catalog"):
            raise _error("ADMISSION_REQUIRED", "Scoped OSS catalog is outside this peer admission.")
        try:
            with peer.client() as client:
                proof = client.verify(self._expected(peer, runtime.generation))
                if runtime_fingerprint(self._runtime(peer, proof.observation.identity)) != runtime.fingerprint:
                    raise _error("DRIFT", "Managed WorkerBee observation differs from the admitted runtime.")
                request = EdgeReadRequest(proof=proof, operation=operation, project=project, oss_scope=oss_scope)
                if before_dispatch is not None:
                    before_dispatch()
                return client.read(request)
        except WorkerBeeCutoverError:
            raise
        except (HTTPException, OSError, RuntimeError, ValueError):
            raise _error("DRIFT", "Managed WorkerBee peer or read evidence failed verification.") from None

    def oss_effect(
        self, runtime: WorkerBeeRuntimeSelection, *, scope: OssEffectScope, call: OssCall,
        lease_id: str, before_dispatch: Callable[[], None],
    ) -> OssEffectResult:
        ticket = self.require_operation(runtime)
        peer = self._peer(runtime.backend)
        if (
            runtime.backend != "oss" or not peer.scoped_oss_effects
            or ticket.kind != "gateway_call" or ticket.lease_id != lease_id
            or ticket.binding_id != scope.binding_id or ticket.transport_identity != peer.server_sha256
        ):
            raise _error("ADMISSION_REQUIRED", "Managed OSS effects require the exact scoped reservation.")
        try:
            with peer.client() as client:
                proof = client.verify(self._expected(peer, runtime.generation))
                if runtime_fingerprint(self._runtime(peer, proof.observation.identity)) != runtime.fingerprint:
                    raise _error("DRIFT", "Managed OSS peer differs from the admitted runtime.")
                now = client.clock()
                if now >= proof.expires_ms:
                    raise _error("DRIFT", "Managed OSS proof expired before dispatch.")
                session_budget_ms = peer.oss_session_start_completion_ms
                request = OssEffectRequest(
                    proof=proof, scope=scope, call=call,
                    completion_deadline_ms=now + oss_completion_budget_ms(
                        call, oss_session_start_completion_ms=session_budget_ms,
                    ),
                    session_start_completion_ms=(
                        session_budget_ms if isinstance(call, OssSessionStart)
                        and session_budget_ms != OSS_SESSION_COMPLETION_BUDGET_MS else None
                    ),
                )
                before_dispatch()
                if not ticket.uncertain:
                    raise _error("ADMISSION_REQUIRED", "Project owner did not authorize OSS dispatch.")
                if client.clock() >= request.window().dispatch_deadline_ms:
                    ticket.terminal()  # The client has sent no effect request.
                    raise _error("DRIFT", "Managed OSS proof expired before dispatch.")
                result = client.oss_effect(request)
                ticket.terminal()
                return result
        except WorkerBeeCutoverError:
            raise
        except (HTTPException, OSError, RuntimeError, ValueError):
            if ticket.uncertain:
                raise _error("EFFECT_RECOVERY", "Managed OSS effect outcome requires recovery.") from None
            raise _error("DRIFT", "Managed OSS peer or proof failed verification.") from None

    def project_tools(
        self, runtime: WorkerBeeRuntimeSelection, *, scope: NativeProjectScope,
        lease_id: str = "", tool: str | None = None, arguments: dict | None = None,
        before_dispatch: Callable[[], None] | None = None,
    ) -> NativeProjectResult:
        ticket = self.require_operation(runtime)
        peer = self._peer(runtime.backend)
        if (
            peer.native_project_tools == "off" or ticket.transport_identity != peer.server_sha256
            or (lease_id and (ticket.lease_id, ticket.binding_id) != (lease_id, scope.binding_id))
            or (tool is not None and (ticket.kind != "gateway_call" or not lease_id or before_dispatch is None))
        ):
            raise _error("ADMISSION_REQUIRED", "Native project tools require the exact admitted project peer.")
        try:
            with peer.client() as client:
                proof = client.verify(self._expected(peer, runtime.generation))
                if runtime_fingerprint(self._runtime(peer, proof.observation.identity)) != runtime.fingerprint:
                    raise _error("DRIFT", "Native project peer differs from the admitted runtime.")
                request = NativeProjectRequest(
                    proof=proof, scope=scope, tool=tool, arguments=arguments or {},
                    completion_deadline_ms=client.clock() + PROJECT_TOOL_COMPLETION_MS if tool is not None else None,
                )
                request.require_payload_size()
                if before_dispatch is not None:
                    before_dispatch()
                if tool is not None:
                    if not ticket.uncertain:
                        raise _error("ADMISSION_REQUIRED", "Project owner did not authorize native tool dispatch.")
                    if client.clock() >= request.window().dispatch_deadline_ms:
                        ticket.terminal()
                        raise _error("DRIFT", "Native project tool proof expired before dispatch.")
                result = client.project_tools(request)
                if tool is not None:
                    ticket.terminal()
                return result
        except WorkerBeeCutoverError:
            raise
        except (HTTPException, OSError, RuntimeError, ValueError):
            if ticket.uncertain:
                raise _error("EFFECT_RECOVERY", "Native project tool outcome requires recovery.") from None
            raise _error("DRIFT", "Native project peer or proof failed verification.") from None

    def stage(self, runtime: WorkerBeeRuntimeSelection, *, binding: str, source: str) -> str:
        ticket = self.require_operation(runtime)
        peer = self._peer(runtime.backend)
        try:
            with peer.client() as client:
                proof = client.verify(self._expected(peer, runtime.generation))
                if runtime_fingerprint(self._runtime(peer, proof.observation.identity)) != runtime.fingerprint:
                    raise _error("DRIFT", "Managed WorkerBee observation differs from the admitted runtime.")
                ticket.dispatch()
                result = client.stage(StageRequest(
                    proof=proof, binding_sha256=binding, source_sha256=source,
                    runtime_workspace_path=f"/workspace/imports/{binding}",
                ))
                assert result.stage is not None
                content = result.stage.stage_sha256
            return content
        except WorkerBeeCutoverError:
            raise
        except (HTTPException, OSError, RuntimeError, ValueError):
            if ticket.uncertain:
                raise _error("EFFECT_RECOVERY", "Managed WorkerBee stage outcome requires recovery.") from None
            raise _error("DRIFT", "Managed WorkerBee peer or upstream verification failed.") from None

    async def unsupported_tool(self, *args, **kwargs):
        raise _error("OPERATION_UNSUPPORTED", "This WorkerBee tool transport is unavailable in managed-edge mode.")


class ManagedEdgeWorkspaceService(WorkerBeeWorkspaceService):
    """Route eligible workspace effects through the admitted managed edge only."""

    def __init__(self, *args, edge: ManagedEdgeAdapter, **kwargs):
        super().__init__(*args, **kwargs)
        self.edge = edge

    @staticmethod
    def _workspace_error(exc: WorkerBeeCutoverError) -> WorkerBeeWorkspaceError:
        return WorkerBeeWorkspaceError(exc.code, str(exc))

    @staticmethod
    def _unsupported() -> WorkerBeeWorkspaceError:
        return WorkerBeeWorkspaceError(
            "WORKERBEE_EDGE_WORKSPACE_UNSUPPORTED",
            "This workspace operation is unavailable in managed-edge mode.",
        )

    def prepare(self, *, runtime, source_mode=None, include_paths=(), **kwargs):
        mode = self._source_mode_for_prepare(backend=runtime.backend, source_mode=source_mode)
        if (
            mode not in {WORKERBEE_SOURCE_NATIVE_DIRECT, WORKERBEE_SOURCE_SNAPSHOT_IMPORT}
            or include_paths or kwargs.get("trusted_direct_bind_receipt_id")
            or kwargs.get("trusted_direct_bind_receipt_sha256")
        ):
            raise self._unsupported()
        try:
            self.edge.verify_runtime(runtime)
        except WorkerBeeCutoverError as exc:
            raise self._workspace_error(exc) from None
        binding = super().prepare(
            runtime=runtime, source_mode=mode, include_paths=include_paths, **kwargs,
        )
        if mode == WORKERBEE_SOURCE_SNAPSHOT_IMPORT:
            self.edge.require_operation(runtime).terminal()
        return binding

    def _store_prepared_binding(
        self,
        binding: WorkerBeeWorkspaceBinding,
        *,
        runtime: WorkerBeeRuntimeSelection,
    ) -> WorkerBeeWorkspaceBinding:
        if binding.source_mode != WORKERBEE_SOURCE_NATIVE_DIRECT:
            return super()._store_prepared_binding(binding, runtime=runtime)

        # A lease pins the original receipt digest. Publish the first complete
        # receipt without replacing it when another session prepares this checkout.
        try:
            _atomic_private_json(
                self._receipt_path(binding.binding_id), binding.public_dict(), create_only=True
            )
            return binding
        except FileExistsError:
            existing = self.load(binding.binding_id)

        super().verify_runtime(existing, runtime)
        receipt = replace(
            binding.path_domain,
            created_at=existing.path_domain.created_at,
            receipt_sha256=existing.path_domain.receipt_sha256,
        )
        if replace(
            binding, path_domain=receipt,
            created_at=existing.created_at, verified_at=existing.verified_at,
        ) != existing:
            raise WorkerBeeWorkspaceError(
                "WORKERBEE_PATH_DOMAIN_DRIFT",
                "The existing WorkerBee workspace binding has different path authority.",
                "Review the checkout and workspace policy before binding this session.",
            )
        return existing

    def _materialized_binding(
        self, *, runtime, project, source, identity, source_mode, include_paths, allowed_host_root,
        workspace_policy_digest,
    ):
        if source_mode != WORKERBEE_SOURCE_SNAPSHOT_IMPORT or include_paths or identity["source_dirty"]:
            raise self._unsupported()
        template = self._direct_binding(
            runtime=runtime, project=project, source=source, identity=identity, source_mode=source_mode,
            allowed_host_root=allowed_host_root, workspace_policy_digest=workspace_policy_digest,
        )
        binding_sha = _digest(template.binding_id)
        source_sha = _digest({
            "commit": identity["source_commit"], "status": identity["source_status_sha256"],
        })
        runtime_path = f"/workspace/imports/{binding_sha}"
        mapping = self._path_domain_receipt(
            binding_id=template.binding_id, runtime=runtime, source_mode=source_mode,
            host_source_root=source, allowed_host_root=allowed_host_root,
            container_target_root=runtime_path, runtime_workspace_path=runtime_path,
            workspace_policy_digest=workspace_policy_digest, created_at=template.created_at,
        )
        try:
            receipt = self.edge.stage(runtime, binding=binding_sha, source=source_sha)
        except WorkerBeeCutoverError as exc:
            raise self._workspace_error(exc) from None
        return replace(
            template, content_sha256=receipt, runtime_workspace_path=runtime_path, path_domain=mapping,
            materializer_receipt=EDGE_CONFIG_PREFIX + receipt,
        )

    def verify_runtime(self, binding, runtime) -> None:
        super().verify_runtime(binding, runtime)
        if binding.source_mode not in {WORKERBEE_SOURCE_NATIVE_DIRECT, WORKERBEE_SOURCE_SNAPSHOT_IMPORT}:
            raise self._unsupported()
        if binding.source_mode == WORKERBEE_SOURCE_SNAPSHOT_IMPORT and (
            not binding.content_sha256 or binding.materializer_receipt != EDGE_CONFIG_PREFIX + binding.content_sha256
        ):
            raise self._unsupported()
        try:
            self.edge.verify_runtime(runtime)
        except WorkerBeeCutoverError as exc:
            raise self._workspace_error(exc) from None

    def release(self, binding_id):
        raise self._unsupported()

    def revalidate_trusted_direct(self, *args, **kwargs):
        raise self._unsupported()
