"""Controller-only issuance of one managed Agent messaging credential."""

from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, Field

from ..agent_messaging import AgentMessagingService
from ..auth import ClientPrincipal, require_global_controller


class AgentMessagingCredentialRequest(BaseModel):
    codex_session_id: str = Field(min_length=1, max_length=240)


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
