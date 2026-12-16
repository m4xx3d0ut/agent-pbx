"""Exact WorkerBee project grants for owner-local plugin Agents."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from dataclasses import asdict, dataclass
from uuid import UUID

from ..agent_messaging import MessagingIdentity
from ..persistence.transactions import begin_immediate
from ..workerbee_gateway import WorkerBeeGatewayProxy
from .contracts import ContractError, encode, text
from .continuations import Thread
from .repository import PluginConflict
from .seats import PluginSeats


REVIEW_TOOLS = frozenset({
    "workerbee_v1_capabilities", "workerbee_v1_session_start",
    "workerbee_v1_image_build", "workerbee_v1_manifest_prepare",
    "workerbee_v1_manifest_validate", "workerbee_v1_manifest_deploy_local",
    "workerbee_v1_project_status", "workerbee_v1_project_stop",
})


@dataclass(frozen=True)
class WorkspaceGrant:
    grant_id: str
    requester: Thread
    project_id: str
    route_revision: int
    runtime_fingerprint: str
    provider_artifact_sha256: str
    transport_identity_sha256: str
    tools: list[str]
    expires_at: int

    def __post_init__(self) -> None:
        if str(UUID(self.grant_id)) != self.grant_id or str(UUID(self.project_id)) != self.project_id:
            raise ContractError("expected canonical project and grant IDs")
        if type(self.route_revision) is not int or self.route_revision < 1:
            raise ContractError("expected an approved project route revision")
        for value in (self.runtime_fingerprint, self.provider_artifact_sha256, self.transport_identity_sha256):
            if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value):
                raise ContractError("expected exact runtime, artifact and transport digests")
        if (
            not isinstance(self.tools, list) or not self.tools
            or any(not isinstance(item, str) or item not in REVIEW_TOOLS for item in self.tools)
            or len(set(self.tools)) != len(self.tools)
        ):
            raise ContractError("expected a bounded, reviewed local-deploy tool set")
        if type(self.expires_at) is not int or self.expires_at <= 0:
            raise ContractError("invalid project grant expiry")


class PluginWorkspaces:
    def __init__(self, seats: PluginSeats, projects):
        self.seats = seats
        self.projects = projects
        seats.can_stop = self.can_stop
        self.proxies = {str(key): WorkerBeeGatewayProxy(service.gateway) for key, service in projects.by_id.items()}
        with seats.repository.db.managed() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS plugin_workspace_grants (
                    id TEXT PRIMARY KEY, agent_id TEXT NOT NULL, project_id TEXT NOT NULL, spec TEXT NOT NULL,
                    state TEXT NOT NULL, binding_id TEXT, lease_id TEXT
                );
                CREATE UNIQUE INDEX IF NOT EXISTS plugin_workspace_current
                ON plugin_workspace_grants(agent_id)
                WHERE state IN ('preparing','active','retiring');
            """)
        for service in projects.by_id.values():
            service.delegated_binding = self.permits_binding
            service.delegated_lease = self.permits_lease

    def can_stop(self, agent_id: str) -> bool:
        with self.seats.repository.db.managed() as db:
            current = db.execute(
                """SELECT 1 FROM plugin_workspace_grants WHERE agent_id=?
                   AND state IN ('preparing','active','retiring')""", (agent_id,),
            ).fetchone()
        return current is None

    def _project(self, spec: dict):
        service = self.projects.by_id.get(UUID(spec["project_id"]))
        if service is None:
            raise PluginConflict("the reviewed project is not configured")
        route = service.cutover.project_route()
        runtime = service.registry.selected()
        if (
            route is None or runtime is None or runtime.backend != "oss" or route.runtime != runtime
            or route.revision != spec["route_revision"] or runtime.fingerprint != spec["runtime_fingerprint"]
            or route.transport_identity_sha256 != spec["transport_identity_sha256"]
            or route.runtime_project != service.namespace
            or service.edge.qualification("oss")["artifact_sha256"] != spec["provider_artifact_sha256"]
        ):
            raise PluginConflict("the reviewed OSS project route or provider changed")
        return service, runtime

    def _admitted_seat(self, requester: dict) -> bool:
        return self.seats.has_capability(requester["agent"], requester["session"], "project_workspace")

    def _row(self, db, grant_id: str) -> dict:
        row = db.execute("SELECT * FROM plugin_workspace_grants WHERE id=?", (grant_id,)).fetchone()
        if row is None:
            raise KeyError(grant_id)
        return dict(row)

    def request(self, grant_id: str, project_id: str, reason: str, actor: MessagingIdentity) -> dict:
        if str(UUID(grant_id)) != grant_id or str(UUID(project_id)) != project_id:
            raise ContractError("expected canonical project and request IDs")
        requester = asdict(Thread(actor.agent_id, actor.session_id))
        if not actor.credential_id or not self._admitted_seat(requester):
            raise PluginConflict("project request requires an active managed plugin seat")
        if UUID(project_id) not in self.projects.by_id:
            raise PluginConflict("the requested project is not configured for owner review")
        spec = {"requester": requester, "project_id": project_id, "reason": text(reason, 600)}
        payload = encode(spec).decode()
        with self.seats.repository.db.managed() as db:
            begin_immediate(db)
            db.execute(
                """INSERT OR IGNORE INTO plugin_workspace_grants(id,agent_id,project_id,spec,state)
                   VALUES (?,?,?,?,'requested')""",
                (grant_id, actor.agent_id, project_id, payload),
            )
            saved = self._row(db, grant_id)
            prior = json.loads(saved["spec"])
            if (
                prior["requester"] != requester or prior["project_id"] != project_id
                or (saved["state"] == "requested" and saved["spec"] != payload)
            ):
                raise PluginConflict("request ID is already bound to a different project intent")
        return self._public(saved)

    def pending(self) -> list[dict]:
        with self.seats.repository.db.managed() as db:
            return [
                self._public(dict(row)) | json.loads(row["spec"])
                for row in db.execute("SELECT * FROM plugin_workspace_grants WHERE state='requested' LIMIT 100")
            ]

    def arm(self, grant: WorkspaceGrant, *, now: int) -> dict:
        spec = asdict(grant)
        if not now < grant.expires_at <= now + 3600 or not self._admitted_seat(spec["requester"]):
            raise PluginConflict("workspace grant requires a current plugin seat and a short deadline")
        self._project(spec)
        encoded = encode(spec, maximum=8192).decode()
        with self.seats.repository.db.managed() as db:
            begin_immediate(db)
            db.execute(
                """INSERT OR IGNORE INTO plugin_workspace_grants(id,agent_id,project_id,spec,state)
                   VALUES (?,?,?,?,'approved')""",
                (grant.grant_id, grant.requester.agent, grant.project_id, encoded),
            )
            row = self._row(db, grant.grant_id)
            if row["state"] == "requested":
                prior = json.loads(row["spec"])
                if any(prior[key] != spec[key] for key in ("requester", "project_id")):
                    raise PluginConflict("reviewed project grant differs from its request")
                db.execute("UPDATE plugin_workspace_grants SET spec=?,state='approved' WHERE id=?",
                           (encoded, grant.grant_id))
                row = self._row(db, grant.grant_id)
            elif row["spec"] != encoded:
                raise PluginConflict("grant ID already belongs to different project authority")
        return self._public(row)

    def _authorized(self, grant_id: str, actor: MessagingIdentity, now: int) -> tuple[dict, dict]:
        if not actor.credential_id:
            raise ContractError("project workspace requires a scoped Agent credential")
        with self.seats.repository.db.managed() as db:
            row = self._row(db, grant_id)
        spec = json.loads(row["spec"])
        if (
            spec["requester"] != asdict(Thread(actor.agent_id, actor.session_id))
            or now + 30 >= spec.get("expires_at", 0) or not self._admitted_seat(spec["requester"])
        ):
            raise PluginConflict("project workspace requires the current reviewed seat and deadline")
        return row, spec

    @staticmethod
    def _binding_readback(service, lease_id: str, binding_id: str) -> None:
        with service.registry.admission("gateway_auth", lease_id=lease_id, binding_id=binding_id):
            service.gateway.current_binding(lease_id)

    def activate(self, grant_id: str, actor: MessagingIdentity, *, clock=time.time) -> dict:
        now = int(clock())
        row, spec = self._authorized(grant_id, actor, now)
        service, runtime = self._project(spec)
        if row["state"] == "active":
            self._binding_readback(service, row["lease_id"], row["binding_id"])
            return self._public(row)
        if row["state"] != "approved":
            raise PluginConflict("workspace grant requires owner reconciliation")
        checkout = str(service.scope.source_root)
        policy = service.gateway.workspace_policy.resolve_path_domain(
            agent_id=actor.agent_id, source_root=checkout,
        )
        access = service.gateway.effect_access.get_profile(actor.agent_id, selected_backend="oss")
        if (
            access["effective_profile"] != "local-deploy" or access["source_mode"] != "native-direct"
            or access.get("source_mode_constrained") or access["execution_lane"] != "interactive-gateway"
        ):
            raise PluginConflict("seat lacks the approved OSS native-direct local-deploy profile")
        try:
            with self.seats.repository.db.managed() as db:
                begin_immediate(db)
                changed = db.execute(
                    "UPDATE plugin_workspace_grants SET state='preparing' WHERE id=? AND state='approved'",
                    (grant_id,),
                ).rowcount
                if not changed:
                    raise PluginConflict("another request is preparing the workspace")
        except sqlite3.IntegrityError as exc:
            raise PluginConflict("retire the current plugin project before opening another") from exc

        with service.registry.admission("prepare_workerbee_workspace"):
            self._project(spec)
            binding = service.workspaces.prepare(
                runtime=runtime, project=service.namespace, source_root=checkout,
                include_paths=(), source_mode="native-direct", allowed_host_root=policy.allowed_host_root,
                workspace_policy_digest=policy.policy_digest,
            )
        if (binding.project, binding.source_root, binding.source_mode) != (
            service.namespace, checkout, "native-direct",
        ):
            raise PluginConflict("prepared binding differs from the reviewed project and checkout")
        with self.seats.repository.db.managed() as db:
            db.execute(
                "UPDATE plugin_workspace_grants SET binding_id=? WHERE id=? AND state='preparing'",
                (binding.binding_id, grant_id),
            )
        lease, _secret = service.gateway.issue(
            agent_id=actor.agent_id, codex_session_id=actor.session_id, profile="local-deploy",
            workspace_binding_id=binding.binding_id, ttl_seconds=spec["expires_at"] - int(clock()),
        )
        with self.seats.repository.db.managed() as db:
            db.execute(
                "UPDATE plugin_workspace_grants SET lease_id=? WHERE id=? AND state='preparing'",
                (lease.lease_id, grant_id),
            )
        if not set(spec["tools"]).issubset(lease.allowed_tools):
            service.gateway.revoke(lease.lease_id)
            with self.seats.repository.db.managed() as db:
                db.execute(
                    "UPDATE plugin_workspace_grants SET state='revoked' WHERE id=? AND state='preparing'",
                    (grant_id,),
                )
            raise PluginConflict("the OSS peer did not advertise every reviewed project tool")
        self._binding_readback(service, lease.lease_id, binding.binding_id)
        with self.seats.repository.db.managed() as db:
            db.execute(
                "UPDATE plugin_workspace_grants SET state='active' WHERE id=? AND state='preparing'",
                (grant_id,),
            )
            row = self._row(db, grant_id)
        return self._public(row)

    def permits_binding(self, project_id: UUID, agent_id: str, binding_id: str) -> bool:
        with self.seats.repository.db.managed() as db:
            row = db.execute(
                """SELECT spec FROM plugin_workspace_grants WHERE agent_id=? AND project_id=?
                   AND binding_id=? AND state IN ('preparing','active')""",
                (agent_id, str(project_id), binding_id),
            ).fetchone()
        if row is None:
            return False
        spec = json.loads(row["spec"])
        return time.time() < spec["expires_at"] and self._admitted_seat(spec["requester"])

    def permits_lease(self, project_id: UUID, lease, binding) -> bool:
        with self.seats.repository.db.managed() as db:
            row = db.execute(
                """SELECT spec FROM plugin_workspace_grants WHERE agent_id=? AND project_id=?
                   AND binding_id=? AND lease_id=? AND state IN ('preparing','active')""",
                (lease.agent_id, str(project_id), binding.binding_id, lease.lease_id),
            ).fetchone()
        if row is None:
            return False
        spec = json.loads(row["spec"])
        thread = asdict(Thread(lease.agent_id, lease.codex_session_id))
        return spec["requester"] == thread and time.time() < spec["expires_at"] and self._admitted_seat(thread)

    def lease_references(self, project_id: UUID) -> dict[str, str]:
        with self.seats.repository.db.managed() as db:
            rows = db.execute(
                """SELECT agent_id,lease_id,spec FROM plugin_workspace_grants
                   WHERE project_id=? AND state='active' AND lease_id IS NOT NULL""",
                (str(project_id),),
            ).fetchall()
        references = {}
        for row in rows:
            spec = json.loads(row["spec"])
            if time.time() < spec["expires_at"] and self._admitted_seat(spec["requester"]):
                references[row["agent_id"]] = row["lease_id"]
        return references

    async def call(self, grant_id: str, actor: MessagingIdentity, tool: str, arguments: dict) -> dict:
        row, spec = self._authorized(grant_id, actor, int(time.time()))
        if row["state"] != "active" or tool not in spec["tools"]:
            raise PluginConflict("tool is outside the active reviewed project workspace")
        service, _ = self._project(spec)
        lease = service.gateway.load(row["lease_id"])
        if (lease.agent_id, lease.codex_session_id, lease.workspace_binding_id, lease.profile) != (
            actor.agent_id, actor.session_id, row["binding_id"], "local-deploy",
        ):
            raise PluginConflict("project lease no longer matches the reviewed plugin scope")
        result = await self.proxies[row["project_id"]].call_tool(lease, tool, arguments)
        return result.model_dump(mode="json")

    def revoke(self, grant_id: str) -> dict:
        with self.seats.repository.db.managed() as db:
            begin_immediate(db)
            row = self._row(db, grant_id)
            if row["state"] == "preparing":
                raise PluginConflict("workspace preparation has an unsettled receipt")
            if row["state"] == "revoked":
                return self._public(row)
            if row["state"] in {"approved", "requested"}:
                db.execute("UPDATE plugin_workspace_grants SET state='revoked' WHERE id=?", (grant_id,))
                return self._public(self._row(db, grant_id))
            db.execute("UPDATE plugin_workspace_grants SET state='retiring' WHERE id=?", (grant_id,))
        if row["lease_id"]:
            service = self.projects.by_id[UUID(row["project_id"])]
            service.gateway.revoke(row["lease_id"])
        with self.seats.repository.db.managed() as db:
            db.execute("UPDATE plugin_workspace_grants SET state='revoked' WHERE id=?", (grant_id,))
            return self._public(self._row(db, grant_id))

    @staticmethod
    def _public(row: dict) -> dict:
        return {key: row[key] for key in ("id", "agent_id", "project_id", "state", "binding_id", "lease_id")}
