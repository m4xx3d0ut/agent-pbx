"""Authenticated owner review for brokered scope requests."""

from __future__ import annotations

from hashlib import sha256

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel

from ..auth import ClientPrincipal, require_global_controller
from ..scope_permissions import ScopePermissions
from ..security import constant_time_equal


class ScopeDecision(BaseModel):
    digest: str
    mode: str


class ScopeRevision(BaseModel):
    operation: str


def register_scope_permissions(
    app: FastAPI, scopes: ScopePermissions, review_digest: str
) -> None:
    def reviewer(
        principal: ClientPrincipal = Depends(require_global_controller),
        owner_key: str = Header(default="", alias="X-Agent-PBX-Scope-Review"),
    ) -> str:
        if principal.token_id is None or not constant_time_equal(
            sha256(owner_key.encode()).hexdigest(),
            review_digest,
        ):
            raise HTTPException(403, "authenticated owner controller required")
        return principal.token_id

    @app.get("/v1/scope-permissions")
    def review(_owner: str = Depends(reviewer)):
        return scopes.review()

    @app.get("/v1/scope-permissions/attention")
    def attention(_controller: ClientPrincipal = Depends(require_global_controller)):
        return {"pending": scopes.pending_count()}

    @app.post("/v1/scope-permissions/requests/{request_id}/decision")
    def decide(
        request_id: str, decision: ScopeDecision, owner: str = Depends(reviewer)
    ):
        try:
            return scopes.decide(request_id, decision.digest, decision.mode, owner)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/v1/scope-permissions/rules/{rule_id}/revoke")
    def revoke(rule_id: str, owner: str = Depends(reviewer)):
        try:
            scopes.revoke(rule_id, owner)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"id": rule_id, "state": "revoked"}

    @app.post("/v1/scope-permissions/rules/{rule_id}/revision")
    def revision(rule_id: str, change: ScopeRevision, owner: str = Depends(reviewer)):
        try:
            return scopes.propose_revision(rule_id, change.operation, owner)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
