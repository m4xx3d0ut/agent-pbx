from __future__ import annotations

import time
from functools import wraps
from ipaddress import ip_address
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from fastapi import Depends, FastAPI, HTTPException, Request
from starlette.responses import JSONResponse

from ..auth import ClientPrincipal, get_store, principal_from_record, require_controller, require_global_controller, require_token
from ..remote import principal_allows_agent
from ..workerbee import agent_cwd
from ..workerbee_gateway import WorkerBeeGatewayError
from ..schemas import WorkerBeeStatusResponse, WorkerBeeSwitchApplyRequest, WorkerBeeSwitchPreviewRequest, WorkerBeeSwitchRollbackRequest
from ..workerbee_cutover import WorkerBeeCutoverError, wait_workerbee_thread
from ..workerbee_readback import agent_binding_readback, daemon_readback, local_readback, run_readback, runtime_identity, switch_record


def workerbee_admission(application):
    def admitted(kind: str, *, discover: bool = False, project_binding: bool = False):
        def decorate(func):
            @wraps(func)
            async def run(*args, **kwargs):
                request = kwargs["request"]
                state = request.app.state
                registry = state.workerbee_runtime
                projects = getattr(state, "workerbee_projects", None)
                scoped = None
                if project_binding and projects is not None:
                    agent_id = kwargs["agent_id"]
                    controller = kwargs.get("controller_scope") or kwargs["controller"]
                    if not principal_allows_agent(controller, agent_id):
                        raise HTTPException(status_code=403, detail="controller is not scoped to this Agent")
                    try:
                        scoped = projects.for_agent(agent_id)
                        payload = kwargs.get("payload")
                        if scoped is not None:
                            registry = scoped.registry
                        if kind == "issue_workerbee_gateway_lease":
                            gateway = scoped.gateway if scoped else state.workerbee_gateway
                            await wait_workerbee_thread(gateway.require_scope, agent_id, payload.workspace_binding_id)
                        elif kind == "prepare_workerbee_workspace" and scoped is None:
                            agent = state.store.get_agent(agent_id)
                            cwd = agent_cwd(agent) if agent else payload.source_root
                            if not cwd:
                                raise HTTPException(
                                    status_code=409,
                                    detail="agent has no scoped cwd and no launch source root was supplied",
                                )
                            request.state.workerbee_default_source = projects.require_default_source(
                                agent_id, payload.project or (agent or {}).get("project") or "", cwd,
                            )
                    except WorkerBeeGatewayError as exc:
                        raise HTTPException(status_code=409, detail=exc.public_dict()) from None
                    request.state.workerbee_project = scoped
                payload = kwargs.get("payload")
                expected_project = getattr(payload, "expected_project_id", None)
                if expected_project is not None and (
                    scoped is None or scoped.scope.project_id != expected_project
                ):
                    raise WorkerBeeCutoverError(
                        "WORKERBEE_PROJECT_ROUTE_REBIND_REQUIRED",
                        "The Agent no longer belongs to the reviewed WorkerBee project.",
                    )
                if discover and scoped is None and registry.selected() is None:
                    posture = await wait_workerbee_thread(application.refresh_runtime_selection)
                    active = posture.get("selector", {}).get("active", {})
                    if registry.selected() is None and active.get("code") == "WORKERBEE_EDGE_DRIFT":
                        raise WorkerBeeCutoverError(
                            "WORKERBEE_EDGE_DRIFT", "Managed WorkerBee peer or upstream verification failed."
                        )
                with registry.admission(kind, require_runtime=discover):
                    if expected_project is not None:
                        route = scoped.cutover.project_route()
                        if route is None or route.revision != payload.expected_route_revision:
                            raise WorkerBeeCutoverError(
                                "WORKERBEE_PROJECT_ROUTE_REBIND_REQUIRED",
                                "The project's route revision changed after review.",
                            )
                    return await func(*args, **kwargs)
            return run
        return decorate

    return admitted


