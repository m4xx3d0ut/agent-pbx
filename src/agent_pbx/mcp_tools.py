from __future__ import annotations

import asyncio
from contextvars import ContextVar
import logging
import math
import time
from typing import Any

from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from .agent import runbook_payload
from .agent_messaging import (
    AgentMessagingService,
    CALLER_TOOLS,
    MESSAGE_TOOLS,
    MessagingIdentity,
    MESSAGE_SCOPE_TOOLS,
    TOKEN_KIND as MESSAGING_TOKEN_KIND,
    MessageRouteError,
    messaging_identity,
    message_uuid,
)
from .codex_sessions import enrich_codex_session_metadata
from .config import ServerConfig
from .host_process_evidence import (
    HostProcessAttestor,
    HostProcessExpectation,
)
from .joplin import JoplinService
from .joplin_evidence import read_handoff_note
from .issues import IssueService
from .mcp_inventory import publish_mcp_tool_manifest
from .operator import OperatorService, operator_runbook_payload
from .operator_assignment_delivery import OperatorAssignmentDeliveryRequest
from .terminal_delivery import IdleTargetDeliveryError
from .operator_broker import OperatorBrokerService
from .polling import poll_commands as poll_commands_until
from .pull_requests import PullRequestService
from .scope_permissions import SCOPE_TOOLS, ScopePermissions
from .scheduler_adapter import SchedulerAdapter
from .demo.capture_broker import CAPTURE_TOOLS, CaptureBroker
from .agent_plugins.coordinator_tracks import CoordinatorTracks, Progress as TrackProgress, WorkSet
from .agent_plugins.contracts import CONTINUATION_SESSION_TOOLS, SCHEDULER_SESSION_TOOLS
from .agent_plugins.campaigns import PluginCampaigns
from .agent_plugins.workspaces import PluginWorkspaces
from .agent_plugins.note_reader import NOTE_READ_TOOL, PluginNoteReader
from .agent_plugins.continuations import (
    Continuations, Thread, refresh_scoped_handoff, submit_scoped_handoff,
)

from .schemas import (
    AgentRegisterRequest,
    CommandAckRequest,
    CommandCreateRequest,
    OperatorAssignmentCreate,
    ReportCreateRequest,
)
from .security import constant_time_equal
from .store import Store





logger = logging.getLogger("agent_pbx.mcp")
_authenticated_controller: ContextVar[bool] = ContextVar(
    "agent_pbx_authenticated_controller", default=False
)
SCOPED_OPERATOR_TOOLS = ("pbx_joplin_get_shared_note", "pbx_operator_ack_assignment_delivery")


class HostProcessAttestationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    requesting_agent_id: StrictStr
    operator_agent_id: StrictStr
    campaign_id: StrictStr
    handoff_id: StrictStr
    workspace_set_digest: StrictStr
    approval_id: StrictStr
    candidate_pids: list[StrictInt] = Field(min_length=1, max_length=32)
    expected_executable: StrictStr
    expected_argv0: StrictStr
    expected_user_namespace: StrictStr
    expected_mount_namespace: StrictStr


def _bounded_authority_identifier(value: object, *, maximum: int = 128) -> bool:
    if not isinstance(value, str) or not value or len(value) > maximum:
        return False
    return not any(ord(character) < 32 or ord(character) == 127 for character in value)


def _host_process_authority_error(
    store: Store,
    *,
    requesting_agent_id: str,
    operator_agent_id: str,
    campaign_id: str,
    handoff_id: str,
    workspace_set_digest: str,
    approval_id: str,
    candidate_pids: list[int],
    expectation: HostProcessExpectation,
) -> str | None:
    if not all(
        _bounded_authority_identifier(value)
        for value in (
            requesting_agent_id,
            operator_agent_id,
            campaign_id,
            handoff_id,
            approval_id,
        )
    ):
        return "invalid_authority_identifier"
    if (
        len(workspace_set_digest) != 64
        or any(
            character not in "0123456789abcdef"
            for character in workspace_set_digest
        )
    ):
        return "invalid_workspace_set_digest"
    agent = store.get_agent(requesting_agent_id)
    if (
        agent is None
        or agent.get("agent_type") != "operator"
        or not agent.get("pbx_active")
    ):
        return "requesting_operator_inactive"
    agent_metadata = agent.get("metadata") or {}
    logical_operator_id = str(
        agent_metadata.get("logical_operator_id") or requesting_agent_id
    )
    if logical_operator_id != operator_agent_id:
        return "requesting_operator_mismatch"
    if (
        agent_metadata.get("operator_authority_activated_workspace_set_digest")
        != workspace_set_digest
    ):
        return "workspace_set_not_activated"

    campaign = store.get_operator_campaign(campaign_id)
    if campaign is None or campaign.get("status") != "running":
        return "campaign_not_running"

    handoff = store.get_operator_handoff(handoff_id)
    if handoff is None or handoff.get("status") not in {"acknowledged", "running"}:
        return "handoff_not_approved"
    if handoff.get("target_operator_agent_id") != operator_agent_id:
        return "handoff_target_mismatch"
    if handoff.get("acknowledged_at") is None:
        return "handoff_not_acknowledged"
    if handoff.get("source_operator_agent_id") != handoff.get(
        "logical_operator_agent_id"
    ):
        return "handoff_delegation_mismatch"
    if campaign.get("operator_agent_id") != handoff.get(
        "logical_operator_agent_id"
    ):
        return "campaign_operator_mismatch"

    metadata = handoff.get("metadata") or {}
    execution_scope = handoff.get("execution_scope") or {}
    if metadata.get("campaign_id") != campaign_id:
        return "handoff_campaign_mismatch"
    if execution_scope.get("campaign_id") != campaign_id:
        return "execution_campaign_mismatch"
    if execution_scope.get("workspace_set_digest") != workspace_set_digest:
        return "execution_workspace_mismatch"
    if execution_scope.get("action_class") != "host_process_identity_attestation":
        return "execution_action_mismatch"
    if metadata.get("requires_f8_approval") is not True:
        return "manual_approval_required"
    if metadata.get("approved_by") != "agent-pbx-tui":
        return "manual_approval_source_mismatch"
    if metadata.get("approved_by_operator_agent_id") != handoff.get(
        "logical_operator_agent_id"
    ):
        return "manual_approval_operator_mismatch"

    manual_approval = metadata.get("manual_approval")
    required_approval_keys = {
        "approved",
        "method",
        "approval_id",
        "approved_at",
        "campaign_id",
        "handoff_id",
        "workspace_set_digest",
    }
    if (
        not isinstance(manual_approval, dict)
        or set(manual_approval) != required_approval_keys
    ):
        return "manual_approval_invalid"
    approved_at = manual_approval.get("approved_at")
    if (
        manual_approval.get("approved") is not True
        or manual_approval.get("method") != "f8"
        or manual_approval.get("approval_id") != approval_id
        or not isinstance(approved_at, (int, float))
        or isinstance(approved_at, bool)
        or not math.isfinite(float(approved_at))
        or float(approved_at) <= 0
        or manual_approval.get("campaign_id") != campaign_id
        or manual_approval.get("handoff_id") != handoff_id
        or manual_approval.get("workspace_set_digest") != workspace_set_digest
    ):
        return "manual_approval_invalid"

    approved_evidence = execution_scope.get("host_process_evidence")
    expected_evidence = {
        "candidate_pids": candidate_pids,
        "expected_executable": expectation.executable,
        "expected_argv0": expectation.argv0,
        "expected_user_namespace": expectation.user_namespace,
        "expected_mount_namespace": expectation.mount_namespace,
    }
    if (
        not isinstance(approved_evidence, dict)
        or approved_evidence != expected_evidence
    ):
        return "process_predicates_not_approved"
    return None


COORDINATOR_PROPOSE = "pbx_coordinator_propose_workset"
COORDINATOR_PARTICIPANT_TOOLS = ("pbx_coordinator_campaign_tracks", "pbx_coordinator_track_progress")


