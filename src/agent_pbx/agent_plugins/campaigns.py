"""Owner-reviewed campaign initiation after an acknowledged plugin handoff."""

from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass
from uuid import NAMESPACE_URL, UUID, uuid5

from ..agent_messaging import AgentMessagingService, MessagingIdentity, session_id
from ..operator import OperatorService
from ..persistence.transactions import begin_immediate
from . import contracts
from .coordinator_tracks import CoordinatorTracks
from .continuations import Continuations, Thread


@dataclass(frozen=True)
class CampaignTarget:
    thread: Thread
    title: str
    prompt: str
    criteria: list[str]

    def __post_init__(self) -> None:
        contracts.text(self.title, 160)
        contracts.text(self.prompt, 3000)
        _criteria(self.criteria)


def _criteria(items: list[str]) -> None:
    if not isinstance(items, list) or len(items) > 12:
        raise contracts.ContractError("invalid campaign criteria")
    for item in items:
        contracts.text(item, 300)


@dataclass(frozen=True)
class CampaignGrant:
    workflow_id: str
    requester: Thread
    operator: Thread
    title: str
    objective: str
    criteria: list[str]
    targets: list[CampaignTarget]
    expires_at: int

    def __post_init__(self) -> None:
        if str(UUID(self.workflow_id)) != self.workflow_id:
            raise contracts.ContractError("expected a canonical workflow ID")
        contracts.text(self.title, 160)
        contracts.text(self.objective, 3000)
        _criteria(self.criteria)
        agents = {target.thread.agent for target in self.targets}
        if not 1 <= len(self.targets) <= 8 or len(agents) != len(self.targets):
            raise contracts.ContractError("campaign requires distinct approved callers")
        if self.requester.agent == self.operator.agent or self.operator.agent in agents:
            raise contracts.ContractError("campaign requires a separate root Operator")
        if self.requester.agent in agents:
            raise contracts.ContractError("campaign targets must be distinct from the requesting Caller")
        if type(self.expires_at) is not int or self.expires_at <= 0:
            raise contracts.ContractError("invalid campaign grant deadline")

    @property
    def campaign_id(self) -> str:
        return str(uuid5(NAMESPACE_URL, "agent-pbx:plugin-campaign:" + self.workflow_id))


