"""Retained coordinator work sets represented by native PBX campaigns and assignments."""

from __future__ import annotations

import json
import time
from hashlib import sha256
from pathlib import Path
from typing import Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import BaseModel, ConfigDict, Field

from ..agent_messaging import MessagingIdentity, session_id
from ..codex_config import tomllib
from ..runtime_tmux import process_start_ticks
from ..operator import OperatorService
from ..persistence.repositories.campaigns import insert_operator_campaign
from ..persistence.transactions import begin_immediate
from ..store import _operator_terminal_projection_state
from ..terminal_delivery import IdleTargetDeliveryRequest
from . import contracts
from .repository import PluginConflict

TRACK_TOOLS = {"pbx_coordinator_campaign_tracks", "pbx_coordinator_track_progress"}


def live_track_tool_readback(store, agent_id: str, thread: str) -> dict:
    """Check the exact live launch allowlist for the retained assignee."""
    mapping = store.get_tmux_runtime_mapping(agent_id) or {}
    pid, ticks = mapping.get("pane_pid"), mapping.get("process_start_ticks")
    missing = sorted(TRACK_TOOLS)
    unavailable = {
        "state": "unverified", "missing": missing,
        "owner_action": "Verify the exact retained Agent in View and review its managed tool profile.",
    }
    if (mapping.get("codex_session_id") != thread or mapping.get("state") != "ready"
            or not pid or not ticks or process_start_ticks(pid) != ticks):
        return unavailable
    try:
        with (Path("/proc") / str(pid) / "cmdline").open("rb") as command:
            raw = command.read(128 * 1024 + 1)
        if len(raw) > 128 * 1024 or process_start_ticks(pid) != ticks:
            return unavailable
        args = raw.decode().strip("\0").split("\0")
        overrides = [arg for previous, arg in zip(args, args[1:])
                     if previous in ("-c", "--config") and arg.startswith("mcp_servers.agent-pbx")]
        tables = [tomllib.loads(arg)["mcp_servers"]["agent-pbx"] for arg in overrides]
        if len(tables) != 1:
            return unavailable
        config = tables[0]
        enabled = config["enabled_tools"]
        if not isinstance(enabled, list) or not all(isinstance(name, str) for name in enabled):
            return unavailable
        missing = sorted(TRACK_TOOLS - set(enabled))
    except (OSError, ValueError, TypeError, KeyError):
        return unavailable
    if not missing and config.get("enabled", True) is not False:
        return {"state": "ready", "missing": []}
    return {
        "state": "missing", "missing": missing or sorted(TRACK_TOOLS),
        "owner_action": "Review the managed tool profile before a same-thread refresh. WorkerBee may rotate its lease.",
    }


class TrackInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class Checkpoint(TrackInput):
    key: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,48}$")
    assignee: str = Field(min_length=1, max_length=100)
    title: str = Field(min_length=1, max_length=160)
    criteria: list[str] = Field(min_length=1, max_length=8)
    next_action: str = Field(min_length=1, max_length=400)


class Track(TrackInput):
    key: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,48}$")
    title: str = Field(min_length=1, max_length=160)
    objective: str = Field(min_length=1, max_length=1500)
    operator: str | None = Field(default=None, min_length=1, max_length=100)
    checkpoints: list[Checkpoint] = Field(min_length=1, max_length=12)


class WorkSet(TrackInput):
    workset_id: str
    title: str = Field(min_length=1, max_length=160)
    tracks: list[Track] = Field(min_length=1, max_length=8)


class TrackDecision(TrackInput):
    plan_revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    action: Literal["approve", "cancel"]
    reason: str | None = Field(default=None, min_length=1, max_length=400)