class AgentPBXMCP(FastMCP):
    coordinator_tracks: CoordinatorTracks | None = None
    scope_permissions: ScopePermissions | None = None
    capture: CaptureBroker | None = None
    plugin_notes: PluginNoteReader | None = None

    async def list_tools(self):
        tools = await super().list_tools()
        identity = messaging_identity.get()
        message_tools = MESSAGE_TOOLS + MESSAGE_SCOPE_TOOLS + SCHEDULER_SESSION_TOOLS + CONTINUATION_SESSION_TOOLS
        if identity is None:
            restricted = (message_tools + SCOPED_OPERATOR_TOOLS + SCOPE_TOOLS + CAPTURE_TOOLS
                          + COORDINATOR_PARTICIPANT_TOOLS + (NOTE_READ_TOOL, COORDINATOR_PROPOSE))
            return [tool for tool in tools if tool.name not in restricted]
        allowed = message_tools + (
            CALLER_TOOLS if identity.agent_type == "caller" else SCOPED_OPERATOR_TOOLS
        )
        if self.coordinator_tracks is not None:
            allowed += COORDINATOR_PARTICIPANT_TOOLS
            if identity.agent_id == self.coordinator_tracks.director:
                allowed += (COORDINATOR_PROPOSE,)
        if self.scope_permissions is not None and self.scope_permissions.eligible(identity):
            allowed += SCOPE_TOOLS
        if self.capture and self.capture.discoverable(identity):
            allowed += CAPTURE_TOOLS
        if self.plugin_notes and self.plugin_notes.admitted(identity, starting=True):
            allowed += (NOTE_READ_TOOL,)
        return [tool for tool in tools if tool.name in allowed]

    async def call_tool(self, name: str, arguments: dict[str, Any]):
        identity = messaging_identity.get()
        if name in COORDINATOR_PARTICIPANT_TOOLS + (COORDINATOR_PROPOSE,):
            tracks = self.coordinator_tracks
            if identity is None or not identity.credential_id or tracks is None:
                raise ValueError("Use an authenticated managed coordinator or assignee seat.")
            if name == COORDINATOR_PROPOSE and (identity.agent_id != tracks.director or not tracks.admitted()):
                raise ValueError("This managed seat is not the enrolled coordinator.")
            return await super().call_tool(name, arguments)
        if name == NOTE_READ_TOOL:
            if not self.plugin_notes or not self.plugin_notes.admitted(identity):
                raise ValueError("Joplin lookup requires an active managed Agent with approved read scopes")
            return await super().call_tool(name, arguments)
        if name in CAPTURE_TOOLS:
            if not self.capture or not self.capture.eligible(identity):
                raise ValueError("Capture requires an enrolled managed Agent.")
            return await super().call_tool(name, arguments)
        if name in SCOPE_TOOLS:
            if not (
                identity is not None
                and self.scope_permissions is not None
                and self.scope_permissions.eligible(identity)
            ):
                raise ValueError("scope tools require an approved managed Agent identity")
            return await super().call_tool(name, arguments)
        if name in SCOPED_OPERATOR_TOOLS:
            if identity is None or identity.agent_type != "operator":
                raise ValueError("tool requires the authenticated assigned Operator fork")
            return await super().call_tool(name, arguments)
        message_tools = MESSAGE_TOOLS + MESSAGE_SCOPE_TOOLS + SCHEDULER_SESSION_TOOLS + CONTINUATION_SESSION_TOOLS
        if identity is None:
            if name in message_tools:
                raise ValueError("managed Agent credential required")
        elif name not in message_tools:
            if identity.agent_type != "caller" or name not in CALLER_TOOLS:
                raise ValueError("tool is outside the managed Agent credential scope")
            if name not in {"pbx_agent_runbook", "pbx_joplin_status"}:
                if arguments.get("agent_id") != identity.agent_id:
                    raise ValueError("tool requires the authenticated Agent identity")
                if arguments.get("reporting_agent_id") not in (None, identity.agent_id):
                    raise ValueError("reporter must match the authenticated Agent")
                if name == "pbx_joplin_create_document" and arguments.get("session_id") not in (
                    None, identity.session_id,
                ):
                    raise ValueError("note session must match the authenticated Agent")
        return await super().call_tool(name, arguments)


