"""TUI actions and readback for the daemon-owned WorkerBee selector."""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from hashlib import sha256
import json
from typing import Any
from uuid import UUID
from urllib.parse import quote

import httpx
from textual.widgets import TextArea

from ...client import auth_headers
from ...workerbee_mcp import WorkerBeeMcpPreflight
from ...workerbee_project_route import project_namespace
from ..screens import WorkerBeeSwitchConfirmScreen
from ._base import TUIController


class WorkerBeeLaunchPreflightError(RuntimeError):
    """WorkerBee rejected launch preparation before Codex was changed."""

    def __init__(
        self,
        *,
        agent_id: str,
        phase: str,
        code: str,
        message: str,
        remediation: str = "",
        status_code: int | None = None,
    ) -> None:
        self.agent_id = agent_id
        self.phase = phase
        self.code = code
        self.message = message
        self.remediation = remediation
        self.status_code = status_code
        detail = f"{code}: {message}" if code else message
        if remediation:
            detail = f"{detail} Remediation: {remediation}"
        super().__init__(
            f"WorkerBee {phase} preflight failed for {agent_id}: {detail} "
            "No Codex process was started or replaced."
        )

    @classmethod
    def from_response(
        cls,
        response: httpx.Response,
        *,
        agent_id: str,
        phase: str,
    ) -> WorkerBeeLaunchPreflightError:
        status_code = int(response.status_code)
        code = f"WORKERBEE_HTTP_{status_code}"
        message = f"WorkerBee returned HTTP {status_code}."
        remediation = ""
        try:
            payload = response.json()
        except (TypeError, ValueError):
            payload = None
        detail = payload.get("detail") if isinstance(payload, dict) else None
        if isinstance(detail, dict):
            code = str(detail.get("code") or code).strip() or code
            message = str(detail.get("message") or message).strip() or message
            remediation = str(detail.get("remediation") or "").strip()
        elif isinstance(detail, str) and detail.strip():
            message = detail.strip()
        return cls(
            agent_id=agent_id,
            phase=phase,
            code=code,
            message=message,
            remediation=remediation,
            status_code=status_code,
        )


_RUNTIME_ID_FIELDS = ("backend", "instance_id", "generation", "fingerprint")


def runtime_identity(runtime: dict[str, Any]) -> tuple:
    return tuple(runtime.get(field) for field in _RUNTIME_ID_FIELDS)


@dataclass(frozen=True, slots=True)
class ProjectRouteReview:
    agent_id: str
    selection_generation: int
    project_id: str
    revision: int
    selected_identity: tuple
    transport_sha256: str


_project_rebind: ContextVar[ProjectRouteReview | None] = ContextVar(
    "workerbee_project_rebind", default=None
)


