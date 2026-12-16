"""Local owner review endpoints for typed capture jobs."""

from fastapi import APIRouter, Depends
from pydantic import Field

from ..agent_plugins.routes import Payload, _call, require_local_owner


class CaptureDecision(Payload):
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    approve: bool


def register_capture_routes(app, capture):
    router = APIRouter(prefix="/v1/demo-capture", dependencies=[Depends(require_local_owner)])

    @router.get("", include_in_schema=False)
    def jobs():
        return {"jobs": capture.list()}

    @router.post("/{job}/decision", include_in_schema=False)
    def decide(job: str, decision: CaptureDecision):
        return _call(capture.approve, job, decision.digest, decision.approve)

    @router.post("/{job}/stop", include_in_schema=False)
    def stop(job: str):
        return _call(capture.status, None, job, stop=True)

    app.include_router(router)
