from __future__ import annotations

import asyncio
import base64
import binascii
import ipaddress
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Any

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from ..auth import ClientPrincipal, require_global_controller
from .campaigns import CampaignGrant, PluginCampaigns
from .continuations import Handoff
from .contracts import ContractError
from .cron import Cron
from .packages import MAX_WHEEL, inspect_wheel
from .provisioning import PluginSeatProvisioner
from .repository import PluginConflict
from .service import PluginService
from .seats import PluginSeats, SeatEnrollment
from .workspaces import PluginWorkspaces, WorkspaceGrant


def require_local_owner(
    request: Request,
    principal: Annotated[ClientPrincipal, Depends(require_global_controller)],
) -> None:
    try:
        local = request.client is not None and ipaddress.ip_address(request.client.host).is_loopback
    except ValueError:
        local = False
    # Prevent forwarded and ordinary remote credentials from using local
    # source/authority operations. The direct daemon runtime token is allowed.
    if (
        not local or principal.record is not None and principal.record.kind != "runtime"
        or "forwarded" in request.headers or "x-forwarded-for" in request.headers
    ):
        raise HTTPException(403, "local daemon owner required")


class Payload(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SeatToggle(Payload):
    enabled: bool


class SeatFinish(Payload):
    transition_id: str


class IntroductionSeen(Payload):
    codex_session_id: str = Field(max_length=36)
    artifact: str = Field(pattern=r"^[0-9a-f]{64}$")


class SeatProvision(Payload):
    plugin_id: str = Field(max_length=100)
    artifact: str = Field(pattern=r"^[0-9a-f]{64}$")


class Stage(Payload):
    filename: str = Field(pattern=r"^[A-Za-z0-9_.-]{1,160}\.whl$")
    wheel: str = Field(max_length=((MAX_WHEEL + 2) // 3) * 4)
    provenance: dict[str, Any]


class StageSource(Payload):
    source: str = Field(max_length=4096)
    origin: str = Field(max_length=200)
    reviewed_source_sha256: str
    executor_sha256: str
    dependency_sha256: str


class Approval(Payload):
    plugin_id: str
    artifact: str
    expected: str | None
    reviewed_capabilities: list[str] = Field(max_length=16)


class Instance(Payload):
    instance_id: str
    plugin_id: str
    project: str
    config: dict


class Grant(Payload):
    project: str
    artifact: str
    providers: list[str] = Field(max_length=16)


class Pause(Payload):
    paused: bool


class Schedule(Payload):
    expression: str = Field(max_length=200)
    timezone: str = "UTC"


class Manual(Payload):
    request_id: str = Field(max_length=100)


class AlertRead(Payload):
    run_id: str
    acknowledge: bool = False


def _call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except KeyError as exc:
        raise HTTPException(404, "plugin record unavailable") from exc
    except PluginConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except (ContractError, TypeError) as exc:
        raise HTTPException(422, str(exc)) from exc


def _public(row: dict) -> dict:
    detail = row.pop("result_json", None)
    row["result"] = json.loads(detail) if detail is not None else None
    return row


def register_plugin_routes(
    app: FastAPI, service: PluginService, campaigns: PluginCampaigns | None = None,
    seats: PluginSeats | None = None,
    workspaces: PluginWorkspaces | None = None,
) -> None:
    repo = service.repository
    router = APIRouter(dependencies=[Depends(require_local_owner)])

    def now() -> int:
        return int(service.clock())

    @router.post("/v1/plugins/continuations", include_in_schema=False)
    def arm_continuation(plan: Handoff, request: Request):
        if not request.app.state.config.token:
            raise HTTPException(403, "workflow arming requires an authenticated local daemon owner")
        if not service._controller or service.continuations is None:
            raise HTTPException(409, "plugin daemon owner is unavailable")
        return _call(service.continuations.arm, plan, now=now())

    if campaigns is not None:
        if seats is not None:
            campaigns.coordinator_allowed = seats.coordinator_admitted

        @router.post("/v1/plugins/campaign-grants", include_in_schema=False)
        def arm_campaign(plan: CampaignGrant, request: Request):
            if not request.app.state.config.token:
                raise HTTPException(403, "campaign arming requires an authenticated local owner")
            if not service._controller:
                raise HTTPException(409, "plugin daemon owner is unavailable")
            return _call(campaigns.arm, plan, now=now())

        @router.post("/v1/plugins/campaign-grants/{workflow_id}/revoke", include_in_schema=False)
        def revoke_campaign(workflow_id: str, request: Request):
            if not request.app.state.config.token:
                raise HTTPException(403, "campaign revocation requires an authenticated local owner")
            if not service._controller:
                raise HTTPException(409, "plugin daemon owner is unavailable")
            return _call(campaigns.revoke, workflow_id, now=now())

    if seats is not None:
        provisioner = PluginSeatProvisioner(seats, service.root, app.state.config.codex_bin)

        def require_seat_owner(request: Request) -> None:
            if not request.app.state.config.token:
                raise HTTPException(403, "seat operations require an authenticated local owner")
            if not service._controller:
                raise HTTPException(409, "plugin daemon owner is unavailable")

        @router.get("/v1/plugins/seats", include_in_schema=False)
        def list_seats(request: Request):
            require_seat_owner(request)
            return _call(seats.list)

        @router.post("/v1/plugins/seats", include_in_schema=False)
        def enroll_seat(payload: SeatEnrollment, request: Request):
            require_seat_owner(request)
            return _call(seats.enroll, payload)

        @router.post("/v1/plugins/seats/provision", include_in_schema=False)
        async def provision_seat(payload: SeatProvision, request: Request):
            require_seat_owner(request)
            try:
                return await provisioner.create(payload.plugin_id, payload.artifact)
            except KeyError as exc:
                raise HTTPException(404, "plugin record unavailable") from exc
            except (PluginConflict, ContractError) as exc:
                raise HTTPException(409, str(exc)) from exc
            except OSError as exc:
                raise HTTPException(409, "The seat workspace or setup lock could not be prepared.") from exc

        @router.post("/v1/plugins/seats/{namespace}/transition", include_in_schema=False)
        def toggle_seat(namespace: str, payload: SeatToggle, request: Request):
            require_seat_owner(request)
            return _call(seats.begin, namespace, payload.enabled)

        @router.post("/v1/plugins/seats/{namespace}/finish", include_in_schema=False)
        def finish_seat(namespace: str, payload: SeatFinish, request: Request):
            require_seat_owner(request)
            return _call(seats.finish, namespace, payload.transition_id)

        @router.post("/v1/plugins/seats/{namespace}/introduction", include_in_schema=False)
        def acknowledge_introduction(namespace: str, payload: IntroductionSeen, request: Request):
            require_seat_owner(request)
            return _call(seats.acknowledge_introduction, namespace, payload.codex_session_id, payload.artifact)

    if workspaces is not None:
        @router.get("/v1/plugins/workspace-grants", include_in_schema=False)
        def list_workspace_requests(request: Request):
            require_seat_owner(request)
            return _call(workspaces.pending)

        @router.post("/v1/plugins/workspace-grants", include_in_schema=False)
        def arm_workspace(grant: WorkspaceGrant, request: Request):
            require_seat_owner(request)
            return _call(workspaces.arm, grant, now=now())

        @router.post("/v1/plugins/workspace-grants/{grant_id}/revoke", include_in_schema=False)
        def revoke_workspace(grant_id: str, request: Request):
            require_seat_owner(request)
            return _call(workspaces.revoke, grant_id)

    @router.get("/v1/plugins/health")
    def health():
        return service.posture()

    @router.get("/v1/plugins")
    def packages():
        return repo.package_list()

    @router.post("/v1/plugins/stage")
    def stage(payload: Stage):
        try:
            raw = base64.b64decode(payload.wheel, validate=True)
            inspect_wheel(raw, payload.filename)
        except (binascii.Error, ContractError) as exc:
            raise HTTPException(422, "invalid bounded wheel") from exc
        service._private_root()
        with TemporaryDirectory(prefix="upload-", dir=service.root) as tmp:
            path = Path(tmp) / payload.filename
            path.write_bytes(raw)
            return {"artifact": _call(service.stage_wheel, path, payload.provenance)}

    @router.post("/v1/plugins/stage-source")
    def stage_source(payload: StageSource):
        return {"artifact": _call(service.stage_source, **payload.model_dump())}

    @router.post("/v1/plugins/activate")
    def activate(payload: Approval):
        _call(repo.activate, payload.plugin_id, payload.artifact, expected=payload.expected,
              reviewed_capabilities=payload.reviewed_capabilities, now=now())
        return {"artifact": payload.artifact}

    @router.get("/v1/plugin-agents")
    def instances(project: Annotated[str | None, Query(max_length=120)] = None):
        rows = []
        for row in repo.instance_list():
            if project is not None and row["project"] != project:
                continue
            package = row.pop("package_json")
            rows.append({
                **row, "type": "Plugin",
                "display": json.loads(package)["manifest"]["display"],
                "admission": (
                    "paused" if row["paused"] else "configured"
                ),
            })
        return {"instances": rows, "alerts": repo.alerts(project=project)}

    @router.post("/v1/plugin-agents")
    def configure(payload: Instance):
        _call(repo.configure, payload.instance_id, payload.plugin_id, payload.project, payload.config, now=now())
        return {"instance_id": payload.instance_id}

    @router.post("/v1/plugin-agents/{instance}/grant")
    def grant(instance: str, payload: Grant):
        _call(repo.grant, instance, payload.project, payload.artifact, payload.providers, now=now())
        return {"instance_id": instance}

    @router.post("/v1/plugin-agents/{instance}/pause")
    async def pause(instance: str, payload: Pause):
        if not payload.paused and service.posture()["runner"] != "qualified":
            raise HTTPException(409, "plugin runner is unavailable")
        await asyncio.to_thread(_call, repo.set_paused, instance, payload.paused, now=now())
        service.wake()
        return {"paused": payload.paused}

    @router.post("/v1/plugin-agents/schedule-preview")
    def preview(payload: Schedule):
        if payload.timezone != "UTC":
            raise HTTPException(422, "only UTC schedules are supported")
        return {"upcoming": _call(Cron.parse, payload.expression).preview(now())}

    @router.put("/v1/plugin-agents/{instance}/schedule")
    async def schedule(instance: str, payload: Schedule):
        if payload.timezone != "UTC":
            raise HTTPException(422, "only UTC schedules are supported")
        next_times = await asyncio.to_thread(_call, repo.set_schedule, instance, payload.expression, now=now())
        service.wake()
        return {"upcoming": next_times}

    @router.post("/v1/plugin-agents/{instance}/runs")
    async def run(instance: str, payload: Manual):
        identifier = await asyncio.to_thread(_call, repo.manual, instance, payload.request_id, now=now())
        service.wake()
        return {"run_id": identifier}

    @router.get("/v1/plugin-agents/{instance}/runs")
    def history(instance: str):
        return {"runs": [_public(row) for row in repo.history(instance)]}

    @router.get("/v1/plugin-agents/{instance}/runs/{run_id}")
    def detail(instance: str, run_id: str):
        return _public(_call(repo.run_detail, instance, run_id))

    @router.post("/v1/plugin-agents/{instance}/alerts/{key}")
    def alert(instance: str, key: str, payload: AlertRead):
        _call(repo.read_alert, instance, key, payload.run_id, acknowledge=payload.acknowledge, now=now())
        return {"ok": True}

    app.include_router(router)