def workerbee_agent_readback(request: Request, agent: dict[str, Any]) -> dict[str, Any]:
    state = request.app.state
    projects = getattr(state, "workerbee_projects", None)
    scoped = projects.for_agent(agent["agent_id"]) if projects else None
    if scoped is not None:
        row, route = scoped.cutover.project_readback()
        selected = runtime_identity(route.runtime.public_dict()) if route else None
        return {
            "selected": selected,
            "project_id": str(scoped.scope.project_id),
            "route_revision": route.revision if route else None,
            "admission": {"admission": row["gate"], "reason": row["reason"]},
            "gateway": agent_binding_readback(state, agent, selected, gateway=scoped.gateway, project_route=route),
            "controlled_runs": [],
        }
    view = local_readback(state.workerbee_runtime)
    requests = request.app.state.store.list_workerbee_controlled_run_requests(
        target_fork_agent_id=agent["agent_id"],
        statuses=("approved", "claimed", "provisioning", "canary", "running", "collecting", "cleaning", "recovery_required"),
        limit=20, expire=False,
    )
    return {
        "selected": view["selected"], "admission": view["admission"],
        "gateway": agent_binding_readback(request.app.state, agent, view["selected"]),
        "controlled_runs": [
            {"request_id": row["request_id"], "status": row["status"], **run_readback(row, view["selected"])}
            for row in requests
        ],
    }


