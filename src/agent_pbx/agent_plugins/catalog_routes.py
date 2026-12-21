"""Loopback owner operations for catalog discovery and installation."""

from contextlib import nullcontext

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field

from ..auth import ClientPrincipal, require_global_controller
from .coordinator_tracks import CheckpointAcceptance, TrackDecision, TrackWake

from .catalogs import Catalogs, Kind
from .routes import Payload, _call, require_local_owner


class Repo(Payload):
    url: str = Field(max_length=200)


class Install(Repo):
    commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    entry_id: str = Field(max_length=80)


class ThemeSelection(Payload):
    entry_id: str | None = Field(max_length=80)


class Uninstall(Payload):
    plugin_id: str = Field(max_length=100)
    expected: str = Field(pattern=r"^[0-9a-f]{64}$")
    confirm: str = Field(max_length=100)


class ThemeUninstall(Payload):
    expected: str = Field(pattern=r"^[0-9a-f]{64}$")


class PackageActivation(Payload):
    plugin_id: str = Field(max_length=100)
    artifact: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected: str | None = Field(pattern=r"^[0-9a-f]{64}$")
    reviewed_capabilities: list[str] = Field(max_length=16)
    reviewed_managed_capabilities: list[str] = Field(max_length=16)


def register_catalog_routes(app, service, seats, campaigns, scheduler=None):
    catalogs = Catalogs(service.repository.db.path)
    router = APIRouter(prefix="/v1/catalogs", dependencies=[Depends(require_local_owner)])

    def roster(kind: Kind) -> dict:
        data = {"repositories": catalogs.list(kind)}
        if kind == "theme":
            return data | catalogs.themes()
        installed = service.repository.installed_packages()
        return data | {
            "installed": [
                {"id": row["plugin_id"], "artifact": row["digest"],
                 "wheel_sha256": row["wheel_sha256"], "manifest": row["package"]["manifest"],
                 "version": row["package"]["version"], "provenance": row["provenance"]}
                for row in installed
            ],
            "seats": seats.list() if seats else [],
        }

    @router.get("/{kind}", include_in_schema=False)
    def list_catalogs(kind: Kind):
        return roster(kind)

    @router.post("/{kind}/repositories", include_in_schema=False)
    def add(kind: Kind, request: Repo):
        try:
            _call(catalogs.refresh, kind, request.url, add=True)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return roster(kind)

    @router.post("/{kind}/repositories/refresh", include_in_schema=False)
    def refresh(kind: Kind, request: Repo):
        try:
            _call(catalogs.refresh, kind, request.url)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return roster(kind)

    @router.post("/{kind}/repositories/remove", include_in_schema=False)
    def remove(kind: Kind, request: Repo):
        try:
            _call(catalogs.remove, kind, request.url)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return roster(kind)

    @router.post("/{kind}/install", include_in_schema=False)
    def install(kind: Kind, request: Install):
        if kind == "theme":
            _call(catalogs.install_theme, request.url, request.commit, request.entry_id)
            return roster(kind)
        return _call(catalogs.stage_plugin, service, request.url, request.commit, request.entry_id)

    @router.post("/plugin/activate", include_in_schema=False)
    def activate_package(request: PackageActivation):
        with catalogs.lock:
            revision = _call(service.repository.inspect, request.artifact)
            provenance = revision["provenance"]
            source = provenance.get("catalog")
            if source is None:
                raise HTTPException(409, "Review the exact catalog package before activation.")
            entry = _call(catalogs.entry, "plugin", source["url"], source["commit"], request.plugin_id)
            if entry["wheel"]["sha256"] != revision["wheel_sha256"] or entry["source"] != {
                "url": provenance["origin"], "commit": provenance["commit"], "tag": source["tag"],
            }:
                raise HTTPException(409, "The reviewed catalog package has changed.")
            _call(service.repository.activate, request.plugin_id, request.artifact, expected=request.expected,
                  reviewed_capabilities=request.reviewed_capabilities,
                  reviewed_managed_capabilities=request.reviewed_managed_capabilities, now=int(service.clock()))
        return roster("plugin")

    @router.put("/theme/active", include_in_schema=False)
    def activate_theme(request: ThemeSelection):
        _call(catalogs.select_theme, request.entry_id)
        return roster("theme")

    @router.delete("/theme/{theme_id}", include_in_schema=False)
    def uninstall_theme(theme_id: str, request: ThemeUninstall):
        _call(catalogs.uninstall_theme, theme_id, request.expected)
        return roster("theme")

    if seats is not None:
        @router.post("/plugin/uninstall", include_in_schema=False)
        def uninstall_plugin(request: Uninstall):
            if request.confirm != request.plugin_id:
                raise HTTPException(422, "Confirm the exact plugin ID to purge its managed state.")
            with catalogs.lock:
                purge = (scheduler.purge_history() if scheduler and request.plugin_id == "agent-pbx.cron-scheduler"
                         else nullcontext())
                with purge:
                    wheel_hashes = _call(seats.uninstall, request.plugin_id, request.expected)
                for wheel in wheel_hashes:
                    (service.root / f"{wheel}.whl").unlink(missing_ok=True)
            return roster("plugin")

    if seats is not None and campaigns is not None:
        if campaigns.tracks is not None:
            path = "/plugin/seats/{namespace}/worksets"

            def workset_seat(namespace: str) -> dict:
                seat = next((row for row in seats.list() if row["namespace"] == namespace), None)
                if (seat is None or seat["agent_id"] != campaigns.tracks.director
                        or not campaigns.coordinator_allowed(seat["agent_id"], seat["codex_session_id"])):
                    raise HTTPException(404, "Managed coordinator work sets unavailable for this seat.")
                return seat

            def owner_identity(principal: ClientPrincipal = Depends(require_global_controller)) -> str:
                if principal.token_id is None:
                    raise HTTPException(403, "Authenticated local owner required.")
                return principal.token_id

            @router.get(path, include_in_schema=False)
            def tracked_work(namespace: str, _owner: str = Depends(owner_identity)):
                seat = workset_seat(namespace)
                return {"tracks": campaigns.tracks.dashboard(seat["codex_session_id"])}

            @router.post(path + "/{campaign_id}/decision", include_in_schema=False)
            def decide_work(namespace: str, campaign_id: str, request: TrackDecision,
                            owner: str = Depends(owner_identity)):
                seat = workset_seat(namespace)
                return _call(campaigns.tracks.decision, seat["codex_session_id"], campaign_id, request, owner)

            @router.post(path + "/{campaign_id}/{checkpoint}/accept", include_in_schema=False)
            def accept_work(namespace: str, campaign_id: str, checkpoint: str, request: CheckpointAcceptance,
                            owner: str = Depends(owner_identity)):
                seat = workset_seat(namespace)
                return _call(campaigns.tracks.accept, seat["codex_session_id"], campaign_id, checkpoint, request, owner)

            @router.post(path + "/wake", include_in_schema=False)
            def wake_work(namespace: str, request: TrackWake, owner: str = Depends(owner_identity)):
                seat = workset_seat(namespace)
                return _call(campaigns.tracks.wake, seat["codex_session_id"], owner, request, campaigns.messaging.delivery)

        @router.get("/plugin/seats/{namespace}/acceptance", include_in_schema=False)
        def acceptance(namespace: str):
            seat = next((row for row in seats.list() if row["namespace"] == namespace), None)
            if seat is None or "campaign_handoff" not in seat["capabilities"]:
                raise HTTPException(404, "Acceptance view unavailable for this seat.")
            result = {"campaigns": campaigns.acceptance(seat["agent_id"], seat["codex_session_id"])}
            if (campaigns.tracks is not None and seat["agent_id"] == campaigns.tracks.director
                    and campaigns.coordinator_allowed(seat["agent_id"], seat["codex_session_id"])):
                result["tracked_work_sets"] = True
            return result

    app.include_router(router)
    from .storefront import register_storefront
    from .storefront_descriptions import source_descriptions

    def description(request: Install):
        entry = _call(catalogs.entry, "plugin", request.url, request.commit, request.entry_id)
        return source_descriptions(entry)

    register_storefront(app, roster=roster, install=install, activate=activate_package,
                        description=description,
                        uninstall=uninstall_plugin if seats is not None else None,
                        install_model=Install, activation_model=PackageActivation, uninstall_model=Uninstall)
