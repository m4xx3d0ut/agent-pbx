"""Durable continuation for one reviewed plugin result and scoped PBX handoff."""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import NAMESPACE_URL, UUID, uuid5

from ..agent_messaging import AgentMessagingService, MessagingIdentity
from ..persistence.connection import SQLiteConnectionFactory
from ..persistence.transactions import begin_immediate
from . import contracts


@dataclass(frozen=True, slots=True)
class Thread:
    agent: str
    session: str

    def __post_init__(self) -> None:
        contracts.text(self.agent, 120)
        contracts.text(self.session, 240)


@dataclass(frozen=True, slots=True)
class Handoff:
    workflow_id: str
    plan_revision: str
    run_id: str
    check_step: int
    reporter: Thread
    sender: Thread
    recipient: Thread
    scope_id: str
    predicate_field: str
    expected: bool | int | str
    message: str
    expires_at: int
    source: str = "external"

    def __post_init__(self) -> None:
        if self.workflow_id != str(UUID(self.workflow_id)) or self.scope_id != str(UUID(self.scope_id)):
            raise contracts.ContractError("continuation identifiers must use canonical UUIDs")
        if self.source not in {"external", "scheduler"}:
            raise contracts.ContractError("unsupported continuation result source")
        if not re.fullmatch(r"[a-f0-9]{64}", contracts.text(self.plan_revision, 64)):
            raise contracts.ContractError("expected an exact workflow revision digest")
        contracts.text(self.run_id, 120)
        contracts.text(self.predicate_field, 80)
        if type(self.check_step) is not int or self.check_step < 0:
            raise contracts.ContractError("invalid continuation check step")
        if type(self.expected) not in (bool, int, str):
            raise contracts.ContractError("expected a scalar continuation predicate")
        if isinstance(self.expected, str):
            contracts.text(self.expected, 200)
        if self.sender.agent == self.recipient.agent:
            raise contracts.ContractError("continuation recipient must be another Agent")
        if (
            not isinstance(self.message, str)
            or not self.message.strip()
            or len(self.message.encode()) > 4096
            or any(ord(char) < 32 and char not in "\n\t" for char in self.message)
            or "\x7f" in self.message
        ):
            raise contracts.ContractError("invalid reviewed handoff message")
        if type(self.expires_at) is not int or self.expires_at <= 0:
            raise contracts.ContractError("invalid continuation deadline")

    @property
    def message_id(self) -> str:
        return str(uuid5(NAMESPACE_URL, "agent-pbx:continuation:" + self.workflow_id))


DDL = """
CREATE TABLE IF NOT EXISTS plugin_continuations (
    id TEXT PRIMARY KEY,
    plan TEXT NOT NULL,
    plan_digest TEXT NOT NULL,
    message_id TEXT UNIQUE NOT NULL,
    state TEXT NOT NULL CHECK(state IN
        ('waiting','ready','skipped','held','dispatching','pending','delivered','acknowledged')),
    result_digest TEXT,
    evidence_id TEXT,
    reason TEXT,
    receipt TEXT,
    updated_at INTEGER NOT NULL
);
"""


def _json(value: object) -> str:
    return contracts.encode(value).decode()