def build_mcp_server(
    store: Store,
    joplin: JoplinService | None = None,
    pull_requests: PullRequestService | None = None,
    issues: IssueService | None = None,
    legacy_polling_enabled: bool = True,
    host_process_attestor: HostProcessAttestor | None = None,
    messaging: AgentMessagingService | None = None,
    scope_permissions: ScopePermissions | None = None,
    continuations: Continuations | None = None,
    plugin_campaigns: PluginCampaigns | None = None,
    plugin_workspaces: PluginWorkspaces | None = None,
    scheduler: SchedulerAdapter | None = None,
    capture: CaptureBroker | None = None,
    plugin_notes: PluginNoteReader | None = None,
) -> FastMCP:
    mcp = AgentPBXMCP(
        "Agent PBX",
        instructions=(
            "Report agent turn status in report mode, poll queued follow-up "
            "commands only in explicit nohup mode, and use pbx_agent_runbook "
            "for Agent PBX session guidance."
        ),
        streamable_http_path="/",
        stateless_http=True,
    )
    operator_service = OperatorService(store)
    operator_broker_service = OperatorBrokerService(store)
    process_attestor = host_process_attestor or HostProcessAttestor()
    mcp.scope_permissions = scope_permissions
    mcp.capture = capture
    mcp.plugin_notes = plugin_notes
    mcp.coordinator_tracks = plugin_campaigns.tracks if plugin_campaigns is not None else None
    if plugin_notes is not None:
        @mcp.tool()
        async def pbx_plugin_read_joplin_note(source_agent_id: str, title: str, offset: int = 0,
                                              revision: str | None = None) -> dict[str, Any]:
            """Read one exact title in an approved scope. Continue with next_offset and the returned revision."""
            return await asyncio.to_thread(
                plugin_notes.read, messaging_identity.get(), source_agent_id, title, offset=offset, revision=revision,
            )
    if capture is not None:
        capture.register_mcp(mcp)
    if scheduler is not None:
        scheduler.register_mcp(mcp)

    if scope_permissions is not None:
        def scope_actor() -> MessagingIdentity:
            actor = messaging_identity.get()
            if actor is None:
                raise ValueError("managed Agent credential required")
            return actor

        @mcp.tool()
        def pbx_scope_operations() -> dict[str, Any]:
            """List the configured owner-reviewable operations and their exact scope."""
            return scope_permissions.operation_catalog(scope_actor())

        @mcp.tool()
        def pbx_scope_request(
            operation: str, reason: str, request_id: str, campaign: str | None = None,
            argv: list[str] | None = None, cwd: str | None = None,
        ) -> dict[str, Any]:
            """Request an operation from the catalogue or record an unconfigured proposal for review."""
            return scope_permissions.request(
                scope_actor(), operation, reason, request_id, campaign, argv, cwd,
            )

        @mcp.tool()
        def pbx_scope_status(request_id: str) -> dict[str, Any]:
            """Read the decision or result of this session's exact scope request."""
            return scope_permissions.status(scope_actor(), request_id)

        @mcp.tool()
        async def pbx_scope_wait(request_id: str, wait_seconds: int = 25) -> dict[str, Any]:
            """Wait briefly in this turn for this session's exact scope decision."""
            if not 1 <= wait_seconds <= 30:
                raise ValueError("wait_seconds must be between 1 and 30")
            actor = scope_actor()
            loop = asyncio.get_running_loop()
            deadline = loop.time() + wait_seconds
            while True:
                result = await asyncio.to_thread(scope_permissions.status, actor, request_id)
                remaining = deadline - loop.time()
                if result["state"] != "pending" or remaining <= 0:
                    return result
                await asyncio.sleep(min(0.5, remaining))

        @mcp.tool()
        async def pbx_scope_read(request_id: str) -> dict[str, Any]:
            """Consume one approved host read and return the provider's configured projection."""
            # A loopback target can be served by this same event loop.
            return await asyncio.to_thread(scope_permissions.read, scope_actor(), request_id)

        @mcp.tool()
        async def pbx_scope_execute(request_id: str) -> dict[str, Any]:
            """Run the exact argv and cwd bound to an owner-approved local host request."""
            return await asyncio.to_thread(scope_permissions.execute, scope_actor(), request_id)

    if messaging is not None:
        @mcp.tool()
        def pbx_operator_ack_assignment_delivery(
            campaign_id: str, assignment_id: str, original_command_id: str,
            operator_fork_id: str, payload_sha256: str,
        ) -> dict[str, Any]:
            """Acknowledge an exact assignment using the receiving fork's credential."""
            actor = messaging_identity.get()
            if actor is None or actor.agent_type != "operator":
                raise ValueError("assignment receipt requires the authenticated Operator fork")
            return operator_service.act_on_assignment_delivery(
                campaign_id=campaign_id,
                assignment_id=assignment_id,
                request=OperatorAssignmentDeliveryRequest(
                    operator_agent_id=actor.agent_id, action="human_ack",
                    original_command_id=original_command_id, recipient_agent_id=actor.agent_id,
                    operator_fork_id=operator_fork_id, payload_sha256=payload_sha256,
                ),
                authenticated_recipient_session_id=actor.session_id,
            )

        if joplin is not None:
            @mcp.tool()
            def pbx_joplin_get_shared_note(handoff_id: str, note_id: str) -> dict[str, Any]:
                """Read the exact Joplin note revision explicitly shared with your fork."""
                actor = messaging_identity.get()
                if actor is None:
                    raise ValueError("managed Agent credential required")
                return read_handoff_note(store, joplin, actor, handoff_id, note_id)

        @mcp.tool()
        def pbx_message_send(
            recipient_id: str, message: str, message_id: str, reply_to: str | None = None,
            assignment_id: str | None = None,
            scope_request_id: str | None = None,
        ) -> dict[str, Any]:
            """Send a conversation message or an assigned request tied to active work."""
            actor = messaging_identity.get()
            if actor is None:
                raise ValueError("managed Agent credential required")
            try:
                return messaging.send(
                    actor, recipient_id=recipient_id, message=message, message_id=message_id,
                    reply_to=reply_to, assignment_id=assignment_id, scope_request_id=scope_request_id,
                )
            except MessageRouteError as error:
                return {
                    "ok": False, "code": "MESSAGE_ROUTE_NOT_ALLOWED", "message": str(error),
                    "permitted_peers": error.permitted_peers,
                    "next_action": (
                        "Request the exact route with pbx_message_scope_request, or ask the owner to create it in /dm scopes."
                        if messaging.scopes is not None
                        else "Ask the paired Operator to propose an owner-reviewed handoff."
                    ),
                }

        if continuations is not None and messaging.scopes is not None:
            def continuation_actor():
                actor = messaging_identity.get()
                if actor is None or not actor.credential_id:
                    raise ValueError("managed Agent credential required")
                return actor

            @mcp.tool()
            def pbx_plugin_record_check(
                workflow_id: str, run_id: str, check_step: int, evidence_id: str,
                fields: dict[str, Any],
            ) -> dict[str, Any]:
                """Record the exact scheduled check outcome for an approved plugin workflow."""
                actor = continuation_actor()
                return continuations.result(
                    workflow_id, reporter=Thread(actor.agent_id, actor.session_id),
                    run_id=run_id, check_step=check_step, evidence_id=evidence_id,
                    fields=fields, now=int(time.time()),
                )

            @mcp.tool()
            def pbx_plugin_dispatch_handoff(workflow_id: str) -> dict[str, Any]:
                """Send the reviewed handoff once when its check and DM approval are satisfied."""
                return submit_scoped_handoff(
                    continuations, messaging, continuation_actor(), workflow_id, now=int(time.time()),
                )

            @mcp.tool()
            def pbx_plugin_handoff_status(workflow_id: str) -> dict[str, Any]:
                """Read your plugin workflow state and exact delivery receipt."""
                return refresh_scoped_handoff(
                    continuations, messaging, continuation_actor(), workflow_id, now=int(time.time()),
                )

            @mcp.tool()
            def pbx_plugin_workspace_request(request_id: str, project_id: str, reason: str) -> dict[str, Any]:
                """Request review of one configured project for your managed plugin seat."""
                if plugin_workspaces is None:
                    raise ValueError("owner-configured plugin project workspaces are unavailable")
                return plugin_workspaces.request(request_id, project_id, reason, continuation_actor())

            @mcp.tool()
            async def pbx_plugin_workspace_open(grant_id: str) -> dict[str, Any]:
                """Open the exact approved OSS project workspace for your managed plugin seat."""
                if plugin_workspaces is None:
                    raise ValueError("owner-configured plugin project workspaces are unavailable")
                return await asyncio.to_thread(plugin_workspaces.activate, grant_id, continuation_actor())

            @mcp.tool()
            async def pbx_plugin_workspace_call(
                grant_id: str, tool: str, arguments: dict[str, Any],
            ) -> dict[str, Any]:
                """Call one owner-approved WorkerBee tool under the exact plugin project grant."""
                if plugin_workspaces is None:
                    raise ValueError("owner-configured plugin project workspaces are unavailable")
                return await plugin_workspaces.call(grant_id, continuation_actor(), tool, arguments)

        if plugin_campaigns is not None:
            def campaign_actor():
                actor = messaging_identity.get()
                if actor is None or not actor.credential_id:
                    raise ValueError("managed Agent credential required")
                return actor

            @mcp.tool()
            def pbx_plugin_start_campaign(workflow_id: str) -> dict[str, Any]:
                """Start the exact owner-reviewed campaign for an acknowledged plugin handoff."""
                return plugin_campaigns.start(workflow_id, campaign_actor(), operator_service)

            @mcp.tool()
            def pbx_plugin_campaign_status(workflow_id: str) -> dict[str, Any]:
                """Read the campaign and assignment receipts for your plugin handoff."""
                return plugin_campaigns.status(workflow_id, campaign_actor(), now=int(time.time()))

            if plugin_campaigns.tracks is not None:
                @mcp.tool()
                def pbx_coordinator_propose_workset(request: WorkSet) -> dict[str, Any]:
                    """Draft exact registered assignments and checkpoint criteria for local owner review."""
                    return plugin_campaigns.tracks.propose(campaign_actor(), request)

                @mcp.tool()
                def pbx_coordinator_campaign_tracks(workset_id: str | None = None) -> dict[str, Any]:
                    """Read the work sets and checkpoint receipts visible to your managed identity."""
                    return plugin_campaigns.tracks.status(campaign_actor(), workset_id)

                @mcp.tool()
                def pbx_coordinator_track_progress(
                    campaign_id: str, checkpoint: str, update: TrackProgress,
                ) -> dict[str, Any]:
                    """Record evidence for an exact assignment and checkpoint revision."""
                    return plugin_campaigns.tracks.progress(campaign_actor(), campaign_id, checkpoint, update)

        if messaging.scopes is not None:
            scopes = messaging.scopes

            @mcp.tool()
            def pbx_message_scope_request(
                request_id: str, recipient_id: str, reason: str,
                message_id: str | None = None, campaign_id: str | None = None,
            ) -> dict[str, Any]:
                """Ask the owner to approve a DM route from this exact retained thread."""
                actor = messaging_identity.get()
                if actor is None:
                    raise ValueError("managed Agent credential required")
                return scopes.request(
                    request_id=message_uuid(request_id), sender=actor.agent_id,
                    recipient=recipient_id, reason=reason,
                    message_id=message_uuid(message_id or request_id),
                    campaign_id=message_uuid(campaign_id) if campaign_id else None,
                    requested_by=actor.agent_id, expected_sender_session=actor.session_id,
                )

            @mcp.tool()
            def pbx_message_scope_status(request_id: str) -> dict[str, Any]:
                """Read the owner decision for a request addressed to this retained thread."""
                actor = messaging_identity.get()
                if actor is None:
                    raise ValueError("managed Agent credential required")
                return scopes.status(message_uuid(request_id), actor.agent_id, actor.session_id)

            @mcp.tool()
            async def pbx_message_scope_wait(request_id: str, wait_seconds: int = 25) -> dict[str, Any]:
                """Wait briefly in this turn for the exact DM scope decision."""
                if not 1 <= wait_seconds <= 30:
                    raise ValueError("wait_seconds must be between 1 and 30")
                end = asyncio.get_running_loop().time() + wait_seconds
                while True:
                    result = await asyncio.to_thread(pbx_message_scope_status, request_id)
                    remaining = end - asyncio.get_running_loop().time()
                    if result["state"] != "pending" or remaining <= 0:
                        return result
                    await asyncio.sleep(min(0.5, remaining))

            @mcp.tool()
            def pbx_message_acknowledge(message_id: str) -> dict[str, Any]:
                """Record receipt as the current recipient of the exact delivered message."""
                actor = messaging_identity.get()
                if actor is None:
                    raise ValueError("managed Agent credential required")
                return messaging.acknowledge_message(actor, message_id)

        @mcp.tool()
        def pbx_message_status(message_id: str) -> dict[str, Any]:
            """Read the delivery status for a message involving this retained session."""
            actor = messaging_identity.get()
            if actor is None:
                raise ValueError("managed Agent credential required")
            return messaging.status(actor, message_id)

    def operator_delivery_call(func: Any, /, **kwargs: Any) -> dict[str, Any]:
        try:
            return func(**kwargs)
        except IdleTargetDeliveryError as exc:
            return {
                "ok": False,
                "error": {
                    "code": "IDLE_TARGET_DELIVERY_REJECTED",
                    **exc.result.public_dict(),
                },
            }

    @mcp.tool()
    def pbx_agent_runbook() -> dict[str, Any]:
        """Return Agent PBX usage guidance for agents."""
        return runbook_payload()

    @mcp.tool()
    def pbx_operator_runbook() -> dict[str, Any]:
        """Return Agent PBX operator-agent campaign guidance."""
        return operator_runbook_payload()

    @mcp.tool()
    def pbx_attest_host_process_identity(
        request: HostProcessAttestationRequest,
    ) -> dict[str, object]:
        """Attest one exact daemon-host process identity under manual approval."""
        if not _authenticated_controller.get():
            raise PermissionError("authenticated controller required")
        expectation = HostProcessExpectation(
            executable=request.expected_executable,
            argv0=request.expected_argv0,
            user_namespace=request.expected_user_namespace,
            mount_namespace=request.expected_mount_namespace,
        )
        authority_error = _host_process_authority_error(
            store,
            requesting_agent_id=request.requesting_agent_id,
            operator_agent_id=request.operator_agent_id,
            campaign_id=request.campaign_id,
            handoff_id=request.handoff_id,
            workspace_set_digest=request.workspace_set_digest,
            approval_id=request.approval_id,
            candidate_pids=request.candidate_pids,
            expectation=expectation,
        )
        if authority_error is not None:
            store.append_event(
                "host_process_identity_attestation_denied",
                {
                    "campaign_id": request.campaign_id,
                    "handoff_id": request.handoff_id,
                    "workspace_set_digest": request.workspace_set_digest,
                    "approval_id": request.approval_id,
                    "reason": authority_error,
                },
                request.requesting_agent_id,
            )
            raise PermissionError(
                f"host process attestation denied: {authority_error}"
            )
        evidence = process_attestor.attest(
            candidate_pids=request.candidate_pids,
            expectation=expectation,
        ).as_dict()
        store.append_event(
            "host_process_identity_attested",
            {
                "campaign_id": request.campaign_id,
                "handoff_id": request.handoff_id,
                "workspace_set_digest": request.workspace_set_digest,
                "approval_id": request.approval_id,
                "evidence": evidence,
            },
            request.requesting_agent_id,
        )
        return evidence

    @mcp.tool()
    def pbx_operator_list_agents(agent_type: str = "caller") -> list[dict[str, Any]]:
        """List Agent PBX agents visible to operator workflows."""
        return operator_service.list_agents(agent_type=agent_type)

    @mcp.tool()
    def pbx_operator_get_thread(agent_id: str, limit: int = 50) -> list[dict[str, Any]]:
        """Return a caller or operator thread for operator review."""
        return operator_service.get_thread(agent_id, limit=limit)

    @mcp.tool()
    def pbx_operator_list_forks(
        operator_agent_id: str | None = None,
        source_caller_agent_id: str | None = None,
        fork_track_id: str | None = None,
        campaign_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """List forked operator sessions tracked for caller session coordination."""
        return operator_service.list_forks(
            operator_agent_id=operator_agent_id,
            source_caller_agent_id=source_caller_agent_id,
            fork_track_id=fork_track_id,
            campaign_id=campaign_id,
            status=status,
            limit=limit,
        )

    @mcp.tool()
    def pbx_operator_ensure_fork(
        operator_agent_id: str,
        source_caller_agent_id: str,
        fork_agent_id: str | None = None,
        fork_track_id: str | None = None,
        fork_purpose: str | None = None,
        access_mode: str | None = None,
        source_cwd: str | None = None,
        work_root: str | None = None,
        campaign_id: str | None = None,
        tmux_pane_id: str | None = None,
        fork_codex_session_id: str | None = None,
        clear_fork_codex_session_id: bool = False,
        status: str | None = None,
        summary: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Ensure a per-caller operator fork record exists."""
        return operator_service.ensure_fork(
            operator_agent_id=operator_agent_id,
            source_caller_agent_id=source_caller_agent_id,
            fork_agent_id=fork_agent_id,
            fork_track_id=fork_track_id,
            fork_purpose=fork_purpose,
            access_mode=access_mode,
            source_cwd=source_cwd,
            work_root=work_root,
            campaign_id=campaign_id,
            tmux_pane_id=tmux_pane_id,
            fork_codex_session_id=fork_codex_session_id,
            clear_fork_codex_session_id=clear_fork_codex_session_id,
            status=status,
            summary=summary,
            metadata=metadata or {},
        )

    @mcp.tool()
    def pbx_operator_link_forks(
        from_fork_id: str,
        to_fork_id: str,
        edge_type: str,
        summary: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create a DAG edge between operator forks."""
        return operator_service.link_forks(
            from_fork_id=from_fork_id,
            to_fork_id=to_fork_id,
            edge_type=edge_type,
            summary=summary,
            metadata=metadata or {},
        )

    @mcp.tool()
    def pbx_operator_create_knowledge_link(
        operator_agent_id: str,
        source_agent_id: str,
        target_agent_id: str,
        link_type: str = "domain_context",
        status: str = "active",
        source_operator_fork_id: str | None = None,
        summary: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create a read-only operator knowledge-sharing link."""
        return operator_service.create_knowledge_link(
            operator_agent_id=operator_agent_id,
            source_agent_id=source_agent_id,
            target_agent_id=target_agent_id,
            link_type=link_type,
            status=status,
            source_operator_fork_id=source_operator_fork_id,
            summary=summary,
            metadata=metadata or {},
        )

    @mcp.tool()
    def pbx_operator_propose_knowledge_handoff(
        operator_agent_id: str,
        source_agent_id: str,
        target_agent_id: str,
        message: str,
        link_type: str = "domain_context",
        source_operator_fork_id: str | None = None,
        summary: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Propose a knowledge handoff that requires operator/TUI delivery."""
        return operator_service.propose_knowledge_handoff(
            operator_agent_id=operator_agent_id,
            source_agent_id=source_agent_id,
            target_agent_id=target_agent_id,
            message=message,
            link_type=link_type,
            source_operator_fork_id=source_operator_fork_id,
            summary=summary,
            metadata=metadata or {},
        )

    @mcp.tool()
    def pbx_operator_list_knowledge_links(
        operator_agent_id: str,
        source_agent_id: str | None = None,
        target_agent_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List operator knowledge-sharing links."""
        return operator_service.list_knowledge_links(
            operator_agent_id=operator_agent_id,
            source_agent_id=source_agent_id,
            target_agent_id=target_agent_id,
            status=status,
            limit=limit,
        )

    @mcp.tool()
    def pbx_operator_get_knowledge_context(
        operator_agent_id: str,
        link_id: str,
        limit: int = 200,
    ) -> dict[str, Any]:
        """Return a knowledge link and its recorded turns."""
        return operator_service.knowledge_context(
            operator_agent_id=operator_agent_id,
            link_id=link_id,
            limit=limit,
        )

    @mcp.tool()
    def pbx_operator_send_knowledge_turn(
        operator_agent_id: str,
        link_id: str,
        sender_agent_id: str,
        recipient_agent_id: str,
        message: str,
        turn_type: str = "note",
        delivery: str = "auto",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Send a knowledge-link turn without changing fork relationships."""
        return operator_service.send_knowledge_turn(
            operator_agent_id=operator_agent_id,
            link_id=link_id,
            sender_agent_id=sender_agent_id,
            recipient_agent_id=recipient_agent_id,
            message=message,
            turn_type=turn_type,
            delivery=delivery,
            metadata=metadata or {},
        )

    @mcp.tool()
    def pbx_operator_approve_knowledge_turn(
        operator_agent_id: str,
        link_id: str,
        turn_id: str,
        delivery: str = "auto",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Approve and deliver a pending knowledge handoff turn."""
        return operator_service.approve_knowledge_turn(
            operator_agent_id=operator_agent_id,
            link_id=link_id,
            turn_id=turn_id,
            delivery=delivery,
            metadata=metadata or {},
        )

    @mcp.tool()
    def pbx_operator_close_knowledge_link(
        operator_agent_id: str,
        link_id: str,
        status: str = "closed",
        summary: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Close a knowledge-sharing link."""
        return operator_service.close_knowledge_link(
            operator_agent_id=operator_agent_id,
            link_id=link_id,
            status=status,
            summary=summary,
            metadata=metadata or {},
        )

    @mcp.tool()
    def pbx_operator_kb_search(
        operator_agent_id: str,
        query: str | None = None,
        scope: str | None = None,
        project: str | None = None,
        repo_root: str | None = None,
        status: str | None = "active",
        tags: list[str] | None = None,
        include_expired: bool = False,
        semantic: bool = False,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Search the PBX-managed operator knowledge base."""
        return operator_service.search_kb_entries(
            operator_agent_id=operator_agent_id,
            query=query,
            scope=scope,
            project=project,
            repo_root=repo_root,
            status=status,
            tags=tags or [],
            include_expired=include_expired,
            semantic=semantic,
            limit=limit,
            record_query=bool(str(query or "").strip()),
            query_source="mcp_search",
            query_metadata={"requested_by": "pbx_operator_kb_search"},
        )

    @mcp.tool()
    def pbx_operator_kb_context(
        operator_agent_id: str,
        query: str,
        target_operator_agent_id: str | None = None,
        scope: str | None = None,
        project: str | None = None,
        repo_root: str | None = None,
        tags: list[str] | None = None,
        include_expired: bool = False,
        include_proposed: bool = False,
        semantic: bool = True,
        limit: int = 5,
    ) -> dict[str, Any]:
        """Return KB matches that can satisfy a knowledge-link or handoff request."""
        return operator_service.kb_context_for_request(
            operator_agent_id=operator_agent_id,
            query=query,
            target_operator_agent_id=target_operator_agent_id,
            scope=scope,
            project=project,
            repo_root=repo_root,
            tags=tags or [],
            include_expired=include_expired,
            include_proposed=include_proposed,
            semantic=semantic,
            limit=limit,
        )

    @mcp.tool()
    def pbx_operator_kb_list_queries(
        operator_agent_id: str,
        misses: bool = False,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List recent KB retrieval queries for an operator."""
        return operator_service.list_kb_queries(
            operator_agent_id=operator_agent_id,
            misses=misses,
            limit=limit,
        )

    @mcp.tool()
    def pbx_operator_kb_get_query(
        operator_agent_id: str,
        query_id: str,
    ) -> dict[str, Any]:
        """Return one KB retrieval query with matches and feedback."""
        return operator_service.get_kb_query(
            operator_agent_id=operator_agent_id,
            query_id=query_id,
        )

    @mcp.tool()
    def pbx_operator_kb_feedback(
        operator_agent_id: str,
        feedback: str,
        query_id: str | None = None,
        match_id: str | None = None,
        kb_id: str | None = None,
        summary: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Record explicit operator feedback for a KB retrieval result or miss."""
        return operator_service.create_kb_feedback(
            operator_agent_id=operator_agent_id,
            query_id=query_id,
            match_id=match_id,
            kb_id=kb_id,
            feedback=feedback,
            summary=summary,
            metadata=metadata or {},
        )

    @mcp.tool()
    def pbx_operator_kb_compile_report(
        operator_agent_id: str,
        report_id: str,
        limit: int = 20,
    ) -> dict[str, Any]:
        """Compile explicit KB proposal candidates from an operator report."""
        return operator_service.compile_kb_candidates_from_report(
            operator_agent_id=operator_agent_id,
            report_id=report_id,
            limit=limit,
        )

    @mcp.tool()
    def pbx_operator_kb_run_index_jobs(limit: int = 100) -> dict[str, Any]:
        """Process queued operator KB index jobs."""
        return store.process_operator_kb_index_jobs(limit=limit)

    @mcp.tool()
    def pbx_operator_kb_rebuild_index() -> dict[str, Any]:
        """Queue and process a full operator KB SQLite index rebuild."""
        job = store.create_operator_kb_index_job(
            operation="rebuild",
            metadata={"requested_by": "mcp"},
        )
        result = store.process_operator_kb_index_jobs(limit=1000)
        return {"job": job, "result": result}

    @mcp.tool()
    def pbx_operator_kb_get(
        operator_agent_id: str,
        kb_id: str,
    ) -> dict[str, Any]:
        """Return one PBX-managed operator KB entry."""
        return operator_service.get_kb_entry(
            operator_agent_id=operator_agent_id,
            kb_id=kb_id,
        )

    @mcp.tool()
    def pbx_operator_kb_propose(
        operator_agent_id: str,
        title: str,
        summary: str,
        body: str,
        scope: str = "project",
        project: str | None = None,
        repo_root: str | None = None,
        git_remote: str | None = None,
        branch: str | None = None,
        tags: list[str] | None = None,
        source_knowledge_link_id: str | None = None,
        source_handoff_id: str | None = None,
        source_turn_ids: list[str] | None = None,
        stale_after: float | None = None,
        expires_at: float | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Propose durable operator knowledge for root-operator review."""
        return operator_service.propose_kb_entry(
            operator_agent_id=operator_agent_id,
            scope=scope,
            project=project,
            repo_root=repo_root,
            git_remote=git_remote,
            branch=branch,
            title=title,
            summary=summary,
            body=body,
            tags=tags or [],
            source_knowledge_link_id=source_knowledge_link_id,
            source_handoff_id=source_handoff_id,
            source_turn_ids=source_turn_ids or [],
            stale_after=stale_after,
            expires_at=expires_at,
            metadata=metadata or {},
        )

    @mcp.tool()
    def pbx_operator_kb_propose_from_link(
        operator_agent_id: str,
        link_id: str,
        title: str,
        summary: str | None = None,
        scope: str = "project",
        project: str | None = None,
        repo_root: str | None = None,
        git_remote: str | None = None,
        branch: str | None = None,
        tags: list[str] | None = None,
        include_turn_ids: list[str] | None = None,
        stale_after: float | None = None,
        expires_at: float | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Propose a KB entry from an operator knowledge-link transcript."""
        return operator_service.propose_kb_from_link(
            operator_agent_id=operator_agent_id,
            link_id=link_id,
            title=title,
            summary=summary,
            scope=scope,
            project=project,
            repo_root=repo_root,
            git_remote=git_remote,
            branch=branch,
            tags=tags or [],
            include_turn_ids=include_turn_ids or [],
            stale_after=stale_after,
            expires_at=expires_at,
            metadata=metadata or {},
        )

    @mcp.tool()
    def pbx_operator_kb_promote(
        operator_agent_id: str,
        kb_id: str,
        redaction_status: str = "clean",
        summary: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Promote a proposed KB entry into active canonical knowledge."""
        return operator_service.promote_kb_entry(
            operator_agent_id=operator_agent_id,
            kb_id=kb_id,
            redaction_status=redaction_status,
            summary=summary,
            metadata=metadata or {},
        )

    @mcp.tool()
    def pbx_operator_kb_update(
        operator_agent_id: str,
        kb_id: str,
        updates: dict[str, Any],
        redaction_status: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Edit a KB entry before or after publication."""
        return operator_service.update_kb_entry(
            operator_agent_id=operator_agent_id,
            kb_id=kb_id,
            updates=updates,
            redaction_status=redaction_status,
            metadata=metadata or {},
        )

    @mcp.tool()
    def pbx_operator_kb_reject(
        operator_agent_id: str,
        kb_id: str,
        summary: str,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Reject a proposed KB entry while preserving audit history."""
        return operator_service.reject_kb_entry(
            operator_agent_id=operator_agent_id,
            kb_id=kb_id,
            summary=summary,
            metadata=metadata or {},
        )

    @mcp.tool()
    def pbx_operator_kb_retire(
        operator_agent_id: str,
        kb_id: str,
        summary: str,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Retire an active operator KB entry."""
        return operator_service.retire_kb_entry(
            operator_agent_id=operator_agent_id,
            kb_id=kb_id,
            summary=summary,
            metadata=metadata or {},
        )

    @mcp.tool()
    def pbx_operator_kb_export(
        operator_agent_id: str,
        query: str | None = None,
        scope: str | None = None,
        project: str | None = None,
        repo_root: str | None = None,
        status: str | None = "active",
        tags: list[str] | None = None,
        include_expired: bool = False,
        limit: int = 500,
    ) -> dict[str, Any]:
        """Export operator KB entries as a portable JSON-compatible bundle."""
        return operator_service.export_kb_entries(
            operator_agent_id=operator_agent_id,
            query=query,
            scope=scope,
            project=project,
            repo_root=repo_root,
            status=status,
            tags=tags or [],
            include_expired=include_expired,
            limit=limit,
        )

    @mcp.tool()
    def pbx_operator_kb_import(
        operator_agent_id: str,
        bundle: dict[str, Any],
        import_status: str = "proposed",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Import a portable operator KB bundle."""
        return operator_service.import_kb_entries(
            operator_agent_id=operator_agent_id,
            bundle=bundle,
            import_status=import_status,
            metadata=metadata or {},
        )

    @mcp.tool()
    def pbx_operator_kb_seed(
        operator_agent_id: str,
        seed_type: str = "operator_self_seed",
        scope: str = "project",
        project: str | None = None,
        repo_root: str | None = None,
        git_remote: str | None = None,
        branch: str | None = None,
        prompt: str | None = None,
        delivery: str = "auto",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Start a manual operator KB seed run and deliver the seed prompt."""
        return operator_service.start_kb_seed_run(
            operator_agent_id=operator_agent_id,
            seed_type=seed_type,
            scope=scope,
            project=project,
            repo_root=repo_root,
            git_remote=git_remote,
            branch=branch,
            prompt=prompt,
            delivery=delivery,
            metadata=metadata or {},
        )

    @mcp.tool()
    def pbx_operator_kb_list_seed_runs(
        operator_agent_id: str,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List manual operator KB seed runs for a logical operator."""
        return operator_service.list_kb_seed_runs(
            operator_agent_id=operator_agent_id,
            status=status,
            limit=limit,
        )

    @mcp.tool()
    def pbx_operator_kb_get_seed_run(
        operator_agent_id: str,
        seed_run_id: str,
    ) -> dict[str, Any]:
        """Return one manual operator KB seed run."""
        return operator_service.get_kb_seed_run(
            operator_agent_id=operator_agent_id,
            seed_run_id=seed_run_id,
        )

    @mcp.tool()
    def pbx_operator_kb_update_seed_run(
        operator_agent_id: str,
        seed_run_id: str,
        status: str,
        summary: str | None = None,
        error: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Update manual operator KB seed-run status after proposing entries."""
        return operator_service.update_kb_seed_run(
            operator_agent_id=operator_agent_id,
            seed_run_id=seed_run_id,
            status=status,
            summary=summary,
            error=error,
            metadata=metadata or {},
        )

    @mcp.tool()
    def pbx_operator_create_handoff(
        operator_agent_id: str,
        source_agent_id: str,
        target_operator_agent_id: str,
        message: str,
        objective: str | None = None,
        source_operator_fork_id: str | None = None,
        target_caller_agent_id: str | None = None,
        target_operator_fork_id: str | None = None,
        knowledge_link_id: str | None = None,
        knowledge_turn_id: str | None = None,
        allowed_mutation_scope: str | None = None,
        execution_scope: dict[str, Any] | None = None,
        required_artifacts: list[Any] | None = None,
        artifact_bundle: list[Any] | None = None,
        expires_at: float | None = None,
        needs_ack: bool = True,
        summary: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create an executable operator-to-operator handoff workflow.

        Handoffs intended for Trusted Workbench lease approval must include a
        machine-readable ``execution_scope``. At minimum, provide an eligible
        ``action_class``, ``mutation_mode``, the source Operator's
        ``campaign_id``, the activated 64-character ``workspace_set_digest``,
        and bounded ``allowed_roots``/``exact_paths`` where applicable.
        Prose-only ``allowed_mutation_scope`` remains manual-only. Deployment,
        publication, provider, credential, authority, workspace-expansion, and
        destructive classes always require a one-time user approval.
        """
        return operator_service.create_handoff(
            operator_agent_id=operator_agent_id,
            source_agent_id=source_agent_id,
            target_operator_agent_id=target_operator_agent_id,
            message=message,
            objective=objective,
            source_operator_fork_id=source_operator_fork_id,
            target_caller_agent_id=target_caller_agent_id,
            target_operator_fork_id=target_operator_fork_id,
            knowledge_link_id=knowledge_link_id,
            knowledge_turn_id=knowledge_turn_id,
            allowed_mutation_scope=allowed_mutation_scope,
            execution_scope=execution_scope or {},
            required_artifacts=required_artifacts or [],
            artifact_bundle=artifact_bundle or [],
            expires_at=expires_at,
            needs_ack=needs_ack,
            summary=summary,
            metadata=metadata or {},
        )

    @mcp.tool()
    def pbx_operator_reconcile_handoff(
        operator_agent_id: str,
        handoff_id: str,
        reason: str,
        replacement_handoff_ids: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Supersede one delivered source-owned handoff as the exact root Operator."""
        return operator_service.reconcile_handoff(
            operator_agent_id=operator_agent_id,
            handoff_id=handoff_id,
            reason=reason,
            replacement_handoff_ids=replacement_handoff_ids or [],
            metadata=metadata or {},
        )

    @mcp.tool()
    def pbx_operator_deliver_caller(
        operator_agent_id: str,
        target_caller_agent_id: str,
        message: str,
        purpose: str,
        delivery: str = "auto",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Send one bounded audited root-Operator request to an exact caller."""
        return operator_delivery_call(
            operator_service.deliver_direct_caller_message,
            operator_agent_id=operator_agent_id,
            target_caller_agent_id=target_caller_agent_id,
            message=message,
            purpose=purpose,
            delivery=delivery,
            metadata=metadata or {},
        )

    @mcp.tool()
    def pbx_operator_list_handoffs(
        operator_agent_id: str | None = None,
        source_agent_id: str | None = None,
        target_operator_agent_id: str | None = None,
        target_caller_agent_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List executable operator handoffs."""
        return operator_service.list_handoffs(
            operator_agent_id=operator_agent_id,
            source_agent_id=source_agent_id,
            target_operator_agent_id=target_operator_agent_id,
            target_caller_agent_id=target_caller_agent_id,
            status=status,
            limit=limit,
        )

    @mcp.tool()
    def pbx_operator_get_handoff(
        handoff_id: str,
        operator_agent_id: str | None = None,
    ) -> dict[str, Any]:
        """Return a single operator handoff workflow."""
        return operator_service.get_handoff(
            handoff_id=handoff_id,
            operator_agent_id=operator_agent_id,
        )

    @mcp.tool()
    def pbx_operator_list_handoff_completions(
        operator_agent_id: str,
        delivery_status: str | None = None,
        unacknowledged_only: bool = True,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """List completion receipts visible to one exact Operator identity."""
        return operator_service.list_handoff_completion_deliveries_for_operator(
            operator_agent_id=operator_agent_id,
            delivery_status=delivery_status,
            unacknowledged_only=unacknowledged_only,
            limit=limit,
        )

    @mcp.tool()
    def pbx_operator_ack_handoff_completion(
        operator_agent_id: str,
        completion_delivery_id: str,
    ) -> dict[str, Any]:
        """Acknowledge one source-addressed handoff completion receipt."""
        return operator_service.acknowledge_handoff_completion(
            operator_agent_id=operator_agent_id,
            completion_delivery_id=completion_delivery_id,
        )

    @mcp.tool()
    def pbx_operator_retry_handoff_completion(
        operator_agent_id: str,
        completion_delivery_id: str,
    ) -> dict[str, Any]:
        """Retry delivery of one pending or failed completion receipt."""
        return operator_delivery_call(
            operator_service.retry_handoff_completion_delivery,
            operator_agent_id=operator_agent_id,
            completion_delivery_id=completion_delivery_id,
        )

    @mcp.tool()
    def pbx_operator_preflight_handoff(
        operator_agent_id: str,
        handoff_id: str,
        delivery: str = "auto",
    ) -> dict[str, Any]:
        """Dry-run operator handoff delivery and return target/pane readiness."""
        return operator_service.preflight_handoff_delivery(
            operator_agent_id=operator_agent_id,
            handoff_id=handoff_id,
            delivery=delivery,
        )

    @mcp.tool()
    def pbx_operator_preflight_broker_checkpoint(
        operator_agent_id: str,
        target_fork_agent_id: str,
        handoff_id: str,
    ) -> dict[str, Any]:
        """Validate one exact root-owned edit-fork broker checkpoint."""
        return operator_broker_service.preflight(
            root_operator_agent_id=operator_agent_id,
            target_fork_agent_id=target_fork_agent_id,
            handoff_id=handoff_id,
        )

    @mcp.tool()
    def pbx_operator_request_broker_checkpoint(
        operator_agent_id: str,
        target_fork_agent_id: str,
        handoff_id: str,
    ) -> dict[str, Any]:
        """Request local TUI execution of an exact broker checkpoint."""
        return operator_broker_service.request(
            root_operator_agent_id=operator_agent_id,
            target_fork_agent_id=target_fork_agent_id,
            handoff_id=handoff_id,
        )

    @mcp.tool()
    def pbx_operator_get_broker_checkpoint(
        operator_agent_id: str,
        request_id: str,
    ) -> dict[str, Any]:
        """Return one root-owned broker request and its durable evidence."""
        return operator_broker_service.get(
            root_operator_agent_id=operator_agent_id,
            request_id=request_id,
        )

    @mcp.tool()
    def pbx_operator_validate_broker_checkpoint(
        operator_agent_id: str,
        request_id: str,
        action_transaction_id: str,
    ) -> dict[str, Any]:
        """Validate one exact terminal broker receipt before campaign completion."""
        return operator_broker_service.validate(
            root_operator_agent_id=operator_agent_id,
            request_id=request_id,
            action_transaction_id=action_transaction_id,
        )

    @mcp.tool()
    def pbx_operator_cancel_broker_checkpoint(
        operator_agent_id: str,
        request_id: str,
        reason: str,
    ) -> dict[str, Any]:
        """Cancel one pending root-owned broker request before it is claimed."""
        return operator_broker_service.cancel(
            root_operator_agent_id=operator_agent_id,
            request_id=request_id,
            reason=reason,
        )

    @mcp.tool()
    def pbx_operator_approve_handoff(
        operator_agent_id: str,
        handoff_id: str,
        delivery: str = "auto",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Approve and deliver an operator handoff, or mark it pending launch."""
        return operator_delivery_call(
            operator_service.approve_handoff,
            operator_agent_id=operator_agent_id,
            handoff_id=handoff_id,
            delivery=delivery,
            metadata=metadata or {},
        )

    @mcp.tool()
    def pbx_operator_ack_handoff(
        operator_agent_id: str,
        handoff_id: str,
        summary: str,
        status: str = "acknowledged",
        detail: str | None = None,
        artifact_bundle: list[Any] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Acknowledge receipt or start of an operator handoff."""
        return operator_service.ack_handoff(
            operator_agent_id=operator_agent_id,
            handoff_id=handoff_id,
            status=status,
            summary=summary,
            detail=detail,
            artifact_bundle=artifact_bundle or [],
            metadata=metadata or {},
        )

    @mcp.tool()
    def pbx_operator_update_handoff(
        operator_agent_id: str,
        handoff_id: str,
        status: str,
        summary: str,
        detail: str | None = None,
        artifact_bundle: list[Any] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Update an operator handoff to running, blocked, failed, or complete."""
        return operator_delivery_call(
            operator_service.update_handoff,
            operator_agent_id=operator_agent_id,
            handoff_id=handoff_id,
            status=status,
            summary=summary,
            detail=detail,
            artifact_bundle=artifact_bundle or [],
            metadata=metadata or {},
        )

    @mcp.tool()
    def pbx_register_agent(
        agent_id: str,
        project: str,
        name: str | None = None,
        agent_type: str = "caller",
        metadata: dict[str, Any] | None = None,
        pbx_active: bool = True,
    ) -> dict[str, Any]:
        logger.debug("mcp.tool.start name=pbx_register_agent agent_id=%s", agent_id)
        actor = messaging_identity.get()
        if actor is not None:
            current = store.get_agent(actor.agent_id)
            if not current or current["project"] != project or agent_type != "caller":
                raise ValueError("managed registration requires the existing caller identity")
            goal = {
                key: value for key, value in (metadata or {}).items()
                if key in {"goal", "task_goal"} and isinstance(value, str)
            }
            if goal:
                current = store.merge_agent_metadata(actor.agent_id, goal)
            if current and current["pbx_active"] != pbx_active:
                current = store.set_agent_pbx_active(actor.agent_id, pbx_active)
            if current is None:
                raise ValueError("managed Agent is no longer registered")
            return current
        request_metadata = metadata or {}
        enriched_metadata = (
            enrich_codex_session_metadata(request_metadata)
            if str(agent_type).strip().lower() == "caller"
            else request_metadata
        )
        request = AgentRegisterRequest(
            agent_id=agent_id,
            project=project,
            name=name,
            agent_type=agent_type,  # type: ignore[arg-type]
            metadata=enriched_metadata,
            pbx_active=pbx_active,
        )
        violation = store.agent_registration_identity_violation_payload(request)
        if violation is not None:
            store.append_event("agent_registration_identity_violation", violation, agent_id)
            raise ValueError(str(violation["reason"]))
        agent = store.register_agent(request)
        store.bind_registered_managed_tmux_session(agent)
        registered_project = str(agent.get("project") or project)
        registered_agent_type = str(agent.get("agent_type") or agent_type)
        store.append_event(
            "agent_registered",
            {
                "agent_id": agent_id,
                "project": registered_project,
                "agent_type": registered_agent_type,
                "pbx_active": pbx_active,
            },
            agent_id,
        )
        if registered_project != project:
            store.append_event(
                "agent_registration_project_canonicalized",
                {
                    "agent_id": agent_id,
                    "requested_project": project,
                    "project": registered_project,
                    "agent_type": registered_agent_type,
                    "pbx_active": pbx_active,
                },
                agent_id,
            )
        logger.debug("mcp.tool.finish name=pbx_register_agent agent_id=%s", agent_id)
        return agent

    @mcp.tool()
    def pbx_set_active(agent_id: str, active: bool) -> dict[str, Any]:
        """Mark whether this agent session is actively using Agent PBX."""
        logger.debug(
            "mcp.tool.start name=pbx_set_active agent_id=%s active=%s",
            agent_id,
            active,
        )
        agent = store.set_agent_pbx_active(agent_id, active)
        if agent is None:
            raise ValueError("agent not registered")
        store.append_event(
            "agent_pbx_active_changed",
            {"agent_id": agent_id, "pbx_active": active},
            agent_id,
        )
        logger.debug(
            "mcp.tool.finish name=pbx_set_active agent_id=%s active=%s",
            agent_id,
            active,
        )
        return agent

    @mcp.tool()
    def pbx_report_turn(
        agent_id: str,
        project: str,
        summary: str,
        detail: str,
        status: str = "done",
        needs_input: bool = False,
        plan_options: list[str | dict[str, Any]] | None = None,
        reporting_agent_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        logger.debug("mcp.tool.start name=pbx_report_turn agent_id=%s status=%s", agent_id, status)
        agent = store.get_agent(agent_id)
        if agent is None:
            raise ValueError("agent not registered")
        request = store.report_request_with_identity_metadata(
            ReportCreateRequest(
                project=project,
                status=status,
                summary=summary,
                detail=detail,
                needs_input=needs_input,
                plan_options=plan_options or [],
                reporting_agent_id=reporting_agent_id,
                metadata=metadata or {},
            )
        )
        requested_project = request.project
        request = store.report_request_with_canonical_project(agent, request)
        if request.project != requested_project:
            store.append_event(
                "report_project_canonicalized",
                {
                    "agent_id": agent_id,
                    "requested_project": requested_project,
                    "project": request.project,
                },
                agent_id,
            )
        violation = store.report_identity_violation_payload(agent_id, request)
        if violation is not None:
            store.append_event("report_identity_violation", violation, agent_id)
            raise ValueError(str(violation["reason"]))
        report = store.create_report(
            agent_id,
            request,
        )
        store.append_event(
            "report_created",
            {
                "report_id": report["report_id"],
                "agent_id": agent_id,
                "status": status,
                "summary": summary,
                "needs_input": needs_input,
                "suppress_tui_alerts": bool(
                    isinstance(request.metadata, dict)
                    and request.metadata.get("suppress_tui_alerts")
                ),
                "created_at": report["created_at"],
            },
            report["report_id"],
        )
        if str(agent.get("agent_type") or "") == "operator":
            report_metadata = report.get("metadata") if isinstance(report.get("metadata"), dict) else {}
            if any(
                key in report_metadata
                for key in ("operator_kb_candidates", "kb_candidates", "kb_proposals")
            ):
                try:
                    operator_service.compile_kb_candidates_from_report(
                        operator_agent_id=agent_id,
                        report=report,
                    )
                except Exception as exc:  # noqa: BLE001 - preserve report delivery.
                    store.append_event(
                        "operator_kb_report_compile_failed",
                        {
                            "report_id": report["report_id"],
                            "agent_id": agent_id,
                            "error": str(exc),
                        },
                        report["report_id"],
                    )
        append_joplin_report_log(store, joplin, report)
        logger.debug(
            "mcp.tool.finish name=pbx_report_turn agent_id=%s report_id=%s",
            agent_id,
            report["report_id"],
        )
        return report

    @mcp.tool()
    def pbx_operator_start_campaign(
        operator_agent_id: str,
        title: str,
        objective: str,
        criteria: list[str] | None = None,
        assignments: list[dict[str, Any]] | None = None,
        delivery: str = "auto",
    ) -> dict[str, Any]:
        """Start a tracked operator campaign and dispatch caller assignments."""
        parsed_assignments = [
            OperatorAssignmentCreate(**assignment)
            for assignment in (assignments or [])
        ]
        return operator_delivery_call(
            operator_service.start_campaign,
            operator_agent_id=operator_agent_id,
            title=title,
            objective=objective,
            criteria=criteria or [],
            assignments=parsed_assignments,
            delivery=delivery,
        )

    @mcp.tool()
    def pbx_operator_send_followup(
        operator_agent_id: str,
        campaign_id: str,
        target_agent_id: str,
        message: str,
        assignment_id: str | None = None,
        operator_fork_id: str | None = None,
        fork_track_id: str | None = None,
        delivery: str = "auto",
        delivery_request_id: str | None = None,
        delivery_topology: str | None = None,
    ) -> dict[str, Any]:
        """Send a tracked campaign follow-up to a caller agent."""
        return operator_delivery_call(
            operator_service.send_followup,
            operator_agent_id=operator_agent_id,
            campaign_id=campaign_id,
            target_agent_id=target_agent_id,
            message=message,
            assignment_id=assignment_id,
            operator_fork_id=operator_fork_id,
            fork_track_id=fork_track_id,
            delivery=delivery,
            delivery_request_id=delivery_request_id,
            delivery_topology=delivery_topology,
        )

    @mcp.tool()
    def pbx_operator_route_review_escalation(
        operator_agent_id: str,
        review_fork_id: str,
        message: str,
        route: str = "primary_idle_edit_fork",
        campaign_id: str | None = None,
        assignment_id: str | None = None,
        delivery: str = "auto",
    ) -> dict[str, Any]:
        """Route a review-fork edit escalation through the root operator or edit fork."""
        return operator_delivery_call(
            operator_service.route_review_escalation,
            operator_agent_id=operator_agent_id,
            review_fork_id=review_fork_id,
            message=message,
            route=route,
            campaign_id=campaign_id,
            assignment_id=assignment_id,
            delivery=delivery,
        )

    @mcp.tool()
    def pbx_operator_request_project_spawn(
        operator_agent_id: str,
        review_fork_id: str,
        project_name: str,
        instructions: str,
        mode: str = "empty",
        target_slug: str | None = None,
        campaign_id: str | None = None,
        assignment_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Request operator approval to create a sibling project and launch a caller."""
        return operator_service.request_project_spawn(
            operator_agent_id=operator_agent_id,
            review_fork_id=review_fork_id,
            project_name=project_name,
            instructions=instructions,
            mode=mode,
            target_slug=target_slug,
            campaign_id=campaign_id,
            assignment_id=assignment_id,
            metadata=metadata or {},
        )

    @mcp.tool()
    def pbx_operator_campaign_status(
        operator_agent_id: str | None = None,
        campaign_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Return tracked operator campaign state."""
        return operator_service.campaign_status(
            operator_agent_id=operator_agent_id,
            campaign_id=campaign_id,
            status=status,
            limit=limit,
        )

    @mcp.tool()
    def pbx_operator_report_assignment(
        operator_agent_id: str,
        campaign_id: str,
        assignment_id: str,
        state: str,
        summary: str,
        detail: str,
    ) -> dict[str, Any]:
        """Record operator review state for a campaign assignment."""
        return operator_service.report_assignment(
            operator_agent_id=operator_agent_id,
            campaign_id=campaign_id,
            assignment_id=assignment_id,
            state=state,
            summary=summary,
            detail=detail,
        )

    @mcp.tool()
    def pbx_operator_finish_campaign(
        operator_agent_id: str,
        campaign_id: str,
        status: str,
        summary: str,
        detail: str,
    ) -> dict[str, Any]:
        """Record final state for an operator campaign."""
        return operator_service.finish_campaign(
            operator_agent_id=operator_agent_id,
            campaign_id=campaign_id,
            status=status,
            summary=summary,
            detail=detail,
        )

    @mcp.tool()
    def pbx_operator_create_campaign_successor(
        operator_agent_id: str,
        predecessor_campaign_id: str,
    ) -> dict[str, Any]:
        """Create one recovery successor without changing terminal history."""
        return operator_service.create_campaign_successor(
            operator_agent_id=operator_agent_id,
            predecessor_campaign_id=predecessor_campaign_id,
        )

    @mcp.tool()
    def pbx_joplin_status() -> dict[str, Any]:
        """Return Agent PBX Joplin integration status."""
        if joplin is None:
            return JoplinService().status()
        return joplin.status()

    @mcp.tool()
    def pbx_joplin_create_document(
        agent_id: str,
        project: str,
        title: str,
        body: str,
        session_id: str | None = None,
        mermaid_blocks: list[str] | None = None,
        assets: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Create a scoped Markdown note in the Agent PBX Joplin notebook."""
        if joplin is None or not joplin.config.configured:
            raise ValueError("Joplin is not configured")
        agent = store.get_agent(agent_id) or {
            "agent_id": agent_id,
            "project": project,
            "metadata": {"session_id": session_id} if session_id else {},
        }
        return joplin.create_document(
            agent=agent,
            title=title,
            body=body,
            session_id=session_id,
            mermaid_blocks=mermaid_blocks or [],
            assets=assets or [],
        )

    @mcp.tool()
    def pbx_pr_context(agent_id: str, pr_number: int) -> dict[str, Any]:
        """Return read-only GitHub pull request context for an agent project."""
        if pull_requests is None:
            raise ValueError("Pull request integration is not configured")
        agent = store.get_agent(agent_id)
        if agent is None:
            raise ValueError("agent not registered")
        return pull_requests.detail_for_agent(agent, pr_number)

    @mcp.tool()
    def pbx_issue_context(agent_id: str, issue_number: int) -> dict[str, Any]:
        """Return read-only GitHub issue context for an agent project."""
        if issues is None:
            raise ValueError("Issue integration is not configured")
        agent = store.get_agent(agent_id)
        if agent is None:
            raise ValueError("agent not registered")
        return issues.detail_for_agent(agent, issue_number)

    @mcp.tool()
    async def pbx_poll_commands(
        agent_id: str,
        wait_seconds: float = 25,
        limit: int = 10,
        max_wait_seconds: float | None = None,
        interval_seconds: float = 5,
    ) -> list[dict[str, Any]]:
        logger.debug("mcp.tool.start name=pbx_poll_commands agent_id=%s", agent_id)
        if not legacy_polling_enabled:
            raise ValueError(
                "Legacy nohup polling is disabled; use the native tmux/event path "
                "or enable AGENT_PBX_COMPAT_POLLING."
            )
        if store.get_agent(agent_id) is None:
            raise ValueError("agent not registered")
        commands = await poll_commands_until(
            store,
            agent_id,
            wait_seconds=wait_seconds,
            max_wait_seconds=max_wait_seconds,
            interval_seconds=interval_seconds,
            limit=limit,
        )
        store.record_poll(agent_id, delivered_count=len(commands))
        for command in commands:
            store.append_event(
                "command_delivered",
                {
                    "command_id": command["command_id"],
                    "agent_id": agent_id,
                    "type": command["type"],
                },
                command["command_id"],
            )
        logger.debug(
            "mcp.tool.finish name=pbx_poll_commands agent_id=%s delivered=%s",
            agent_id,
            len(commands),
        )
        return commands

    @mcp.tool()
    def pbx_ack_command(
        command_id: str, agent_id: str, result: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        logger.debug("mcp.tool.start name=pbx_ack_command command_id=%s", command_id)
        request = CommandAckRequest(agent_id=agent_id, result=result or {})
        existing = store.get_command(command_id)
        if existing is None:
            raise ValueError("command not found")
        if existing["agent_id"] != request.agent_id:
            raise ValueError("command is not owned by agent")
        if existing["status"] != "delivered":
            raise ValueError(f"command is {existing['status']}, not delivered")
        command = store.ack_command(
            command_id, request.agent_id, request.result
        )
        if command is None:
            raise ValueError("command is no longer delivered for agent")
        store.append_event(
            "command_acked",
            {
                "command_id": command_id,
                "agent_id": command["agent_id"],
                "result": result or {},
            },
            command_id,
        )
        logger.debug("mcp.tool.finish name=pbx_ack_command command_id=%s", command_id)
        return command

    @mcp.tool()
    def pbx_queue_command(
        command_type: str,
        payload: dict[str, Any] | None = None,
        agent_id: str | None = None,
    ) -> dict[str, Any]:
        logger.debug(
            "mcp.tool.start name=pbx_queue_command agent_id=%s type=%s",
            agent_id,
            command_type,
        )
        if agent_id is not None and store.get_agent(agent_id) is None:
            raise ValueError("agent not registered")
        command = store.create_command(
            CommandCreateRequest(
                agent_id=agent_id,
                type=command_type,  # type: ignore[arg-type]
                payload=payload or {},
            )
        )
        store.append_event(
            "command_queued",
            {
                "command_id": command["command_id"],
                "agent_id": agent_id,
                "type": command_type,
            },
            command["command_id"],
        )
        append_joplin_command_log(store, joplin, command)
        logger.debug(
            "mcp.tool.finish name=pbx_queue_command command_id=%s",
            command["command_id"],
        )
        return command

    publish_mcp_tool_manifest(mcp, store)
    return mcp


def append_joplin_command_log(
    store: Store,
    joplin: JoplinService | None,
    command: dict[str, Any],
) -> None:
    if joplin is None or not joplin.config.configured:
        return
    try:
        joplin.append_command_log(store, command)
    except Exception as exc:  # noqa: BLE001 - MCP command queuing must not fail logs
        store.append_event(
            "joplin_log_failed",
            {
                "agent_id": command.get("agent_id"),
                "command_id": command.get("command_id"),
                "message": str(exc),
            },
            str(command.get("command_id") or ""),
        )


def append_joplin_report_log(
    store: Store,
    joplin: JoplinService | None,
    report: dict[str, Any],
) -> None:
    if joplin is None or not joplin.config.configured:
        return
    try:
        joplin.append_report_log(store, report)
    except Exception as exc:  # noqa: BLE001 - MCP reports must not fail logs
        store.append_event(
            "joplin_log_failed",
            {
                "agent_id": report.get("agent_id"),
                "report_id": report.get("report_id"),
                "message": str(exc),
            },
            str(report.get("report_id") or ""),
        )


def create_mcp_asgi_app(
    store: Store,
    config: ServerConfig,
    joplin: JoplinService | None = None,
    pull_requests: PullRequestService | None = None,
    issues: IssueService | None = None,
    messaging: AgentMessagingService | None = None,
    scope_permissions: ScopePermissions | None = None,
    continuations: Continuations | None = None,
    plugin_campaigns: PluginCampaigns | None = None,
    plugin_workspaces: PluginWorkspaces | None = None,
    scheduler: SchedulerAdapter | None = None,
    capture: CaptureBroker | None = None,
    plugin_notes: PluginNoteReader | None = None,
) -> tuple[ASGIApp, FastMCP]:
    mcp = build_mcp_server(
        store,
        joplin=joplin,
        pull_requests=pull_requests,
        issues=issues,
        legacy_polling_enabled=config.legacy_polling_enabled,
        messaging=messaging,
        scope_permissions=scope_permissions,
        continuations=continuations,
        plugin_campaigns=plugin_campaigns,
        plugin_workspaces=plugin_workspaces,
        scheduler=scheduler,
        capture=capture,
        plugin_notes=plugin_notes,
    )
    return BearerAuthASGIMiddleware(mcp.streamable_http_app(), store, config, messaging), mcp


class BearerAuthASGIMiddleware:
    def __init__(
        self, app: ASGIApp, store: Store, config: ServerConfig,
        messaging: AgentMessagingService | None = None,
    ) -> None:
        self.app = app
        self.store = store
        self.config = config
        self.messaging = messaging

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not self._auth_required():
            await self.app(scope, receive, send)
            return

        token = self._bearer_token(scope)
        if token is None:
            await JSONResponse({"detail": "bearer token required"}, status_code=401)(
                scope, receive, send
            )
            return
        authenticated = bool(
            self.config.token and constant_time_equal(token, self.config.token)
        )
        if not authenticated:
            record = self.store.verify_token(token)
            if record is None:
                await JSONResponse({"detail": "invalid bearer token"}, status_code=403)(
                    scope, receive, send
                )
                return
            role = str(record.role or "").strip().lower()
            if role == "observer" or str(record.kind).strip().lower() == "observer":
                await JSONResponse(
                    {"detail": "controller role required"}, status_code=403
                )(scope, receive, send)
                return
            if record.kind == MESSAGING_TOKEN_KIND:
                identity = self.messaging.authenticate(record) if self.messaging else None
                if identity is None:
                    await JSONResponse(
                        {"detail": "managed Agent credential is stale or unavailable"},
                        status_code=403,
                    )(scope, receive, send)
                    return
                context = messaging_identity.set(identity)
                try:
                    await self.app(scope, receive, send)
                finally:
                    messaging_identity.reset(context)
                return
            if record.allowed_agent_ids:
                await JSONResponse(
                    {"detail": "scoped controller cannot use the global MCP surface"},
                    status_code=403,
                )(scope, receive, send)
                return
            if record.audience and record.audience != self.config.remote_audience:
                await JSONResponse(
                    {"detail": "token audience mismatch"}, status_code=403
                )(scope, receive, send)
                return
        context_token = _authenticated_controller.set(True)
        try:
            await self.app(scope, receive, send)
        finally:
            _authenticated_controller.reset(context_token)

    def _auth_required(self) -> bool:
        if self.config.lan_bound and not self.config.allow_insecure_lan:
            return True
        if self.config.token:
            return True
        return self.store.has_tokens()

    @staticmethod
    def _bearer_token(scope: Scope) -> str | None:
        for key, value in scope.get("headers", []):
            if key.lower() == b"authorization":
                text = value.decode("latin1")
                prefix = "Bearer "
                if text.startswith(prefix):
                    return text[len(prefix) :]
        return None