class ApprovedTrack(TrackInput):
    campaign_id: str = Field(pattern=r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
    plan_revision: str = Field(pattern=r"^[a-f0-9]{64}$")


class TrackWake(TrackInput):
    tracks: list[ApprovedTrack] = Field(default_factory=list, max_length=100)
    resume_pending: bool = False


class Progress(TrackInput):
    update_id: str
    plan_revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    expected_revision: int = Field(ge=0)
    state: Literal["working", "waiting", "ready"]
    evidence: str = Field(min_length=1, max_length=500)


class CheckpointAcceptance(TrackInput):
    plan_revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    expected_revision: int = Field(ge=1)
    reason: str | None = Field(default=None, max_length=400)


SCHEMA = """
CREATE TABLE IF NOT EXISTS coordinator_campaign_tracks (
    campaign_id TEXT PRIMARY KEY,
    workset_id TEXT NOT NULL,
    track_key TEXT NOT NULL,
    spec TEXT NOT NULL,
    plan_revision TEXT NOT NULL,
    thread TEXT NOT NULL,
    state TEXT NOT NULL,
    created_at REAL NOT NULL,
    approved_at REAL,
    approved_by TEXT,
    settled_at REAL,
    settled_by TEXT,
    settled_receipt TEXT,
    UNIQUE(workset_id, track_key)
);
CREATE TABLE IF NOT EXISTS coordinator_campaign_track_updates (
    update_id TEXT PRIMARY KEY,
    campaign_id TEXT NOT NULL REFERENCES coordinator_campaign_tracks(campaign_id),
    checkpoint TEXT NOT NULL,
    revision INTEGER NOT NULL,
    state TEXT NOT NULL,
    actor TEXT NOT NULL,
    evidence TEXT NOT NULL,
    created_at REAL NOT NULL,
    UNIQUE(campaign_id, checkpoint, revision)
);
CREATE TABLE IF NOT EXISTS coordinator_track_wake_intents (
    campaign_id TEXT PRIMARY KEY REFERENCES coordinator_campaign_tracks(campaign_id),
    review_reason TEXT
);
CREATE TABLE IF NOT EXISTS coordinator_track_close_wakes (
    campaign_id TEXT PRIMARY KEY REFERENCES coordinator_campaign_tracks(campaign_id),
    revision TEXT NOT NULL,
    request_id TEXT NOT NULL,
    claimed_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS coordinator_track_wake_delivery (
    request_id TEXT PRIMARY KEY, thread TEXT NOT NULL, owner TEXT NOT NULL,
    state TEXT NOT NULL, attempt INTEGER NOT NULL DEFAULT 0,
    next_attempt REAL NOT NULL, expires REAL NOT NULL,
    reason TEXT, command_id TEXT
);
CREATE INDEX IF NOT EXISTS coordinator_track_wake_due ON coordinator_track_wake_delivery(state,next_attempt);
CREATE INDEX IF NOT EXISTS coordinator_tracks_freshness
    ON coordinator_campaign_tracks(state, created_at DESC);
"""


def canonical_id(value: str) -> str:
    if str(UUID(value)) != value:
        raise contracts.ContractError("A canonical UUID is required.")
    return value


def checkpoint_id(campaign: str, key: str) -> str:
    return str(uuid5(UUID(campaign), "checkpoint:" + key))


class CoordinatorTracks:
    def __init__(self, store, director: str, admitted, *, clock=time.time, tool_readback=live_track_tool_readback):
        self.store, self.clock = store, clock
        self.director = director
        self.admitted = admitted
        self.tool_readback = tool_readback

    def initialize(self) -> None:
        with self.store.connect() as db:
            db.executescript(SCHEMA)

    def participant(self, agent: str) -> tuple[str, str]:
        row = self.store.get_agent(agent)
        if not row or not row.get("pbx_active") or row.get("dismissed_at") or not session_id(row):
            raise PluginConflict(f"{agent} has no current registered PBX seat.")
        return session_id(row), row["agent_type"]

    def authenticated(self, actor: MessagingIdentity, *, director: bool = False) -> None:
        if not actor.credential_id or (director and (actor.agent_id != self.director or not self.admitted())):
            raise PluginConflict("Current retained coordinator credential required." if director else
                                 "Current managed participant credential required.")
        if self.participant(actor.agent_id) != (actor.session_id, actor.agent_type):
            raise PluginConflict("Registered participant thread changed.")

    def _normalized(self, request: WorkSet) -> dict:
        title = contracts.text(request.title, 160)
        tracks = {}
        for item in request.tracks:
            if item.key in tracks:
                raise contracts.ContractError("Track keys must be distinct.")
            contracts.text(item.title, 160)
            contracts.text(item.objective, 1500)
            keys = set()
            for cp in item.checkpoints:
                if cp.key in keys:
                    raise contracts.ContractError("Checkpoint keys must be distinct within a track.")
                keys.add(cp.key)
                contracts.text(cp.title, 160)
                contracts.text(cp.next_action, 400)
                for criterion in cp.criteria:
                    contracts.text(criterion, 300)
            tracks[item.key] = item.model_dump() | {"workset_title": title}
        return tracks

    def _resolve(self, spec: dict) -> dict:
        if spec["operator"]:
            OperatorService(self.store)._require_root_operator(spec["operator"])
        participants = {cp["assignee"] for cp in spec["checkpoints"]}
        if spec["operator"]:
            participants.add(spec["operator"])
        return {agent: list(self.participant(agent)) for agent in sorted(participants)}

    def propose(self, actor: MessagingIdentity, request: WorkSet) -> dict:
        self.authenticated(actor, director=True)
        key = canonical_id(request.workset_id)
        tracks = self._normalized(request)
        with self.store.connect() as db:
            begin_immediate(db)
            previous = db.execute(
                "SELECT * FROM coordinator_campaign_tracks WHERE workset_id=? ORDER BY track_key", (key,),
            ).fetchall()
            if previous:
                existing = {row["track_key"]: json.loads(row["spec"])["plan"] for row in previous}
                if existing != tracks or any(row["thread"] != actor.session_id for row in previous):
                    raise PluginConflict("Work set ID already belongs to a different reviewed draft.")
            else:
                now = self.clock()
                for name, plan in tracks.items():
                    campaign = str(uuid5(NAMESPACE_URL, f"agent-pbx:coordinator-track:{key}:{name}"))
                    spec = contracts.encode({"plan": plan, "participants": self._resolve(plan)}, maximum=65_536)
                    revision = sha256(spec).hexdigest()
                    db.execute(
                        """INSERT INTO coordinator_campaign_tracks
                           (campaign_id,workset_id,track_key,spec,plan_revision,thread,state,created_at)
                           VALUES(?,?,?,?,?,?,'proposed',?)""",
                        (campaign, key, name, spec.decode(), revision, actor.session_id, now),
                    )
        return self.status(actor, workset_id=key)

    @staticmethod
    def _track(db, campaign: str):
        row = db.execute("SELECT * FROM coordinator_campaign_tracks WHERE campaign_id=?", (campaign,)).fetchone()
        if row is None:
            raise KeyError(campaign)
        return row

    @staticmethod
    def _latest(db, campaign: str, checkpoint: str):
        return db.execute(
            """SELECT * FROM coordinator_campaign_track_updates
               WHERE campaign_id=? AND checkpoint=? ORDER BY revision DESC LIMIT 1""",
            (campaign, checkpoint),
        ).fetchone()

    def _current(self, row, thread: str) -> bool:
        try:
            return self.admitted() and row["thread"] == thread and self.participant(self.director) == (thread, "caller")
        except PluginConflict:
            return False

    def _require_revision(self, row, thread: str, revision: str) -> None:
        if not self._current(row, thread) or row["plan_revision"] != revision:
            raise PluginConflict("Track plan or retained coordinator seat changed. Re-read before applying.")

    @staticmethod
    def _native_active(db, campaign: str) -> bool:
        native = db.execute("SELECT status,completed_at FROM operator_campaigns WHERE campaign_id=?",
                            (campaign,)).fetchone()
        return bool(native and native["completed_at"] is None
                    and _operator_terminal_projection_state(native["status"]) is None)

    def _project(self, db, row, *, participant: str | None = None) -> dict:
        spec = json.loads(row["spec"])
        plan = spec["plan"]
        campaign = row["campaign_id"]
        checkpoints = []
        for cp in plan["checkpoints"]:
            if participant and participant != cp["assignee"]:
                continue
            update = self._latest(db, campaign, cp["key"])
            readiness = None
            if row["state"] in {"proposed", "active"} and update is None:
                readiness = self.assignee_tools(cp["assignee"], spec)
            checkpoints.append(cp | {
                "tool_readiness": readiness,
                "id": checkpoint_id(campaign, cp["key"]),
                "project": (self.store.get_agent(cp["assignee"]) or {}).get("project"),
                "state": update["state"] if update else "pending",
                "revision": update["revision"] if update else 0,
                "evidence": update["evidence"] if update else None,
                "receipt_id": update["update_id"] if update else None,
                "last_progress_at": update["created_at"] if update else None,
            })
        result = {k: row[k] for k in (
            "campaign_id", "workset_id", "track_key", "plan_revision", "state", "created_at",
            "approved_at", "approved_by", "settled_at", "settled_by", "settled_receipt",
        )}
        approval_note = None
        if row["approved_at"] is not None:
            receipt = db.execute(
                """SELECT json_extract(detail_json, '$.origin.approval_note') AS approval_note
                   FROM operator_campaign_events
                   WHERE campaign_id=? AND event_type='campaign_started'
                     AND json_extract(detail_json, '$.origin.coordinator_workset')=?
                   ORDER BY event_id LIMIT 1""", (campaign, row["workset_id"]),
            ).fetchone()
            if receipt:
                approval_note = receipt["approval_note"]
        wake = db.execute(
            """SELECT delivery.request_id,delivery.thread AS target_thread,delivery.state,
                      delivery.attempt,delivery.reason,delivery.command_id
               FROM coordinator_track_close_wakes AS wake JOIN coordinator_track_wake_delivery AS delivery USING(request_id)
               WHERE wake.campaign_id=?""", (campaign,),
        ).fetchone()
        native_closed = row["state"] == "active" and not self._native_active(db, campaign)
        if wake is None and row["state"] == "active" and not native_closed:
            intent = db.execute(
                "SELECT review_reason FROM coordinator_track_wake_intents WHERE campaign_id=?", (campaign,),
            ).fetchone()
            if intent is not None:
                wake = {"state": "awaiting_close", "attempt": 0, "reason": intent["review_reason"]}
        last_progress = max(row["settled_at"] or row["approved_at"] or row["created_at"],
                            *(cp["last_progress_at"] or 0 for cp in checkpoints), 0)
        return result | {
            "approval_note": approval_note,
            "wake": dict(wake) if wake else None,
            "native_closed": native_closed, "aged": row["state"] == "active" and self.clock() - last_progress >= 86400,
            "title": plan["title"], "workset_title": plan["workset_title"], "objective": plan["objective"],
            "owner": plan["operator"] or self.director,
            "mutable": self._current(row, row["thread"]), "checkpoints": checkpoints,
            "last_progress_at": last_progress,
        }

    def status(self, actor: MessagingIdentity, workset_id: str | None = None) -> dict:
        self.authenticated(actor, director=actor.agent_id == self.director)
        filters = ["workset_id=?"] if workset_id else []
        args = [canonical_id(workset_id)] if workset_id else []
        if actor.agent_id != self.director:
            filters.extend(("state IN ('active','accepted')", """EXISTS (
                SELECT 1 FROM json_each(spec,'$.participants')
                WHERE key=? AND json_extract(value,'$[0]')=?
            )"""))
            args += [actor.agent_id, actor.session_id]
        else:
            filters.append("thread=?")
            args.append(actor.session_id)
        with self.store.connect() as db:
            rows = db.execute(
                "SELECT * FROM coordinator_campaign_tracks WHERE " + " AND ".join(filters)
                + " ORDER BY CASE state WHEN 'active' THEN 0 WHEN 'proposed' THEN 1 ELSE 2 END, created_at DESC, workset_id, track_key LIMIT 100",
                args,
            )
            participant = None if actor.agent_id == self.director else actor.agent_id
            return {"tracks": [self._project(db, row, participant=participant) for row in rows]}

    def dashboard(self, thread: str) -> list[dict]:
        with self.store.connect() as db:
            db.execute("BEGIN")
            rows = db.execute(
                """SELECT * FROM coordinator_campaign_tracks
                   ORDER BY CASE state WHEN 'active' THEN 0 WHEN 'proposed' THEN 1 ELSE 2 END, created_at DESC, workset_id, track_key LIMIT 100"""
            )
            return [self._project(db, row) | {"mutable": self._current(row, thread)} for row in rows]

    def decision(self, thread: str, campaign: str, request: TrackDecision, owner: str) -> dict:
        with self.store.connect() as db:
            begin_immediate(db)
            row = self._track(db, campaign)
            self._require_revision(row, thread, request.plan_revision)
            spec = json.loads(row["spec"])
            plan = spec["plan"]
            now = self.clock()
            if request.action == "approve" and row["state"] == "proposed":
                if self._resolve(plan) != spec["participants"]:
                    raise PluginConflict("An approved participant changed retained seat. Propose a fresh track.")
                assignments = [
                    {"target_agent_id": cp["assignee"], "title": cp["title"], "prompt": cp["next_action"],
                     "criteria": cp["criteria"], "delivery_topology": "direct_caller"}
                    for cp in plan["checkpoints"]
                ]
                origin = {"coordinator_workset": row["workset_id"], "plan_revision": row["plan_revision"]}
                if request.reason and request.reason.strip():
                    origin["approval_note"] = contracts.text(request.reason.strip(), 400)
                insert_operator_campaign(
                    db, campaign, plan["operator"] or self.director, plan["title"], plan["objective"],
                    [c for cp in plan["checkpoints"] for c in cp["criteria"]], assignments, now,
                    origin=origin,
                    assignment_ids=iter(checkpoint_id(campaign, cp["key"]) for cp in plan["checkpoints"]),
                )
                db.execute("""UPDATE coordinator_campaign_tracks SET state='active',approved_at=?,approved_by=?
                              WHERE campaign_id=?""", (now, owner, campaign))
                db.execute("INSERT INTO coordinator_track_wake_intents(campaign_id) VALUES(?)", (campaign,))
            elif request.action == "cancel" and row["state"] in {"active", "proposed"}:
                reason = contracts.text(request.reason or "", 400)
                if row["state"] == "active":
                    blockers = self.store.operator_campaign_completion_blockers(campaign)
                    if blockers:
                        raise PluginConflict("Settle outstanding campaign delivery before canceling this track.")
                    db.execute(
                        """UPDATE operator_campaign_assignments SET state='canceled',completed_at=?,updated_at=?
                           WHERE campaign_id=? AND completed_at IS NULL""", (now, now, campaign),
                    )
                    self._settle_campaign(db, campaign, "canceled", reason, now)
                db.execute("""UPDATE coordinator_campaign_tracks SET state='canceled',settled_at=?,settled_by=?
                              WHERE campaign_id=?""", (now, owner, campaign))
            elif (request.action, row["state"]) not in {("approve", "active"), ("cancel", "canceled")}:
                raise PluginConflict("This track is already settled.")
            return self._project(db, self._track(db, campaign))

    def assignee_tools(self, agent_id: str, spec: dict) -> dict:
        thread, _ = spec["participants"][agent_id]
        return self.tool_readback(self.store, agent_id, thread)

    def _ready_to_wake(self, db, thread: str, owner: str, ref: ApprovedTrack, blockers: list | None = None) -> bool:
        row = self._track(db, ref.campaign_id)
        if (row["state"] != "active" or row["approved_by"] != owner
                or not self._current(row, thread) or row["plan_revision"] != ref.plan_revision
                or not self._native_active(db, ref.campaign_id)):
            return False
        spec = json.loads(row["spec"])
        try:
            if self._resolve(spec["plan"]) != spec["participants"]:
                return False
        except (PluginConflict, ValueError):
            return False
        # The first unaccepted checkpoint owns the next action. A ready
        # report or a waiting assignee represents a gate, not fresh work.
        for cp in spec["plan"]["checkpoints"]:
            update = self._latest(db, ref.campaign_id, cp["key"])
            if update is not None and update["state"] == "accepted":
                continue
            if update is not None:
                return False
            assignment = db.execute(
                "SELECT state FROM operator_campaign_assignments WHERE assignment_id=? AND campaign_id=?",
                (checkpoint_id(ref.campaign_id, cp["key"]), ref.campaign_id),
            ).fetchone()
            if not assignment or assignment["state"] != "pending":
                return False
            readiness = self.assignee_tools(cp["assignee"], spec)
            if readiness["state"] != "ready":
                if blockers is not None:
                    blockers.append({"campaign_id": ref.campaign_id, "checkpoint": cp["key"],
                                     "assignee": cp["assignee"], **readiness})
                return False
            return True
        return False

    def wake(self, thread: str, owner: str, request: TrackWake, delivery) -> dict:
        candidates = {canonical_id(ref.campaign_id): ref for ref in request.tracks}
        if len(candidates) != len(request.tracks):
            raise PluginConflict("Choose distinct approved tracks.")
        if self.participant(self.director)[0] != thread:
            raise PluginConflict("The retained coordinator thread changed.")
        with self.store.connect() as db:
            begin_immediate(db)
            if request.resume_pending:
                for row in db.execute(
                    """SELECT t.campaign_id,t.plan_revision
                       FROM coordinator_track_wake_intents AS intent
                       JOIN coordinator_campaign_tracks AS t USING(campaign_id)
                       WHERE t.state='active' AND t.thread=? AND t.approved_by=?
                         AND NOT EXISTS (SELECT 1 FROM coordinator_track_close_wakes AS claimed
                                         WHERE claimed.campaign_id=t.campaign_id)
                       ORDER BY t.approved_at,t.campaign_id LIMIT 100""",
                    (thread, owner),
                ):
                    if len(candidates) == 100:
                        break
                    candidates.setdefault(row["campaign_id"], ApprovedTrack(**dict(row)))
            blockers: list[dict] = []
            ready = []
            for key, ref in sorted(candidates.items()):
                if db.execute("SELECT 1 FROM coordinator_track_close_wakes WHERE campaign_id=?", (key,)).fetchone():
                    continue
                previous_blockers = len(blockers)
                if self._ready_to_wake(db, thread, owner, ref, blockers):
                    ready.append(ref)
                    continue
                reason = "tool_preflight_blocked" if len(blockers) > previous_blockers else "track_not_ready"
                db.execute(
                    """UPDATE coordinator_track_wake_intents SET review_reason=? WHERE campaign_id=?
                       AND EXISTS (SELECT 1 FROM coordinator_campaign_tracks AS t WHERE t.campaign_id=?
                                   AND t.thread=? AND t.approved_by=? AND t.plan_revision=?)""",
                    (reason, key, key, thread, owner, ref.plan_revision),
                )
            if not ready:
                return {"outcome": "tool_preflight_blocked" if blockers else "none_ready",
                        "tracks": [], "blockers": blockers}
            identity = "|".join(f"{ref.campaign_id}:{ref.plan_revision}" for ref in ready)
            request_id = str(uuid5(NAMESPACE_URL, f"agent-pbx:coordinator-track-wake:{thread}:{identity}"))
            db.executemany(
                "INSERT INTO coordinator_track_close_wakes(campaign_id,revision,request_id,claimed_at) VALUES(?,?,?,?)",
                [(ref.campaign_id, ref.plan_revision, request_id, self.clock()) for ref in ready],
            )
            now = self.clock()
            db.execute(
                """INSERT INTO coordinator_track_wake_delivery(request_id,thread,owner,state,next_attempt,expires)
                   VALUES(?,?,?,'pending',?,?)""", (request_id, thread, owner, now, now + 600),
            )
        return self._dispatch_wake(request_id, delivery, blockers)

    def retry_wakes(self, delivery) -> None:
        with self.store.connect() as db:
            db.execute(
                """UPDATE coordinator_track_wake_delivery SET state='ambiguous',reason='interrupted_dispatch'
                   WHERE state='dispatching' AND expires<=?""", (self.clock(),),
            )
            due = db.execute(
                """SELECT request_id FROM coordinator_track_wake_delivery
                   WHERE state='pending' AND next_attempt<=? ORDER BY next_attempt LIMIT 4""", (self.clock(),),
            ).fetchall()
        for row in due:
            self._dispatch_wake(row["request_id"], delivery, [])

    def _dispatch_wake(self, request_id: str, delivery, blockers: list[dict]) -> dict:
        with self.store.connect() as db:
            begin_immediate(db)
            row = db.execute("SELECT * FROM coordinator_track_wake_delivery WHERE request_id=?", (request_id,)).fetchone()
            if not row or row["state"] != "pending":
                return {"outcome": "none_ready", "tracks": [], "blockers": blockers}
            now = self.clock()
            if row["expires"] <= now:
                db.execute("""UPDATE coordinator_track_wake_delivery SET state='expired'
                              WHERE request_id=?""", (request_id,))
                return {"outcome": "expired", "request_id": request_id, "tracks": [], "blockers": blockers}
            thread, owner, attempt = row["thread"], row["owner"], row["attempt"]
            refs = [
                ApprovedTrack(campaign_id=ref["campaign_id"], plan_revision=ref["revision"])
                for ref in db.execute(
                    """SELECT campaign_id,revision FROM coordinator_track_close_wakes
                       WHERE request_id=? ORDER BY campaign_id""", (request_id,),
                )
            ]
            ready = [ref for ref in refs if self._ready_to_wake(db, thread, owner, ref, blockers)]
            if not ready:
                db.execute("""UPDATE coordinator_track_wake_delivery SET state='blocked',reason='track_changed'
                              WHERE request_id=?""", (request_id,))
                return {"outcome": "blocked", "reason_code": "track_changed", "request_id": request_id,
                        "tracks": [], "blockers": blockers}
            db.execute("""UPDATE coordinator_track_wake_delivery SET state='dispatching',attempt=attempt+1
                          WHERE request_id=?""", (request_id,))

        def current() -> bool:
            try:
                with self.store.connect() as db:
                    return self.participant(self.director)[0] == thread and all(
                        self._ready_to_wake(db, thread, owner, ref) for ref in ready
                    )
            except PluginConflict:
                return False

        tracks = [ref.model_dump() for ref in ready]
        refs_text = "\n".join(f"- {ref.campaign_id} revision {ref.plan_revision}" for ref in ready)
        delivery_id = request_id if attempt == 0 else str(uuid5(UUID(request_id), f"retry:{attempt}"))
        request = IdleTargetDeliveryRequest(
            request_id=delivery_id, entity_id=self.director, requested_delivery="tmux",
            source="coordinator_track_review_closed", payload={"tracks": tracks},
            expected_codex_session_id=thread, before_send=current,
            message=(
                "The owner approved the following coordinator campaign tracks and closed the review. "
                "Use pbx_coordinator_campaign_tracks to re-read each exact campaign and revision. "
                "Continue from the first eligible checkpoint on each track within existing authority. "
                "Honor dependencies, preserve completed work, and pause at owner review or permission gates. "
                "If the plan, runtime or readiness changed, report the first blocker.\n" + refs_text
            ),
        )
        try:
            result = delivery.deliver(request)
        except (RuntimeError, ValueError, OSError):
            with self.store.connect() as db:
                db.execute(
                    """UPDATE coordinator_track_wake_delivery SET state='ambiguous',reason='dispatch_outcome_unknown'
                       WHERE request_id=? AND state='dispatching'""", (request_id,),
                )
            return {"outcome": "ambiguous", "reason_code": "dispatch_outcome_unknown", "request_id": request_id,
                    "tracks": tracks, "blockers": blockers}
        outcome = result.outcome.value
        retry = (outcome in {"target_not_ready", "overlay_active"}
                 or (outcome == "blocked" and result.reason_code == "writer_lease_unavailable"))
        with self.store.connect() as db:
            db.execute(
                """UPDATE coordinator_track_wake_delivery SET state=?,reason=?,command_id=?,next_attempt=?
                   WHERE request_id=? AND state='dispatching'""",
                ("pending" if retry else outcome, result.reason_code, result.command_id, self.clock() + 5, request_id),
            )
        return {
            "outcome": outcome, "reason_code": result.reason_code, "retry_pending": retry,
            "request_id": request_id, "command_id": result.command_id, "tracks": tracks, "blockers": blockers,
        }

    @staticmethod
    def _settle_campaign(db, campaign: str, state: str, summary: str, now: float) -> None:
        db.execute(
            """UPDATE operator_campaigns SET status=?,summary=?,completed_at=?,updated_at=?
               WHERE campaign_id=? AND completed_at IS NULL""", (state, summary, now, now, campaign),
        )

    def _record(self, db, row, cp, *, key, revision, state, actor, evidence, now):
        campaign = row["campaign_id"]
        assignment = checkpoint_id(campaign, cp["key"])
        db.execute(
            """INSERT INTO coordinator_campaign_track_updates
               VALUES (?,?,?,?,?,?,?,?)""", (key, campaign, cp["key"], revision, state, actor, evidence, now),
        )
        db.execute(
            """UPDATE operator_campaign_assignments SET state=?,updated_at=?,completed_at=?
               WHERE assignment_id=? AND completed_at IS NULL""",
            ({"ready": "waiting", "accepted": "complete"}.get(state, state),
             now, now if state == "accepted" else None, assignment),
        )
        db.execute("UPDATE operator_campaigns SET updated_at=? WHERE campaign_id=?", (now, campaign))
        db.execute(
            """INSERT INTO operator_campaign_events
               (campaign_id,assignment_id,operator_agent_id,target_agent_id,event_type,summary,detail_json,created_at)
               VALUES(?,?,?,?,?,?,?,?)""",
            (campaign, assignment, actor, cp["assignee"], "coordinator_track_" + state, evidence,
             json.dumps({"track_receipt": key, "plan_revision": row["plan_revision"]}), now),
        )
        return dict(db.execute("SELECT * FROM coordinator_campaign_track_updates WHERE update_id=?", (key,)).fetchone())

    @staticmethod
    def _checkpoint(row, key):
        spec = json.loads(row["spec"])
        cp = next((item for item in spec["plan"]["checkpoints"] if item["key"] == key), None)
        if cp is None:
            raise KeyError(key)
        return spec, cp

    def progress(self, actor, campaign, checkpoint, update: Progress) -> dict:
        self.authenticated(actor)
        key = canonical_id(update.update_id)
        evidence = contracts.text(update.evidence, 500)
        with self.store.connect() as db:
            begin_immediate(db)
            row = self._track(db, campaign)
            self._require_revision(row, row["thread"], update.plan_revision)
            spec, cp = self._checkpoint(row, checkpoint)
            if (actor.agent_id != cp["assignee"]
                    or spec["participants"].get(actor.agent_id) != [actor.session_id, actor.agent_type]):
                raise PluginConflict("Only the retained checkpoint assignee can report progress.")
            old = db.execute("SELECT * FROM coordinator_campaign_track_updates WHERE update_id=?", (key,)).fetchone()
            signature = (campaign, checkpoint, update.expected_revision + 1, update.state, actor.agent_id, evidence)
            if old:
                if tuple(old)[1:-1] != signature:
                    raise PluginConflict("This update ID belongs to a different receipt.")
                return dict(old)
            current = self._latest(db, campaign, checkpoint)
            if (row["state"] != "active" or not self._native_active(db, campaign)
                    or (current["revision"] if current else 0) != update.expected_revision
                    or (current and current["state"] == "accepted")):
                raise PluginConflict("The track or checkpoint changed. Re-read before reporting.")
            return self._record(
                db, row, cp, key=key, revision=update.expected_revision + 1,
                state=update.state, actor=actor.agent_id, evidence=evidence, now=self.clock(),
            )

    def accept(self, thread, campaign, checkpoint, request: CheckpointAcceptance, owner) -> dict:
        reason = (request.reason or "").strip()
        if reason:
            reason = contracts.text(reason, 400)
        with self.store.connect() as db:
            begin_immediate(db)
            row = self._track(db, campaign)
            self._require_revision(row, thread, request.plan_revision)
            spec, cp = self._checkpoint(row, checkpoint)
            current = self._latest(db, campaign, checkpoint)
            if (current and current["state"] == "accepted" and current["revision"] == request.expected_revision + 1
                    and current["actor"] == owner and current["evidence"] == reason):
                return dict(current)
            if (row["state"] != "active" or not self._native_active(db, campaign)
                    or not current or current["state"] != "ready"
                    or current["revision"] != request.expected_revision):
                raise PluginConflict("The checkpoint is no longer ready for the reviewed acceptance.")
            complete = all(
                unit["key"] == checkpoint or (
                    (peer := self._latest(db, campaign, unit["key"])) is not None and peer["state"] == "accepted"
                ) for unit in spec["plan"]["checkpoints"]
            )
            if complete and self.store.operator_campaign_completion_blockers(campaign):
                raise PluginConflict("Settle outstanding campaign delivery before accepting the track.")
            key = str(uuid5(UUID(current["update_id"]), "accept"))
            now = self.clock()
            receipt = self._record(
                db, row, cp, key=key, revision=request.expected_revision + 1,
                state="accepted", actor=owner, evidence=reason, now=now,
            )
            if complete:
                self._settle_campaign(db, campaign, "complete", "Owner accepted all track checkpoints.", now)
                db.execute(
                    """UPDATE coordinator_campaign_tracks SET state='accepted',settled_at=?,settled_by=?,settled_receipt=?
                       WHERE campaign_id=?""", (now, owner, key, campaign),
                )
            return receipt