class Continuations:
    def __init__(self, path: Path):
        self.db = SQLiteConnectionFactory(path)
        with self.db.managed() as conn:
            conn.executescript(DDL)

    @staticmethod
    def _row(conn: sqlite3.Connection, workflow_id: str) -> dict:
        row = conn.execute(
            "SELECT * FROM plugin_continuations WHERE id=?", (workflow_id,)
        ).fetchone()
        if row is None:
            raise KeyError(workflow_id)
        return dict(row)

    def arm(self, plan: Handoff, *, now: int) -> dict:
        """Call only after an owner-reviewed workflow revision is committed."""
        document = asdict(plan)
        digest = contracts.digest(document)
        with self.db.managed() as conn:
            begin_immediate(conn)
            existing = conn.execute(
                "SELECT * FROM plugin_continuations WHERE id=?", (plan.workflow_id,)
            ).fetchone()
            if existing is not None:
                if existing["plan_digest"] != digest:
                    raise contracts.ContractError("continuation already bound to a different reviewed plan")
                return self._projection(dict(existing))
            if plan.expires_at <= now:
                raise contracts.ContractError("continuation grant expired")
            conn.execute(
                """INSERT INTO plugin_continuations
                   (id,plan,plan_digest,message_id,state,updated_at) VALUES (?,?,?,?,'waiting',?)""",
                (plan.workflow_id, _json(document), digest, plan.message_id, now),
            )
            return self._projection(self._row(conn, plan.workflow_id))

    def result(self, workflow_id: str, *, reporter: Thread, run_id: str, check_step: int,
               evidence_id: str, fields: dict, now: int, source: str = "external",
               plan_revision: str | None = None) -> dict:
        """Join an authenticated terminal report rather than interpreting chat text."""
        contracts.text(evidence_id, 160)
        if not isinstance(fields, dict):
            raise contracts.ContractError("continuation report must have typed fields")
        contracts.encode(fields, maximum=4096)
        with self.db.managed() as conn:
            begin_immediate(conn)
            row = self._row(conn, workflow_id)
            plan = json.loads(row["plan"])
            if (
                plan["reporter"] != asdict(reporter) or plan["run_id"] != run_id
                or plan["check_step"] != check_step or plan.get("source", "external") != source
                or (source == "scheduler" and plan["plan_revision"] != plan_revision)
            ):
                raise contracts.ContractError("continuation report does not match the reviewed step and thread")
            digest = contracts.digest({"evidence": evidence_id, "fields": fields})
            if row["result_digest"] is not None:
                if row["result_digest"] != digest:
                    raise contracts.ContractError("a different continuation result was already recorded")
                return self._projection(row)
            if row["state"] != "waiting":
                raise contracts.ContractError("continuation is unavailable for a terminal result")
            value = fields.get(plan["predicate_field"])
            expected = plan["expected"]
            if now >= plan["expires_at"]:
                state, reason = "held", "grant_expired"
            elif type(value) is not type(expected):
                state, reason = "held", "predicate_unavailable"
            elif value == expected:
                state, reason = "ready", None
            else:
                state, reason = "skipped", "predicate_false"
            conn.execute(
                """UPDATE plugin_continuations
                   SET state=?,reason=?,result_digest=?,evidence_id=?,updated_at=? WHERE id=?""",
                (state, reason, digest, evidence_id, now, workflow_id),
            )
            return self._projection(self._row(conn, workflow_id))

    def claim(self, workflow_id: str, *, now: int, sender: Thread | None = None) -> dict | None:
        """Commit the unique send authority before a transport can observe it."""
        with self.db.managed() as conn:
            begin_immediate(conn)
            row = self._row(conn, workflow_id)
            plan = json.loads(row["plan"])
            if sender is not None and plan["sender"] != asdict(sender):
                raise contracts.ContractError("continuation requires the reviewed sender and thread")
            if row["state"] != "ready":
                return None
            if now >= plan["expires_at"]:
                conn.execute(
                    """UPDATE plugin_continuations SET state='held',reason='grant_expired',
                       updated_at=? WHERE id=?""", (now, workflow_id),
                )
                return None
            conn.execute(
                "UPDATE plugin_continuations SET state='dispatching',updated_at=? WHERE id=?",
                (now, workflow_id),
            )
            return {
                **plan,
                "message_id": row["message_id"],
                "evidence_id": row["evidence_id"],
            }

    def readback(self, workflow_id: str, receipt: dict, *, now: int) -> dict:
        """Accept an exact PBX receipt from the trusted transport or recovery read."""
        with self.db.managed() as conn:
            begin_immediate(conn)
            row = self._row(conn, workflow_id)
            plan = json.loads(row["plan"])
            if (receipt.get("id") != row["message_id"]
                    or receipt.get("sender") != plan["sender"]["agent"]
                    or receipt.get("recipient") != plan["recipient"]["agent"]
                    or receipt.get("scope_request_id") != plan["scope_id"]):
                raise contracts.ContractError("PBX receipt does not match the reviewed handoff")
            state = receipt.get("state")
            if state in {"pending", "queued"}:
                state, reason = "pending", None
            elif state == "delivered":
                state = "acknowledged" if receipt.get("delivery_phase") == "acknowledged" else "delivered"
                reason = None
            elif state in {"ambiguous", "blocked"}:
                state, reason = "held", "transport_" + state
            else:
                raise contracts.ContractError("unknown PBX delivery receipt state")
            if row["state"] not in {"dispatching", "held", "pending", "delivered", "acknowledged"}:
                raise contracts.ContractError("continuation did not authorize a send")
            if row["state"] == "held" and not str(row["reason"]).startswith(("transport_", "dispatch_")):
                raise contracts.ContractError("held continuation requires an owner review")
            if row["state"] in {"delivered", "acknowledged"} and (
                state not in {"delivered", "acknowledged"} or row["state"] == "acknowledged"
            ):
                return self._projection(row)
            summary = {key: receipt.get(key) for key in (
                "id", "sender", "recipient", "scope_request_id", "state", "delivery_phase",
            )}
            conn.execute(
                "UPDATE plugin_continuations SET state=?,reason=?,receipt=?,updated_at=? WHERE id=?",
                (state, reason, _json(summary), now, workflow_id),
            )
            return self._projection(self._row(conn, workflow_id))

    def recover(self, *, now: int) -> None:
        """Call under the daemon owner lock. A spent send is never made ready again."""
        with self.db.managed() as conn:
            begin_immediate(conn)
            conn.execute(
                """UPDATE plugin_continuations SET state='held',reason='dispatch_outcome_unknown',
                   updated_at=? WHERE state='dispatching'""", (now,),
            )

    def participant_plan(self, workflow_id: str, actor: Thread, *roles: str) -> tuple[dict, dict]:
        with self.db.managed() as conn:
            row = self._row(conn, workflow_id)
        plan = json.loads(row["plan"])
        if all(plan[role] != asdict(actor) for role in roles):
            raise contracts.ContractError("continuation is unavailable for this Agent and thread")
        return plan, self._projection(row)

    def dispatch_held(self, workflow_id: str, *, now: int) -> dict:
        with self.db.managed() as conn:
            begin_immediate(conn)
            conn.execute(
                """UPDATE plugin_continuations SET state='held',reason='dispatch_outcome_unknown',
                   updated_at=? WHERE id=? AND state='dispatching'""", (now, workflow_id),
            )
            return self._projection(self._row(conn, workflow_id))

    def get(self, workflow_id: str) -> dict:
        with self.db.managed() as conn:
            return self._projection(self._row(conn, workflow_id))

    @staticmethod
    def _projection(row: dict) -> dict:
        return {
            field: row[field] for field in (
                "id", "plan_digest", "message_id", "state", "evidence_id", "reason", "updated_at",
            )
        } | {"receipt": json.loads(row["receipt"]) if row["receipt"] else None}


