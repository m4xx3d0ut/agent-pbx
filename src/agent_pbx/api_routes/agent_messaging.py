"""Controller-side managed messaging credentials and DM scope review."""

from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from ..agent_messaging import AgentMessagingService, message_uuid
from ..auth import ClientPrincipal, require_global_controller
from ..message_scope import ScopeDecision


class AgentMessagingCredentialRequest(BaseModel):
    codex_session_id: str = Field(min_length=1, max_length=240)


class MessageScopeCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: str = Field(max_length=36)
    sender_id: str = Field(min_length=1, max_length=120)
    recipient_id: str = Field(min_length=1, max_length=120)
    reason: str = Field(min_length=1, max_length=600)
    campaign_id: str | None = Field(default=None, max_length=36)


class MessageScopeDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: ScopeDecision
    allow_reply: bool = False


def register_messaging_issuer(app: FastAPI, messaging: AgentMessagingService) -> None:
    @app.get("/v2/agents/{agent_id}/messaging-interruption", include_in_schema=False)
    async def messaging_interruption(
        agent_id: str,
        _controller: ClientPrincipal = Depends(require_global_controller),
    ) -> dict[str, str | None]:
        return {"command_id": messaging.delivery.latest_message_interruption(agent_id)}

    @app.post("/v2/agents/{agent_id}/messaging-credential", include_in_schema=False)
    async def issue_credential(
        agent_id: str,
        payload: AgentMessagingCredentialRequest,
        controller: ClientPrincipal = Depends(require_global_controller),
    ) -> dict[str, str]:
        if controller.token_id is None:
            raise HTTPException(403, "authenticated controller required")
        try:
            return messaging.issue(agent_id, payload.codex_session_id)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    if messaging.scopes is not None:
        register_message_scope_review(app, messaging)


def register_message_scope_review(app: FastAPI, messaging: AgentMessagingService) -> None:
    scopes = messaging.require_message_scopes()

    def controller_id(controller: ClientPrincipal) -> str:
        if controller.token_id is None:
            raise HTTPException(403, "authenticated controller required")
        return controller.token_id

    @app.get("/v2/messages/scopes", include_in_schema=False)
    def list_message_scopes(
        summary: bool = False,
        controller: ClientPrincipal = Depends(require_global_controller),
    ) -> dict[str, object]:
        controller_id(controller)
        if summary:
            return {"pending_count": scopes.pending_count()}
        roster = []
        for row in messaging.store.list_agents(include_hidden=True):
            try:
                agent = scopes.participant(row["agent_id"])
            except ValueError:
                continue
            roster.append({"id": agent["agent_id"], "type": agent["agent_type"]})
        return {"requests": scopes.list(), "roster": roster}

    @app.post("/v2/messages/scopes", include_in_schema=False)
    def create_message_scope(
        payload: MessageScopeCreateRequest, controller: ClientPrincipal = Depends(require_global_controller),
    ) -> dict[str, object]:
        actor = controller_id(controller)
        try:
            request_id = message_uuid(payload.request_id)
            return scopes.request(
                request_id=request_id, sender=payload.sender_id, recipient=payload.recipient_id,
                reason=payload.reason, message_id=request_id,
                campaign_id=message_uuid(payload.campaign_id) if payload.campaign_id else None,
                requested_by=f"controller:{actor}",
            )
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/v2/messages/scopes/{request_id}/decision", include_in_schema=False)
    def decide_message_scope(
        request_id: str, payload: MessageScopeDecisionRequest,
        controller: ClientPrincipal = Depends(require_global_controller),
    ) -> dict[str, object]:
        actor = controller_id(controller)
        try:
            return scopes.review(message_uuid(request_id), payload.decision, actor, allow_reply=payload.allow_reply)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/v2/messages/scopes/{request_id}/prompt-sender", include_in_schema=False)
    def prompt_message_scope_sender(
        request_id: str, controller: ClientPrincipal = Depends(require_global_controller),
    ) -> dict[str, object]:
        controller_id(controller)
        try:
            return messaging.prompt_scope_sender(scopes.get(message_uuid(request_id)))
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
