"""Opt-in Scheduler integration with the local controller and managed terminals."""

from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import os
from contextlib import asynccontextmanager, contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from .agent_messaging import messaging_identity, session_id
from .agent_plugins import contracts
from .agent_plugins.continuations import Continuations, Thread
from .agent_plugins.routes import require_local_owner
from .terminal_delivery import IdleTargetDeliveryRequest

LOG = logging.getLogger(__name__)
ACTIVE_ASSIGNMENTS = {"pending", "sent", "acknowledged", "running", "working", "waiting"}


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision_id: str
    revision: int = Field(ge=1)
    plan_sha: str = Field(pattern="^[0-9a-f]{64}$")
    action: str
    value: Any = None


class Proposal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: str
    plan: dict


def configured_scheduler(store, db_parent, continuations: Continuations):
    if os.environ.get("AGENT_PBX_CRON_SCHEDULER_ENABLED") != "1":
        return None
    return SchedulerAdapter(store, Path(db_parent), continuations)


class SchedulerAdapter:
    def __init__(self, store, root: Path, continuations: Continuations):
        from pbx_cron_scheduler import HOST_API_VERSION
        from pbx_cron_scheduler.engine import Scheduler
        from pbx_cron_scheduler.store import Ledger

        if HOST_API_VERSION != "agent-pbx.kronos/v1":
            raise ValueError("The local Scheduler requires the matching Kronos host contract")
        self.store = store
        self.continuations = continuations
        self.root = root
        self.delivery = None
        self.workflows = {}
        workflow_path = os.environ.get("AGENT_PBX_CRON_WORKFLOW_FILE")
        if workflow_path:
            with Path(workflow_path).open("rb") as handle:
                raw = handle.read(262145)
            if len(raw) > 262144:
                raise ValueError("Scheduler workflow registry exceeds its size limit")
            self.workflows = json.loads(raw)
            if not isinstance(self.workflows, dict):
                raise ValueError("Scheduler workflow registry must be an object")
        self.engine = Scheduler(
            Ledger(root / "cron-scheduler.sqlite"), self.identity, self.authorize,
            self.dispatch, workflow=self.workflow,
        )

    def identity(self, agent_id):
        from pbx_cron_scheduler.models import Identity

        row = self.store.get_agent(agent_id)
        if not row or not row.get("pbx_active") or row.get("hidden_at"):
            raise ValueError("Scheduler Agent or Operator is unavailable")
        role = row.get("agent_type") or "caller"
        project = row.get("project")
        thread = session_id(row)
        if role not in {"caller", "operator"} or not project or not thread:
            raise ValueError("Scheduler needs a registered Agent or Operator with a retained thread")
        return Identity(agent_id, project, role, thread)

    def actor(self):
        actor = messaging_identity.get()
        if actor is None:
            raise ValueError("Scheduler requires a managed Agent credential")
        actual = self.identity(actor.agent_id)
        if (actual.session_id, actual.role) != (actor.session_id, actor.agent_type):
            raise ValueError("Scheduler credential is outside the current retained thread")
        return actual

    def workflow(self, reference, target):
        from pbx_cron_scheduler.schedule import bounded_text

        entry = self.workflows.get(reference)
        if not isinstance(entry, dict) or entry.get("target") != target.agent_id or (
            entry.get("project") != target.project or entry.get("role") != target.role
        ):
            raise ValueError("Workflow is not approved for this exact target")
        return bounded_text(entry.get("prompt"), 12000, "approved workflow prompt")

    def authorize(self, owner, step, grant):
        try:
            requester = self.identity(owner.agent_id)
            recipient = self.identity(step["target"]["agent_id"])
            if requester != owner or asdict(recipient) != step["target"]:
                return False
            if step["action"] == "workflow" and self.workflow(
                step["workflow_ref"], recipient,
            ) != step["prompt"]:
                return False
        except ValueError:
            return False
        if grant["mode"] != "campaign":
            return True
        campaign = self.store.get_operator_campaign(grant["campaign_id"])
        if not campaign or campaign.get("completed_at") is not None or campaign["status"] not in {
            "active", "pending", "running", "working", "open",
        }:
            return False
        ids = {campaign["operator_agent_id"]}
        for assignment in campaign["assignments"]:
            if assignment["state"] in ACTIVE_ASSIGNMENTS and assignment.get("completed_at") is None:
                ids.add(assignment["target_agent_id"])
                ids.add(assignment.get("operator_fork_id"))
        return owner.agent_id in ids and recipient.agent_id in ids

    def dispatch(self, job, before_send):
        step = job["step"]
        run_id = job["run_id"]
        prompt = (
            f"{job['prompt']}\n\n"
            f"Scheduler occurrence {run_id}, step {step}. "
            f"Requested by {job['requester']['agent_id']}. "
            "When this step reaches a terminal result, call pbx_scheduler_report with "
            "this run_id, step, success and a short summary. For an approved conditional "
            "handoff, include its exact workflow_id and typed check_fields in the same report."
        )
        target = job["target"]
        result = self.delivery.deliver(IdleTargetDeliveryRequest(
            request_id=f"scheduler:{run_id}:{step}",
            entity_id=target["agent_id"],
            message=prompt,
            requested_delivery="tmux",
            source="cron_scheduler",
            payload={
                "schedule_id": job["schedule_id"], "run_id": run_id,
                "step": step, "plan_sha": job["plan_sha"], "action": job["action"],
                "workflow_ref": job["workflow_ref"],
            },
            expected_codex_session_id=target["session_id"],
            before_send=before_send,
        )).public_dict()
        return {
            name: result.get(name) for name in (
                "command_id", "outcome", "reason_code", "target_identity_sha256", "input_phase",
            )
        }

    @contextmanager
    def purge_history(self):
        """Keep scheduling quiescent while retiring the installed Kronos artifact."""
        with self.engine.ledger.write() as db:
            if db.execute("SELECT 1 FROM schedules WHERE state='enabled' LIMIT 1").fetchone() or db.execute(
                "SELECT 1 FROM runs WHERE state IN ('ready','dispatching','awaiting_report','uncertain') LIMIT 1",
            ).fetchone():
                raise HTTPException(409, "Disable enabled schedules and settle outstanding Kronos runs first.")
            yield
            for table in ("receipts", "runs", "audit", "decisions", "grants", "revisions", "schedules"):
                db.execute(f"DELETE FROM {table}")

    @asynccontextmanager
    async def lifecycle(self):
        descriptor = os.open(
            self.root / "cron-scheduler.lock",
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600,
        )
        stop = asyncio.Event()
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.engine.recover()
            worker = asyncio.create_task(self._run(stop), name="agent-pbx-cron-scheduler")
            try:
                yield
            finally:
                stop.set()
                await worker
        finally:
            os.close(descriptor)

    async def _run(self, stop):
        while not stop.is_set():
            try:
                more = await asyncio.to_thread(self.engine.tick)
                if more:
                    continue
            except Exception:
                LOG.exception("Scheduler tick failed")
            try:
                await asyncio.wait_for(stop.wait(), timeout=1)
            except asyncio.TimeoutError:
                pass

    def register_mcp(self, mcp):
        @mcp.tool()
        def pbx_scheduler_request(request_id: str, plan: dict) -> dict:
            """Ask the Cron Scheduler to stage an exact plan for local owner review.

            Provide a UUID, title, timing and ordered steps. Timing accepts once with
            UTC epoch start or after_seconds, interval with interval_seconds, and
            cron with a numeric expression. Each step has target, prompt and an
            optional timeout_seconds. This request creates no grant.
            """
            return self.engine.propose(self.actor(), request_id, plan)

        @mcp.tool()
        def pbx_scheduler_report(
            run_id: str, step: int, success: bool, summary: str,
            workflow_id: str | None = None, check_fields: dict | None = None,
        ) -> dict:
            """Report the terminal result of an exact Kronos step, optionally with a typed check."""
            actor = self.actor()
            if workflow_id is None and check_fields is None:
                return self.engine.report(actor, run_id, step, success, summary)
            if not workflow_id or not isinstance(check_fields, dict):
                raise ValueError("A conditional report requires an exact workflow and typed check fields")
            reporter = Thread(actor.agent_id, actor.session_id)
            plan, _ = self.continuations.participant_plan(workflow_id, reporter, "reporter")
            if (plan["source"], plan["run_id"], plan["check_step"]) != ("scheduler", run_id, step):
                raise ValueError("The check is outside the approved Schedule continuation")
            check = {"workflow_id": workflow_id, "fields": check_fields}
            contracts.encode(check, maximum=4096)
            report = self.engine.report(
                actor, run_id, step, success, summary, check=check, plan_sha=plan["plan_revision"],
            )
            state = self.continuations.result(
                workflow_id, reporter=reporter, run_id=run_id, check_step=step,
                evidence_id=contracts.digest(report),
                fields=report["check"]["fields"] if success else {},
                now=self.engine.now(), source="scheduler", plan_revision=plan["plan_revision"],
            )
            self.engine.release_checked_report(actor, report)
            return {**report, "continuation": state}

    def register_routes(self, app):
        router = APIRouter(prefix="/v1/scheduler", dependencies=[Depends(require_local_owner)])

        def call(operation, *args, **kwargs):
            try:
                return operation(*args, **kwargs)
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc

        @router.get("")
        def overview():
            return self.engine.ledger.overview()

        @router.get("/schedules/{schedule_id}")
        def inspect(schedule_id: str):
            detail = call(self.engine.ledger.inspect, schedule_id)
            return detail | {"preview_utc": self.engine.preview(detail)["preview_utc"]}

        @router.post("/schedules/{schedule_id}/decision")
        def decide(schedule_id: str, body: Decision):
            return call(self.engine.decide, schedule_id, **body.model_dump())

        @router.post("/agents/{agent_id}/proposal")
        def propose(agent_id: str, body: Proposal):
            return call(self.engine.propose, call(self.identity, agent_id), body.request_id, body.plan)

        @router.post("/alerts/{alert_id}/acknowledge")
        def acknowledge(alert_id: int):
            self.engine.acknowledge_alert(alert_id)
            return {"acknowledged": alert_id}

        app.include_router(router)