def submit_scoped_handoff(ledger: Continuations, messages: AgentMessagingService,
                          identity: MessagingIdentity, workflow_id: str, *, now: int) -> dict:
    """Use the retained, authenticated sender and the reviewed PBX scope."""
    if not identity.credential_id:
        raise contracts.ContractError("continuation dispatch requires a scoped Agent credential")
    sender = Thread(identity.agent_id, identity.session_id)
    plan, current = ledger.participant_plan(workflow_id, sender, "sender")
    if current["state"] != "ready":
        return current
    scope = messages.require_message_scopes().status(plan["scope_id"], sender.agent, sender.session)
    if (
        scope["state"] != "approved"
        or (scope["recipient"], scope["recipient_session"]) != (
            plan["recipient"]["agent"], plan["recipient"]["session"],
        )
        or (scope["policy"] == "once" and scope["message_id"] != current["message_id"])
    ):
        raise contracts.ContractError("continuation requires an approved DM scope for the reviewed handoff")
    claim = ledger.claim(workflow_id, now=now, sender=sender)
    if claim is None:
        return ledger.get(workflow_id)
    try:
        receipt = messages.send(
            identity,
            recipient_id=claim["recipient"]["agent"],
            expected_recipient_session=claim["recipient"]["session"],
            message=claim["message"],
            message_id=claim["message_id"],
            scope_request_id=claim["scope_id"],
        )
        return ledger.readback(workflow_id, receipt, now=now)
    except Exception:
        # PBX may have persisted delivery before its response was lost.
        return ledger.dispatch_held(workflow_id, now=now)


def refresh_scoped_handoff(ledger: Continuations, messages: AgentMessagingService,
                           identity: MessagingIdentity, workflow_id: str, *, now: int) -> dict:
    """Read submitted work through the same retained participant's PBX credentials."""
    if not identity.credential_id:
        raise contracts.ContractError("continuation status requires a scoped Agent credential")
    actor = Thread(identity.agent_id, identity.session_id)
    _, current = ledger.participant_plan(workflow_id, actor, "sender", "recipient", "reporter")
    if current["state"] not in {"dispatching", "pending", "held", "delivered"}:
        return current
    try:
        receipt = messages.status(identity, current["message_id"])
    except ValueError:
        return current
    return ledger.readback(workflow_id, receipt, now=now)