def transaction_digest(transaction: dict[str, Any]) -> str:
    return sha256(
        json.dumps(
            transaction, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
    ).hexdigest()


class WorkerBeeSelectorController(TUIController[Any]):
    async def _read_agent_route(
        self, agent_id: str, *, required: bool = False
    ) -> dict[str, Any] | None:
        cached = self.workerbee_status_by_agent.get(agent_id) or {}
        required = required or bool(
            (cached.get("selected_runtime") or {}).get("project_id")
        )
        response = await self.api_client().get(
            f"/v2/agents/{quote(agent_id, safe='')}/workerbee/route",
            headers=auth_headers(self.token),
            timeout=15,
        )
        if response.status_code == 404 and not required:
            return None
        if response.status_code >= 400:
            raise WorkerBeeLaunchPreflightError.from_response(
                response, agent_id=agent_id, phase="project route"
            )
        row = response.json()
        if row.get("agent_id") != agent_id or row.get("scope") not in (
            "default",
            "project",
        ):
            raise ValueError("The daemon returned an invalid WorkerBee project scope.")
        if row["scope"] == "default":
            if required:
                raise ValueError("The reviewed WorkerBee project scope is unavailable.")
            return None
        project_id = UUID(row["project_id"])
        if str(project_id) != row["project_id"] or row.get(
            "runtime_project"
        ) != project_namespace(project_id):
            raise ValueError("The daemon returned a non-canonical project identity.")
        return row

    def _require_focus(self, agent_id: str | None, generation: int) -> None:
        if (
            self.selected_agent_id != agent_id
            or self.agent_selection_generation != generation
        ):
            raise ValueError("Agent focus changed. Open a fresh WorkerBee review.")

    async def _focused_route(self):
        agent_id, generation = self.selected_agent_id, self.agent_selection_generation
        route = await self._read_agent_route(agent_id) if agent_id else None
        self._require_focus(agent_id, generation)
        return agent_id, generation, route

    def _route_review(
        self, agent_id: str, generation: int, row: dict[str, Any]
    ) -> ProjectRouteReview:
        selected = row.get("selected") or {}
        revision = row.get("revision")
        transport = row.get("transport_identity_sha256")
        if (
            row.get("admission", {}).get("admission") != "open"
            or type(revision) is not int
            or revision < 1
            or not all(runtime_identity(selected))
            or not transport
        ):
            raise ValueError(
                "The WorkerBee project route is held or has no verified peer."
            )
        return ProjectRouteReview(
            agent_id,
            generation,
            row["project_id"],
            revision,
            runtime_identity(selected),
            transport,
        )

    def _store_project_review(
        self, focus: ProjectRouteReview, action: str, transaction: dict[str, Any]
    ) -> None:
        self._project_review = (focus, action, transaction_digest(transaction))
        self.push_screen(
            WorkerBeeSwitchConfirmScreen(transaction=transaction, action=action)
        )

    async def _confirm_project_review(
        self, transaction: dict[str, Any], action: str
    ) -> ProjectRouteReview:
        pending = getattr(self, "_project_review", None)
        if pending is None or (pending[1], pending[2]) != (
            action,
            transaction_digest(transaction),
        ):
            raise ValueError("WorkerBee review is stale. Open a fresh preview.")
        self._project_review = None
        focus = pending[0]
        self._require_focus(focus.agent_id, focus.selection_generation)
        route = await self._read_agent_route(focus.agent_id)
        self._require_focus(focus.agent_id, focus.selection_generation)
        if (
            route is None
            or self._route_review(focus.agent_id, focus.selection_generation, route)
            != focus
        ):
            raise ValueError(
                "The reviewed WorkerBee project, revision or peer changed."
            )
        return focus

    async def _preview_project_switch(self, agent_id, generation, route, target):
        focus = self._route_review(agent_id, generation, route)
        if target not in route.get("targets", []):
            raise ValueError("The project has no qualified peer for this backend.")
        response = await self.api_client().post(
            f"/v1/projects/{focus.project_id}/workerbee/route/preview",
            json={"backend": target, "revision": focus.revision},
            headers=auth_headers(self.token),
            timeout=60,
        )
        response.raise_for_status()
        self._require_focus(agent_id, generation)
        record = response.json()
        if (
            record.get("project_id") != focus.project_id
            or record.get("source_revision") != focus.revision
            or record.get("source") != route["selected"]
            or record.get("source_transport_sha256") != focus.transport_sha256
            or record.get("phase") != "previewed"
            or not record.get("transaction_id")
            or not record.get("preview_token")
            or record.get("target", {}).get("backend") != target
            or not all(runtime_identity(record["target"]))
            or not record.get("target_transport_sha256")
        ):
            raise ValueError(
                "The daemon preview differs from the reviewed WorkerBee project route."
            )
        display = {
            **record,
            "before": record["source"],
            "target_runtime": record["target"],
            "target": target,
            "agent_id": agent_id,
        }
        self._store_project_review(focus, "project", display)

    async def apply_workerbee_project_switch(
        self, transaction: dict[str, Any], *, confirmation: str
    ) -> None:
        if confirmation.strip() != f"switch {transaction.get('target')}":
            self.notify(
                "WorkerBee switch confirmation did not match.", severity="warning"
            )
            return
        try:
            focus = await self._confirm_project_review(transaction, "project")
            response = await self.api_client().post(
                f"/v1/projects/{focus.project_id}/workerbee/route/apply",
                json={
                    "transaction_id": transaction["transaction_id"],
                    "preview_token": transaction["preview_token"],
                    "revision": focus.revision,
                    "confirm_backend": transaction["target"],
                },
                headers=auth_headers(self.token),
                timeout=240,
            )
            response.raise_for_status()
            result = response.json()
            phase = result.get("phase")
            expected_revision = focus.revision + (phase == "verified")
            if (
                phase not in {"verified", "verified_noop"}
                or result.get("revision") != expected_revision
                or result.get("project_id") != focus.project_id
                or result.get("transaction_id") != transaction["transaction_id"]
                or result.get("target") != transaction["target_runtime"]
                or result.get("target_transport_sha256")
                != transaction["target_transport_sha256"]
            ):
                raise ValueError(
                    "The scoped switch did not return the exact reviewed result."
                )
        except Exception as exc:
            self.notify(f"WorkerBee project switch failed: {exc}", severity="error")
            return
        stale = [
            key
            for key, status in self.workerbee_status_by_agent.items()
            if key == focus.agent_id
            or (status.get("selected_runtime") or {}).get("project_id")
            == focus.project_id
        ]
        for key in stale:
            self.workerbee_status_by_agent.pop(key, None)
        self.notify(
            f"{focus.agent_id} WorkerBee route revision {expected_revision}. "
            + (
                "Rebind the session explicitly to use the new peer."
                if phase == "verified"
                else "The peer is unchanged."
            )
        )
        if self.agent_selection_is_current(focus.agent_id, focus.selection_generation):
            await self.load_workerbee_status(
                focus.agent_id, selection_generation=focus.selection_generation
            )

    async def preview_workerbee_rebind(self) -> None:
        try:
            agent_id, generation, route = await self._focused_route()
            if route is None:
                self.notify(
                    "Select an Agent with an explicit WorkerBee project route.",
                    severity="warning",
                )
                return
            focus = self._route_review(agent_id, generation, route)
            display = {
                "agent_id": agent_id,
                "project_id": focus.project_id,
                "source_revision": focus.revision,
                "before": route["selected"],
                "target_runtime": route["selected"],
                "target": route["selected"]["backend"],
                "target_transport_sha256": focus.transport_sha256,
            }
            self._store_project_review(focus, "rebind", display)
        except Exception as exc:
            self.notify(f"WorkerBee rebind review failed: {exc}", severity="error")

    async def apply_workerbee_rebind(
        self, transaction: dict[str, Any], *, confirmation: str
    ) -> None:
        if confirmation.strip() != f"rebind {transaction.get('agent_id')}":
            self.notify(
                "WorkerBee rebind confirmation did not match.", severity="warning"
            )
            return
        try:
            focus = await self._confirm_project_review(transaction, "rebind")
            response = await self.api_client().get(
                "/v1/agents",
                params={"include_hidden": "true"} if self.show_hidden_agents else None,
                headers=auth_headers(self.token),
                timeout=15,
            )
            response.raise_for_status()
            agent = next(
                (row for row in response.json() if row.get("agent_id") == focus.agent_id),
                None,
            )
            self._require_focus(focus.agent_id, focus.selection_generation)
            if agent is None or not isinstance(agent.get("metadata"), dict):
                raise ValueError(
                    "The current Agent details are unavailable. Refresh and open a fresh review."
                )
            self.agents[focus.agent_id] = agent
            token = _project_rebind.set(focus)
            try:
                restarted = await self.restart_tmux_codex_session(focus.agent_id)
            finally:
                _project_rebind.reset(token)
        except Exception as exc:
            self.notify(f"WorkerBee rebind failed: {exc}", severity="error")
            return
        if restarted and self.agent_selection_is_current(
            focus.agent_id, focus.selection_generation
        ):
            await self.load_workerbee_status(
                focus.agent_id, selection_generation=focus.selection_generation
            )

    async def _read_selector(self) -> dict[str, Any]:
        response = await self.api_client().get(
            "/v1/workerbee/switch",
            headers=auth_headers(self.token),
            timeout=15,
        )
        response.raise_for_status()
        return response.json()

    async def _governed_workerbee_preflight(self) -> WorkerBeeMcpPreflight | None:
        agent, generation = self.selected_agent_id, self.agent_selection_generation
        try:
            route = await self._read_agent_route(agent) if agent else None
            view = route if route is not None else await self._read_selector()
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return None
            view = {}
        except Exception:
            view = {}
        if (
            self.selected_agent_id != agent
            or self.agent_selection_generation != generation
        ):
            return WorkerBeeMcpPreflight(
                code="WORKERBEE_FOCUS_CHANGED",
                ready=False,
                message="Agent focus changed.",
                remediation="Refresh the selected Agent.",
            )
        if view.get("admission", {}).get("admission") == "legacy":
            return None
        selected = view.get("selected") or {}
        gate = view.get("admission") or {}
        project_id = view.get("project_id")
        key = (view.get("revision"), *runtime_identity(selected))
        if project_id:
            observed = getattr(self, "_workerbee_project_identities", {})
            if observed.get(project_id) != key or gate.get("admission") != "open":
                stale = [
                    agent
                    for agent, status in self.workerbee_status_by_agent.items()
                    if (status.get("selected_runtime") or {}).get("project_id")
                    == project_id
                ]
                for agent in stale:
                    self.workerbee_status_by_agent.pop(agent, None)
                self.workerbee_project_visibility = None
            observed[project_id] = key
            self._workerbee_project_identities = observed
        else:
            if (
                key != getattr(self, "_workerbee_selector_identity", None)
                or gate.get("admission") != "open"
            ):
                for agent, status in list(self.workerbee_status_by_agent.items()):
                    if not (status.get("selected_runtime") or {}).get("project_id"):
                        self.workerbee_status_by_agent.pop(agent, None)
                self.workerbee_project_visibility = None
            self._workerbee_selector_identity = key
        result = WorkerBeeMcpPreflight(
            code="WORKERBEE_DAEMON_OWNED" if view else "WORKERBEE_SELECTOR_UNAVAILABLE",
            ready=False,
            message="The daemon owns backend probes."
            if view
            else "The daemon selector could not be read.",
            remediation="Review daemon selector posture and the selected Agent's gateway evidence.",
        )
        self.workerbee_mcp_preflight = result
        self.workerbee_backend_provenance = None
        detail = self.query_one_or_none("#workerbee-detail", TextArea)
        if detail is not None:
            lines = [
                f"Selected: {selected.get('backend', '-')} g{selected.get('generation', '-')} "
                f"instance {selected.get('instance_id', '-')}",
                f"Observation: {view.get('observation_state', 'unavailable')}",
                f"Admission: {gate.get('admission', 'unavailable')} {gate.get('reason', '')}".rstrip(),
                result.message,
            ]
            if project_id:
                lines.insert(
                    0,
                    f"Project {project_id} · route revision {view.get('revision', '-')}",
                )
            detail.text = "\n".join(lines)
        return result

    async def prepare_workerbee_gateway_launch(
        self,
        *,
        agent_id: str,
        project: str,
        codex_session_id: str,
        profile: str,
        source_root: str | None = None,
    ) -> dict[str, Any] | None:
        """Prepare one exact backend workspace and a one-time launch lease."""

        try:
            approval = _project_rebind.get()
            if approval is not None:
                if approval.agent_id != agent_id:
                    raise ValueError(
                        "This restart is outside the approved WorkerBee rebind Agent."
                    )
                self._require_focus(agent_id, approval.selection_generation)
            scoped = await self._read_agent_route(
                agent_id, required=approval is not None
            )
            expected = {}
            if scoped is not None:
                current = self._route_review(
                    agent_id, self.agent_selection_generation, scoped
                )
                expected = {
                    "expected_project_id": current.project_id,
                    "expected_route_revision": current.revision,
                }
                if approval is not None:
                    self._require_focus(agent_id, approval.selection_generation)
                    if current != approval:
                        raise ValueError("The approved WorkerBee rebind route changed.")
                runtime_posture = scoped
            else:
                runtime_response = await self.api_client().get(
                    "/v2/workerbee/runtime",
                    headers=auth_headers(self.token),
                    timeout=30,
                )
                if runtime_response.status_code == 404:
                    return None
                if runtime_response.status_code >= 400:
                    raise WorkerBeeLaunchPreflightError.from_response(
                        runtime_response,
                        agent_id=agent_id,
                        phase="runtime discovery",
                    )
                runtime_posture = runtime_response.json()
                if not isinstance(runtime_posture, dict):
                    return None
            gate = runtime_posture.get("admission") or {}
            if gate.get("admission") not in (None, "open", "legacy"):
                raise WorkerBeeLaunchPreflightError(
                    agent_id=agent_id,
                    phase="runtime discovery",
                    code="WORKERBEE_CUTOVER_CLOSED",
                    message="The WorkerBee selector is held.",
                    remediation="Review the daemon selector gate before preparing a workspace.",
                )
            if not (
                isinstance(runtime_posture.get("selected"), dict)
                or runtime_posture.get("bootstrap_available") is True
            ):
                return None
            workspace_payload: dict[str, object] = {
                "project": scoped["runtime_project"] if scoped is not None else project,
                "source_root": source_root,
                **expected,
            }
            workspace_response = await self.api_client().post(
                f"/v2/agents/{quote(agent_id, safe='')}/workerbee/workspaces",
                json=workspace_payload,
                headers=auth_headers(self.token),
                timeout=330,
            )
            if workspace_response.status_code == 404 and scoped is None:
                return None
            if workspace_response.status_code >= 400:
                raise WorkerBeeLaunchPreflightError.from_response(
                    workspace_response,
                    agent_id=agent_id,
                    phase="workspace staging",
                )
            workspace_response.raise_for_status()
            workspace = workspace_response.json()
            if approval is not None:
                self._require_focus(agent_id, approval.selection_generation)
            lease_response = await self.api_client().post(
                f"/v2/agents/{quote(agent_id, safe='')}/workerbee/leases",
                json={
                    "codex_session_id": codex_session_id,
                    "profile": profile,
                    "workspace_binding_id": workspace.get("binding_id"),
                    **expected,
                },
                headers=auth_headers(self.token),
                timeout=30,
            )
            if lease_response.status_code >= 400:
                raise WorkerBeeLaunchPreflightError.from_response(
                    lease_response,
                    agent_id=agent_id,
                    phase="gateway lease",
                )
            lease_response.raise_for_status()
            binding = lease_response.json()
            if approval is not None:
                self._require_focus(agent_id, approval.selection_generation)
        except WorkerBeeLaunchPreflightError:
            raise
        except Exception as exc:
            raise RuntimeError(
                f"WorkerBee launch preflight failed for {agent_id}: {exc}. "
                "No Codex process was started or replaced."
            ) from exc
        if not isinstance(binding, dict) or not isinstance(workspace, dict):
            raise RuntimeError("WorkerBee runtime binding returned invalid data")
        lease = binding.get("lease") if isinstance(binding.get("lease"), dict) else {}
        if not (
            str(workspace.get("binding_id") or "").strip()
            and str(binding.get("gateway_url") or "").strip()
            and str(binding.get("token") or "").strip()
            and str(lease.get("lease_id") or "").strip()
        ):
            raise RuntimeError("WorkerBee runtime binding response is incomplete")
        if scoped is not None and (
            lease.get("project_id") != current.project_id
            or lease.get("route_revision") != current.revision
            or (
                lease.get("backend"),
                lease.get("backend_instance_id"),
                lease.get("backend_generation"),
                lease.get("backend_fingerprint"),
            )
            != current.selected_identity
            or lease.get("workspace_binding_id") != workspace["binding_id"]
            or workspace.get("project") != scoped["runtime_project"]
        ):
            raise RuntimeError(
                "WorkerBee returned a lease outside the reviewed project binding."
            )
        binding["workspace_binding"] = workspace
        return binding

    async def preview_workerbee_switch(self, target: str) -> None:
        try:
            agent_id, generation, route = await self._focused_route()
            if route is not None:
                await self._preview_project_switch(agent_id, generation, route, target)
                return
            view = await self._read_selector()
            self._require_focus(agent_id, generation)
            if target not in view.get("targets", []):
                self.notify(
                    "The daemon has not offered this WorkerBee cutover target.",
                    severity="warning",
                )
                return
            response = await self.api_client().post(
                "/v1/workerbee/switch/preview",
                json={"target": target},
                headers=auth_headers(self.token),
                timeout=60,
            )
            response.raise_for_status()
            self._require_focus(agent_id, generation)
            transaction = response.json()
        except Exception as exc:
            self.notify(f"WorkerBee switch preview failed: {exc}", severity="error")
            return
        self.workerbee_switch_transaction = dict(transaction)
        self.push_screen(WorkerBeeSwitchConfirmScreen(transaction=transaction))

    async def apply_workerbee_switch(
        self,
        transaction: dict[str, Any],
        *,
        confirmation: str,
    ) -> None:
        target = str(transaction.get("target") or "")
        if confirmation.strip() != f"switch {target}":
            self.notify(
                "WorkerBee switch confirmation did not match.", severity="warning"
            )
            return
        try:
            status = await self._read_selector()
            reviewed = status.get("last_transaction") or {}
            if (
                status.get("admission", {}).get("admission") != "open"
                or reviewed.get("phase") != "previewed"
                or any(
                    reviewed.get(key) != transaction.get(key)
                    for key in (
                        "transaction_id",
                        "source",
                        "target_runtime",
                        "target_qualification",
                    )
                )
                or status.get("selected") != transaction.get("source")
                or not transaction.get("preview_token")
            ):
                self.notify(
                    "WorkerBee preview is stale. Review a fresh preview.",
                    severity="warning",
                )
                return
            response = await self.api_client().post(
                "/v1/workerbee/switch/apply",
                json={
                    "transaction_id": transaction.get("transaction_id"),
                    "preview_token": transaction.get("preview_token"),
                    "confirm_target": target,
                    "confirm_privileged": target == "platform_debug",
                },
                headers=auth_headers(self.token),
                timeout=240,
            )
            response.raise_for_status()
            result = response.json()
        except Exception as exc:
            self.notify(f"WorkerBee switch failed: {exc}", severity="error")
            return
        self.workerbee_switch_transaction = dict(result)
        self.workerbee_status_by_agent.clear()
        self.workerbee_project_visibility = None
        phase = str(result.get("phase") or "unknown")
        severity = "information" if phase in {"verified", "verified_noop"} else "error"
        self.notify(f"WorkerBee switch result: {phase}.", severity=severity)
        await self.refresh_workerbee_mcp_preflight()
        if self.selected_agent_id:
            await self.load_workerbee_status(self.selected_agent_id)

    async def preview_workerbee_switch_rollback(self) -> None:
        try:
            agent, generation, route = await self._focused_route()
            if route is not None:
                self.notify(
                    "Choose the former backend with a fresh project switch preview.",
                    severity="warning",
                )
                return
            status = await self._read_selector()
            self._require_focus(agent, generation)
        except Exception as exc:
            self.notify(f"WorkerBee rollback status failed: {exc}", severity="error")
            return
        transaction = status.get("rollback_transaction")
        if not isinstance(transaction, dict) or transaction.get("phase") != "verified":
            self.notify(
                "No current verified WorkerBee switch is available to roll back.",
                severity="warning",
            )
            return
        current = transaction["after"]
        restore = {**transaction["source"], "generation": current["generation"] + 1}
        display = {
            **transaction,
            "before": current,
            "target": restore["backend"],
            "target_runtime": restore,
        }
        self.push_screen(
            WorkerBeeSwitchConfirmScreen(transaction=display, action="rollback")
        )

    async def rollback_workerbee_switch(
        self,
        transaction: dict[str, Any],
        *,
        confirmation: str,
    ) -> None:
        transaction_id = str(transaction.get("transaction_id") or "")
        if confirmation.strip() != f"rollback {transaction_id}":
            self.notify(
                "WorkerBee rollback confirmation did not match.", severity="warning"
            )
            return
        try:
            status = await self._read_selector()
            reviewed = status.get("rollback_transaction") or {}
            if (
                reviewed.get("transaction_id") != transaction_id
                or reviewed.get("after") != transaction.get("before")
                or reviewed.get("source") != transaction.get("source")
                or status.get("selected") != reviewed.get("after")
            ):
                self.notify(
                    "WorkerBee rollback evidence changed. Review the current transaction.",
                    severity="warning",
                )
                return
            response = await self.api_client().post(
                "/v1/workerbee/switch/rollback",
                json={"transaction_id": transaction_id, "confirm": True},
                headers=auth_headers(self.token),
                timeout=240,
            )
            response.raise_for_status()
            result = response.json()
        except Exception as exc:
            self.notify(f"WorkerBee rollback failed: {exc}", severity="error")
            return
        self.workerbee_switch_transaction = dict(result)
        self.workerbee_status_by_agent.clear()
        self.workerbee_project_visibility = None
        phase = str(result.get("phase") or "unknown")
        self.notify(
            f"WorkerBee rollback result: {phase}.",
            severity="information" if phase == "rolled_back" else "error",
        )
        await self.refresh_workerbee_mcp_preflight()
        if self.selected_agent_id:
            await self.load_workerbee_status(self.selected_agent_id)