class PluginCampaigns:
    def __init__(self, ledger: Continuations, messaging: AgentMessagingService):
        self.ledger = ledger
        self.messaging = messaging
        self.store = messaging.store
        self.coordinator_allowed = lambda agent, thread: False
        director = os.environ.get("AGENT_PBX_COORDINATOR_AGENT", "").strip()
        self.tracks = None
        if director:
            if not director.startswith("codex-plugin-"):
                raise ValueError("Configure the exact enrolled managed coordinator seat")
            self.tracks = CoordinatorTracks(
                self.store, director,
                lambda: self.coordinator_allowed(director, session_id(self.store.get_agent(director) or {})),
            )
            self.tracks.initialize()
            messaging.follow_up = self.retry_wakes
        with ledger.db.managed() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS plugin_campaign_grants (
                    workflow_id TEXT PRIMARY KEY REFERENCES plugin_continuations(id),
                    campaign_id TEXT NOT NULL UNIQUE,
                    spec TEXT NOT NULL,
                    claimed_at INTEGER,
                    finished_at INTEGER,
                    revoked_at INTEGER
                )
            """)

    def retry_wakes(self) -> None:
        if self.tracks is not None:
            self.tracks.retry_wakes(self.messaging.delivery)

    @staticmethod
    def _row(db, workflow_id: str) -> dict:
        row = db.execute(
            "SELECT * FROM plugin_campaign_grants WHERE workflow_id=?", (workflow_id,),
        ).fetchone()
        if row is None:
            raise KeyError(workflow_id)
        return dict(row)

    def _participants_current(self, grant: dict) -> bool:
        participants = (
            (grant["requester"], "caller"),
            (grant["operator"], "operator"),
            *((target["thread"], "caller") for target in grant["targets"]),
        )
        for thread, role in participants:
            record = self.store.get_agent(thread["agent"])
            if (
                not record or record.get("agent_type") != role or not record.get("pbx_active")
                or record.get("dismissed_at") or session_id(record) != thread["session"]
            ):
                return False
        return True

    def arm(self, grant: CampaignGrant, *, now: int) -> dict:
        self.ledger.participant_plan(grant.workflow_id, grant.requester, "recipient")
        document = asdict(grant)
        if now >= grant.expires_at or not self._participants_current(document):
            raise contracts.ContractError("campaign grant needs current participants and deadline")
        OperatorService(self.store)._require_root_operator(grant.operator.agent)
        spec = contracts.encode(document, maximum=16_384).decode()
        with self.ledger.db.managed() as db:
            begin_immediate(db)
            db.execute(
                "INSERT OR IGNORE INTO plugin_campaign_grants(workflow_id,campaign_id,spec) VALUES (?,?,?)",
                (grant.workflow_id, grant.campaign_id, spec),
            )
            row = self._row(db, grant.workflow_id)
            if row["spec"] != spec:
                raise contracts.ContractError("workflow already has a different reviewed campaign")
            return self._summary(row, now)

    def revoke(self, workflow_id: str, *, now: int) -> dict:
        with self.ledger.db.managed() as db:
            begin_immediate(db)
            db.execute(
                "UPDATE plugin_campaign_grants SET revoked_at=COALESCE(revoked_at,?) WHERE workflow_id=?",
                (now, workflow_id),
            )
            row = self._row(db, workflow_id)
        return self._summary(row, now)

    def _authorize(self, workflow_id: str, actor: MessagingIdentity) -> tuple[dict, dict]:
        if not actor.credential_id:
            raise contracts.ContractError("plugin campaign requires a scoped Agent credential")
        thread = Thread(actor.agent_id, actor.session_id)
        self.ledger.participant_plan(workflow_id, thread, "recipient")
        with self.ledger.db.managed() as db:
            row = self._row(db, workflow_id)
        spec = json.loads(row["spec"])
        if spec["requester"] != asdict(thread):
            raise contracts.ContractError("plugin campaign requires the reviewed requester")
        return row, spec

    def start(self, workflow_id: str, actor: MessagingIdentity, operator: OperatorService,
              *, clock=time.time) -> dict:
        now = int(clock())
        row, spec = self._authorize(workflow_id, actor)
        if row["claimed_at"] is not None:
            return self._summary(row, now)
        workflow = self.ledger.get(workflow_id)
        receipt = self.messaging.status(actor, workflow["message_id"])
        if receipt.get("delivery_phase") != "acknowledged":
            raise contracts.ContractError("campaign requires the recipient acknowledgment")
        self.ledger.readback(workflow_id, receipt, now=now)
        if not self._participants_current(spec):
            raise contracts.ContractError("a reviewed campaign participant changed")
        campaign_owner = spec["operator"]["agent"]
        operator._require_root_operator(campaign_owner)

        with self.ledger.db.managed() as db:
            begin_immediate(db)
            row = self._row(db, workflow_id)
            if row["claimed_at"] is not None:
                return self._summary(row, now)
            if row["revoked_at"] is not None or int(clock()) >= spec["expires_at"]:
                raise contracts.ContractError("campaign grant is revoked or expired")
            db.execute("UPDATE plugin_campaign_grants SET claimed_at=? WHERE workflow_id=?", (now, workflow_id))

        def permitted() -> bool:
            with self.ledger.db.managed() as db:
                claim = self._row(db, workflow_id)
            return (
                claim["revoked_at"] is None and int(clock()) < spec["expires_at"]
                and self._participants_current(spec)
            )

        if not permitted():
            return self._summary(row | {"claimed_at": now}, now)
        targets = spec["targets"]
        operator.start_campaign(
            operator_agent_id=campaign_owner, title=spec["title"], objective=spec["objective"],
            criteria=spec["criteria"],
            assignments=[
                {"target_agent_id": target["thread"]["agent"], "title": target["title"],
                 "prompt": target["prompt"], "criteria": target["criteria"],
                 "delivery_topology": "direct_caller"}
                for target in targets
            ],
            delivery="tmux",
            campaign_id=row["campaign_id"],
            origin={"workflow_id": workflow_id, "message_id": receipt["id"],
                    "requested_by": actor.agent_id, "requester_session": actor.session_id},
            expected_caller_sessions={
                target["thread"]["agent"]: target["thread"]["session"] for target in targets
            },
            before_send=permitted,
        )
        with self.ledger.db.managed() as db:
            db.execute("UPDATE plugin_campaign_grants SET finished_at=? WHERE workflow_id=?",
                       (int(clock()), workflow_id))
            row = self._row(db, workflow_id)
        return self._summary(row, int(clock()))

    def status(self, workflow_id: str, actor: MessagingIdentity, *, now: int) -> dict:
        row, _ = self._authorize(workflow_id, actor)
        return self._summary(row, now)

    def acceptance(self, agent_id: str, codex_session_id: str) -> list[dict]:
        """Project the existing campaign records for an exact coordinating seat."""
        with self.ledger.db.managed() as db:
            rows = db.execute(
                """SELECT campaign_id, workflow_id, claimed_at FROM plugin_campaign_grants
                   WHERE json_extract(spec,'$.requester.agent')=?
                   AND json_extract(spec,'$.requester.session')=? AND claimed_at IS NOT NULL
                   ORDER BY claimed_at DESC LIMIT 50""", (agent_id, codex_session_id),
            ).fetchall()
        result = []
        for row in rows:
            campaign = self.store.get_operator_campaign(row["campaign_id"])
            if not campaign:
                continue
            steps = []
            for assignment in campaign["assignments"]:
                target = self.store.get_agent(assignment["target_agent_id"]) or {}
                report_id = assignment.get("last_report_id")
                report = self.store.get_report(report_id) if report_id else None
                accepted = assignment["state"] in ("complete", "completed") and report is not None
                steps.append({
                    "id": assignment["assignment_id"], "checkpoint": assignment["title"],
                    "project": target.get("project"), "assignee": assignment["target_agent_id"],
                    "criteria": assignment["criteria"], "state": assignment["state"],
                    "remaining": None if accepted else (
                        report["summary"] if report else "Review the pending assignment."
                    ),
                    "accepted_evidence": {"report_id": report_id, "summary": report["summary"]} if accepted else None,
                    "delivery_command_id": assignment.get("last_command_id"),
                })
            result.append({
                "campaign_id": row["campaign_id"], "workflow_id": row["workflow_id"],
                "owner": campaign["operator_agent_id"], "title": campaign["title"],
                "status": campaign["status"], "criteria": campaign["criteria"], "checkpoints": steps,
            })
        return result

    def _summary(self, row: dict, now: int) -> dict:
        spec = json.loads(row["spec"])
        campaign = self.store.get_operator_campaign(row["campaign_id"]) if row["claimed_at"] is not None else None
        if row["finished_at"] is not None:
            state = "campaign_recorded"
        elif row["claimed_at"] is not None:
            state = "dispatch_outcome_unsettled"
        elif row["revoked_at"] is not None or now >= spec["expires_at"]:
            state = "revoked" if row["revoked_at"] is not None else "expired"
        else:
            state = "approved"
        return {
            "workflow_id": row["workflow_id"], "campaign_id": row["campaign_id"],
            "state": state, "revoked": row["revoked_at"] is not None,
            "campaign_status": campaign["status"] if campaign else None,
            "assignments": [
                {field: assignment[field] for field in (
                    "assignment_id", "target_agent_id", "state", "last_command_id",
                )}
                for assignment in campaign["assignments"]
            ] if campaign else [],
        }