def controlled_runs_readback(request: Request, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    selected = local_readback(request.app.state.workerbee_runtime)["selected"]
    return [{**row, "runtime_binding": run_readback(row, selected)} for row in records]


def _controller_key(record) -> str | None:
    if record is None:
        return "local"
    principal = principal_from_record(record)
    return principal.token_id if principal.role == "controller" and not principal.allowed_agent_ids else None


def _runtime_view(request: Request, record, api_version: str) -> dict[str, Any]:
    state = request.app.state
    view = daemon_readback(state.workerbee_runtime, state.workerbee_switcher, controller=_controller_key(record))
    return {
        **view, "readback_schema": view["api_version"], "api_version": api_version,
    }


def require_default_selector_control(request: Request) -> None:
    if getattr(request.app.state, "workerbee_projects", None) is not None:
        raise WorkerBeeCutoverError(
            "WORKERBEE_DEFAULT_EFFECT_HELD",
            "Global switch actions are unavailable while project scopes share managed peers.",
        )


def register_workerbee_switch_routes(app: FastAPI, application) -> None:
    @app.exception_handler(WorkerBeeCutoverError)
    async def workerbee_cutover_error(_request: Request, exc: WorkerBeeCutoverError):
        return JSONResponse({"detail": exc.public_dict()}, status_code=409)

    if getattr(app.state, 'workerbee_projects', None) is not None:
        register_workerbee_project_routes(app)

    @app.get("/v2/agents/{agent_id}/workerbee/route", response_model=dict[str, Any])
    async def read_agent_project_route(
        agent_id: str, request: Request, controller: ClientPrincipal = Depends(require_controller),
    ) -> dict[str, Any]:
        if not principal_allows_agent(controller, agent_id):
            raise HTTPException(status_code=403, detail="controller is not scoped to this Agent")
        state = request.app.state
        projects = getattr(state, "workerbee_projects", None)
        try:
            service = await wait_workerbee_thread(projects.for_agent, agent_id) if projects else None
        except WorkerBeeGatewayError as exc:
            raise HTTPException(status_code=409, detail=exc.public_dict()) from None
        if service is None:
            return {"scope": "default", "agent_id": agent_id}
        view = await wait_workerbee_thread(service.switch.read)
        return {**view, "scope": "project", "agent_id": agent_id, "targets": sorted(service.edge.peers)}

    @app.get("/v2/workerbee/runtime", response_model=dict[str, Any])
    async def workerbee_runtime_status(
        request: Request, record=Depends(require_token),
    ) -> dict[str, Any]:
        return await wait_workerbee_thread(_runtime_view, request, record, "agent-pbx.workerbee-runtime/v1")

    @app.get("/v1/agents/{agent_id}/workerbee", response_model=WorkerBeeStatusResponse)
    async def get_agent_workerbee_status(
        agent_id: str, request: Request, store: Any = Depends(get_store),
        _record=Depends(require_token),
    ) -> dict[str, Any]:
        agent = store.get_agent(agent_id)
        if agent is None:
            raise HTTPException(status_code=404, detail="agent not registered")
        state = request.app.state
        projects = getattr(state, "workerbee_projects", None)
        scoped = projects.by_agent.get(agent_id) if projects is not None else None
        if scoped is not None:
            if _record is not None and not principal_allows_agent(principal_from_record(_record), agent_id):
                raise HTTPException(status_code=403, detail="token is not scoped to this Agent")
            try:
                scoped.require_member(agent_id)
            except WorkerBeeGatewayError as exc:
                raise HTTPException(status_code=409, detail=exc.public_dict()) from None
            scoped_view = await wait_workerbee_thread(workerbee_agent_readback, request, agent)
            admission = scoped_view["admission"]
            gateway = scoped_view["gateway"]
            error = None
            if admission["admission"] != "open":
                error = {
                    "code": "WORKERBEE_CUTOVER_CLOSED",
                    "message": "Project route admission is closed.",
                }
            elif gateway["projection_stale"]:
                error = {
                    "code": "WORKERBEE_BINDING_PROJECTION_STALE",
                    "message": "Agent metadata is behind the current project gateway lease.",
                }
            elif gateway["state"] != "matches_selected":
                error = {
                    "code": "WORKERBEE_PROJECT_ROUTE_REBIND_REQUIRED",
                    "message": "Review the project route and rebind this session to issue its gateway lease.",
                }
            return {
                "agent_id": agent_id, "configured": True, "available": error is None,
                "agent_project": agent.get("project"), "cwd": agent_cwd(agent),
                "project": scoped.namespace, "mode": gateway["source_mode"],
                "status_kind": "bound" if error is None else None,
                "checked_at": time.time(), "status_source": "project_route",
                "selected_runtime": {
                    **(scoped_view["selected"] or {}),
                    "project_id": scoped_view["project_id"], "route_revision": scoped_view["route_revision"],
                    "admission": admission, "gateway": gateway,
                },
                "error": error,
            }
        registry = state.workerbee_runtime
        view = await wait_workerbee_thread(daemon_readback, registry, state.workerbee_switcher)
        bound = await wait_workerbee_thread(agent_binding_readback, state, agent, view["selected"])
        gate = view["admission"]
        status = None
        can_read = (
            gate["admission"] in {"open", "legacy"} and not bound["rebind_required"]
            and (view["selected"] is not None or (not view["observed"] and not bound["bound"]))
        )
        if can_read:
            try:
                with registry.admission("agent_readback", require_runtime=False):
                    pinned = registry.selected()
                    pinned_view = runtime_identity(pinned.public_dict()) if pinned else None
                    if pinned_view == view["selected"]:
                        status = await application.selected_status_for_agent(agent)
            except WorkerBeeCutoverError:
                pass
            if status is None:
                view = local_readback(registry)
                gate = view["admission"]
                bound = await wait_workerbee_thread(agent_binding_readback, state, agent, view["selected"])
        if status is None:
            code = (
                "WORKERBEE_CUTOVER_CLOSED" if gate["admission"] not in {"open", "legacy"}
                else "WORKERBEE_BACKEND_REBIND_REQUIRED" if bound["rebind_required"]
                else "WORKERBEE_SELECTOR_CHANGED" if view["selected"] else "WORKERBEE_RUNTIME_UNSELECTED"
            )
            status = {
                "agent_id": agent_id, "configured": True, "available": False,
                "checked_at": time.time(), "status_source": "local_selector",
                "error": {"code": code, "message": f"WorkerBee runtime status is held ({code})."},
            }
        if view["selected"] or view["observed"] or status["status_source"] == "local_selector":
            status["selected_runtime"] = {
                **(view["selected"] or {}),
                "admission": gate, "observed": view["observed"],
                "observation_state": view["observation_state"], "gateway": bound,
            }
        return status

    @app.get("/v1/workerbee/switch", response_model=dict[str, Any])
    async def workerbee_switch_status(
        request: Request, record=Depends(require_token),
    ) -> dict[str, Any]:
        return await wait_workerbee_thread(_runtime_view, request, record, "agent-pbx.workerbee-switch/v1")

    @app.post(
        "/v1/workerbee/switch/preview",
        response_model=dict[str, Any],
        dependencies=[Depends(require_controller)],
    )
    async def preview_workerbee_switch(
        payload: WorkerBeeSwitchPreviewRequest,
        request: Request,
        controller: ClientPrincipal = Depends(require_global_controller),
    ) -> dict[str, Any]:
        require_default_selector_control(request)
        try:
            result = await wait_workerbee_thread(
                request.app.state.workerbee_switcher.preview,
                payload.target,
                controller=controller.token_id or controller.role,
            )
            return switch_record(result, include_preview=True) or {}
        except (OSError, RuntimeError, ValueError) as exc:
            if isinstance(exc, WorkerBeeCutoverError) and exc.code.startswith("WORKERBEE_EDGE_"):
                raise
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post(
        "/v1/workerbee/switch/apply",
        response_model=dict[str, Any],
        dependencies=[Depends(require_controller)],
    )
    async def apply_workerbee_switch(
        payload: WorkerBeeSwitchApplyRequest,
        request: Request,
        controller: ClientPrincipal = Depends(require_global_controller),
    ) -> dict[str, Any]:
        require_default_selector_control(request)
        try:
            result = await wait_workerbee_thread(
                request.app.state.workerbee_switcher.apply,
                payload.transaction_id,
                preview_token=payload.preview_token,
                confirm_target=payload.confirm_target,
                confirm_privileged=payload.confirm_privileged,
                controller=controller.token_id or controller.role,
            )
            return switch_record(result) or {}
        except (OSError, RuntimeError, ValueError) as exc:
            if isinstance(exc, WorkerBeeCutoverError) and exc.code.startswith("WORKERBEE_EDGE_"):
                raise
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post(
        "/v1/workerbee/switch/rollback",
        response_model=dict[str, Any],
        dependencies=[Depends(require_controller)],
    )
    async def rollback_workerbee_switch(
        payload: WorkerBeeSwitchRollbackRequest,
        request: Request,
        controller: ClientPrincipal = Depends(require_global_controller),
    ) -> dict[str, Any]:
        require_default_selector_control(request)
        try:
            result = await wait_workerbee_thread(
                request.app.state.workerbee_switcher.rollback,
                payload.transaction_id,
                confirm=payload.confirm,
                controller=controller.token_id or controller.role,
            )
            return switch_record(result) or {}
        except (OSError, RuntimeError, ValueError) as exc:
            if isinstance(exc, WorkerBeeCutoverError) and exc.code.startswith("WORKERBEE_EDGE_"):
                raise
            raise HTTPException(status_code=409, detail=str(exc)) from exc


class ProjectPreview(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    backend: str = Field(max_length=32)
    revision: int = Field(ge=1, lt=2**63 - 1)


class ProjectApply(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    transaction_id: str = Field(pattern=r"^[a-f0-9]{24}$")
    preview_token: str = Field(min_length=1, max_length=128)
    revision: int = Field(ge=1, lt=2**63 - 1)
    confirm_backend: str = Field(max_length=32)


class ProjectRecoveryPreview(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    revision: int = Field(ge=1, lt=2**63 - 1)


class ProjectRecoveryApply(ProjectRecoveryPreview):
    transaction_id: str = Field(pattern=r"^[a-f0-9]{24}$")
    preview_token: str = Field(min_length=1, max_length=128)
    confirm_transport_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class ProjectDispositionPreview(ProjectRecoveryPreview):
    operation_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    admission_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    disposition: Literal["verified_non_dispatch", "verified_retired"]
    evidence_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class ProjectDispositionApply(ProjectRecoveryPreview):
    transaction_id: str = Field(pattern=r"^[a-f0-9]{24}$")
    preview_token: str = Field(min_length=1, max_length=128)
    confirm_evidence_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


def require_project_recovery_owner(
    request: Request,
    controller: ClientPrincipal = Depends(require_global_controller),
) -> ClientPrincipal:
    try:
        loopback = request.client is not None and ip_address(request.client.host).is_loopback
    except ValueError:
        loopback = False
    if not loopback or controller.record is None or controller.record.kind != "runtime":
        raise HTTPException(status_code=403, detail="local daemon owner required for project peer recovery")
    return controller


def register_workerbee_project_routes(app: FastAPI) -> None:
    root = "/v1/projects/{project_id}/workerbee/route"

    def scoped(project_id: UUID):
        service = app.state.workerbee_projects.by_id.get(project_id)
        if service is None:
            raise HTTPException(status_code=404, detail="WorkerBee project not found")
        return service

    @app.get(root)
    async def read_project_route(project_id: UUID, _controller=Depends(require_global_controller)):
        return await wait_workerbee_thread(scoped(project_id).switch.read)

    @app.post(root + "/preview")
    async def preview_project_route(project_id: UUID, payload: ProjectPreview, controller=Depends(require_global_controller)):
        key = controller.token_id or "local"
        return await wait_workerbee_thread(scoped(project_id).switch.preview, payload.backend,
                                           revision=payload.revision, controller=key)

    @app.post(root + "/apply")
    async def apply_project_route(project_id: UUID, payload: ProjectApply, controller=Depends(require_global_controller)):
        key = controller.token_id or "local"
        return await wait_workerbee_thread(
            scoped(project_id).switch.apply, payload.transaction_id, token=payload.preview_token,
            revision=payload.revision, confirm_backend=payload.confirm_backend, controller=key,
        )

    @app.post(root + "/recovery/preview")
    async def preview_project_recovery(
        project_id: UUID, payload: ProjectRecoveryPreview,
        owner: ClientPrincipal = Depends(require_project_recovery_owner),
    ):
        return await wait_workerbee_thread(
            scoped(project_id).switch.preview_recovery,
            revision=payload.revision, controller=owner.token_id or "local",
        )

    @app.post(root + "/recovery/apply")
    async def apply_project_recovery(
        project_id: UUID, payload: ProjectRecoveryApply,
        owner: ClientPrincipal = Depends(require_project_recovery_owner),
    ):
        return await wait_workerbee_thread(
            scoped(project_id).switch.apply_recovery, payload.transaction_id,
            token=payload.preview_token, revision=payload.revision,
            confirm_transport=payload.confirm_transport_sha256, controller=owner.token_id or "local",
        )

    @app.get(root + "/operation-disposition/{operation_id}")
    async def read_project_operation(
        project_id: UUID, operation_id: str, _owner=Depends(require_project_recovery_owner),
    ):
        _, subject = await wait_workerbee_thread(
            scoped(project_id).cutover.disposition_subject, operation_id,
        )
        return subject

    @app.post(root + "/operation-disposition/preview")
    async def preview_project_operation(
        project_id: UUID, payload: ProjectDispositionPreview,
        owner: ClientPrincipal = Depends(require_project_recovery_owner),
    ):
        return await wait_workerbee_thread(
            scoped(project_id).switch.preview_disposition,
            **payload.model_dump(), controller=owner.token_id or "local",
        )

    @app.post(root + "/operation-disposition/apply")
    async def apply_project_operation(
        project_id: UUID, payload: ProjectDispositionApply,
        owner: ClientPrincipal = Depends(require_project_recovery_owner),
    ):
        return await wait_workerbee_thread(
            scoped(project_id).switch.apply_disposition, payload.transaction_id,
            token=payload.preview_token, revision=payload.revision,
            confirm_evidence=payload.confirm_evidence_sha256, controller=owner.token_id or "local",
        )
