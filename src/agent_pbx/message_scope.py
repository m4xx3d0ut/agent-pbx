"""Owner-reviewed grants for a directed Agent PBX messaging relationship."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from sqlite3 import Connection
import time
from typing import Any, Literal

from .persistence.transactions import begin_immediate


ScopeDecision = Literal["once", "until_campaign_end", "until_revoked", "deny", "revoke"]
GRANT_POLICIES = {"once", "until_campaign_end", "until_revoked"}
REVIEW_SECONDS = 3600


class MessageScopes:
    def __init__(
        self,
        connect: Callable[[], AbstractContextManager[Connection]],
        store: Any,
        allowed_agents: frozenset[str],
        current_thread: Callable[[Mapping[str, Any]], str],
    ) -> None:
        self.connect = connect
        self.store = store
        self.allowed_agents = allowed_agents
        self.current_thread = current_thread
        with self.connect() as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS agent_message_scope_requests (
                    request_id TEXT PRIMARY KEY,
                    sender TEXT NOT NULL, sender_session TEXT NOT NULL,
                    recipient TEXT NOT NULL, recipient_session TEXT NOT NULL,
                    reason TEXT NOT NULL, campaign_id TEXT,
                    message_id TEXT NOT NULL, requested_by TEXT NOT NULL,
                    state TEXT NOT NULL, policy TEXT, decided_by TEXT,
                    created_at REAL NOT NULL, expires_at REAL NOT NULL,
                    decided_at REAL, revoked_by TEXT, revoked_at REAL
                );
                CREATE TABLE IF NOT EXISTS agent_message_scope_links (
                    message_id TEXT PRIMARY KEY REFERENCES agent_messages(id),
                    request_id TEXT NOT NULL REFERENCES agent_message_scope_requests(request_id)
                );
                CREATE TABLE IF NOT EXISTS agent_message_acknowledgements (
                    message_id TEXT PRIMARY KEY REFERENCES agent_messages(id),
                    recipient TEXT NOT NULL, recipient_session TEXT NOT NULL,
                    acknowledged_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS agent_message_reply_rights (
                    parent_id TEXT PRIMARY KEY REFERENCES agent_messages(id),
                    expires_at REAL NOT NULL,
                    reply_id TEXT UNIQUE REFERENCES agent_messages(id)
                );
                """
            )
            begin_immediate(db)
            columns = {row["name"] for row in db.execute("PRAGMA table_info(agent_message_scope_requests)")}
            if "allow_reply" not in columns:
                db.execute("ALTER TABLE agent_message_scope_requests ADD COLUMN allow_reply INTEGER NOT NULL DEFAULT 0")

    def participant(self, agent_id: str) -> dict[str, Any]:
        agent = self.store.get_agent(agent_id)
        if (
            not agent or agent.get("agent_type") not in {"caller", "operator"}
            or not agent.get("pbx_active") or not self.current_thread(agent)
            or (self.allowed_agents and agent_id not in self.allowed_agents)
        ):
            raise ValueError("DM scope participant is unavailable or outside the configured roster")
        return agent

    def campaign_is_current(self, campaign_id: str, sender: str, recipient: str) -> bool:
        with self.store.connect() as db:
            campaign = db.execute(
                "SELECT operator_agent_id, status, completed_at FROM operator_campaigns WHERE campaign_id = ?",
                (campaign_id,),
            ).fetchone()
            if not campaign or campaign["status"] != "running" or campaign["completed_at"] is not None:
                return False
            assignments = db.execute(
                """
                SELECT a.target_agent_id, f.fork_agent_id
                FROM operator_campaign_assignments a
                LEFT JOIN operator_forks f ON f.operator_fork_id = a.operator_fork_id
                WHERE a.campaign_id = ? AND a.completed_at IS NULL
                """,
                (campaign_id,),
            )
            participants = {campaign["operator_agent_id"]}
            for assignment in assignments:
                participants.update((assignment["target_agent_id"], assignment["fork_agent_id"]))
        return {sender, recipient}.issubset(participants)

    def request(
        self, *, request_id: str, sender: str, recipient: str, reason: str,
        message_id: str, campaign_id: str | None, requested_by: str,
        expected_sender_session: str | None = None,
    ) -> dict[str, Any]:
        reason = reason.strip()
        if sender == recipient or not 1 <= len(reason) <= 600:
            raise ValueError("DM scope requires distinct participants and a reason of 1–600 characters")
        if any(ord(char) < 32 or ord(char) == 127 for char in reason):
            raise ValueError("DM scope reason must be plain single-line text")
        sender_session = self.current_thread(self.participant(sender))
        recipient_session = self.current_thread(self.participant(recipient))
        if expected_sender_session is not None and sender_session != expected_sender_session:
            raise ValueError("DM scope sender thread changed")
        if campaign_id and not self.campaign_is_current(campaign_id, sender, recipient):
            raise ValueError("DM scope pair is outside the active campaign")
        binding = (sender, sender_session, recipient, recipient_session, reason, campaign_id, message_id, requested_by)
        now = time.time()
        with self.connect() as db:
            db.execute(
                """
                INSERT OR IGNORE INTO agent_message_scope_requests
                    (request_id, sender, sender_session, recipient, recipient_session,
                     reason, campaign_id, message_id, requested_by, state, created_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (request_id, *binding, now, now + REVIEW_SECONDS),
            )
            row = self._row(db, request_id)
            if tuple(row[key] for key in (
                "sender", "sender_session", "recipient", "recipient_session",
                "reason", "campaign_id", "message_id", "requested_by",
            )) != binding:
                raise ValueError("DM scope request ID already binds a different request")
        return self._view(row)

    @staticmethod
    def _row(db: Connection, request_id: str) -> dict[str, Any]:
        row = db.execute("SELECT * FROM agent_message_scope_requests WHERE request_id = ?", (request_id,)).fetchone()
        if row is None:
            raise ValueError("DM scope request is unavailable")
        return dict(row)

    def _view(self, row: dict[str, Any]) -> dict[str, Any]:
        row = {**row, "allow_reply": bool(row["allow_reply"])}
        state = row["state"]
        if state == "pending" and row["expires_at"] <= time.time():
            state = "expired"
        elif state == "approved":
            try:
                if row["policy"] == "once" and row["expires_at"] <= time.time():
                    return {**row, "state": "expired"}
                self._check_participants(row)
            except ValueError:
                state = "inactive"
        return {**row, "state": state}

    def status(self, request_id: str, sender: str, sender_session: str) -> dict[str, Any]:
        with self.connect() as db:
            row = self._row(db, request_id)
        if (row["sender"], row["sender_session"]) != (sender, sender_session):
            raise ValueError("DM scope request is unavailable for this session")
        return self._view(row)

    def get(self, request_id: str) -> dict[str, Any]:
        with self.connect() as db:
            return self._view(self._row(db, request_id))

    def review(
        self, request_id: str, decision: ScopeDecision, controller: str, *, allow_reply: bool = False,
    ) -> dict[str, Any]:
        if allow_reply and decision not in GRANT_POLICIES:
            raise ValueError("Reply permission requires an approval decision")
        now = time.time()
        with self.connect() as db:
            begin_immediate(db)
            row = self._row(db, request_id)
            if decision == "revoke":
                if row["state"] == "revoked":
                    return self._view(row)
                if row["state"] != "approved":
                    raise ValueError("DM scope grant is not approved")
                db.execute(
                    "UPDATE agent_message_scope_requests SET state='revoked', revoked_at=?, revoked_by=? WHERE request_id=?",
                    (now, controller, request_id),
                )
            elif row["state"] in {"approved", "denied"} and row["policy"] == decision:
                if allow_reply != bool(row["allow_reply"]):
                    raise ValueError("Reply permission belongs to the original approval")
                return self._view(row)
            else:
                if row["state"] != "pending" or row["expires_at"] <= now:
                    raise ValueError("DM scope request is no longer pending")
                if decision not in GRANT_POLICIES | {"deny"}:
                    raise ValueError("unsupported DM scope decision")
                if decision != "deny":
                    self._check_participants(row)
                if decision == "until_campaign_end" and not row["campaign_id"]:
                    raise ValueError("campaign approval requires an exact campaign")
                db.execute(
                    """
                    UPDATE agent_message_scope_requests
                    SET state=?, policy=?, decided_by=?, decided_at=?, allow_reply=?
                    WHERE request_id=?
                    """,
                    ("denied" if decision == "deny" else "approved", decision, controller, now, allow_reply, request_id),
                )
            result = self._row(db, request_id)
        return self._view(result)

    def _check_participants(self, row: Mapping[str, Any]) -> None:
        for field in ("sender", "recipient"):
            if self.current_thread(self.participant(row[field])) != row[f"{field}_session"]:
                raise ValueError("DM scope participant thread changed")
        campaign = row["campaign_id"]
        if campaign and not self.campaign_is_current(campaign, row["sender"], row["recipient"]):
            raise ValueError("DM scope campaign is no longer active for the pair")

    def authorize(
        self, db: Connection, request_id: str, *,
        sender: str, sender_session: str, recipient: str, recipient_session: str, message_id: str,
    ) -> None:
        grant = self._row(db, request_id)
        if grant["state"] != "approved":
            raise ValueError("DM scope is not approved or has been revoked")
        if (sender, sender_session, recipient, recipient_session) != tuple(
            grant[field] for field in ("sender", "sender_session", "recipient", "recipient_session")
        ):
            raise ValueError("DM scope grant does not match the exact directed pair")
        if grant["policy"] == "once" and message_id != grant["message_id"]:
            raise ValueError("DM scope approval applies to one exact message ID")
        if grant["policy"] == "once" and grant["expires_at"] <= time.time():
            raise ValueError("one-message DM scope approval expired")
        self._check_participants(grant)

    def standing_request(
        self, *, sender: str, recipient: str, configured: frozenset[str],
    ) -> str | None:
        if not configured:
            return None
        with self.connect() as db:
            matching = [
                row["request_id"] for row in db.execute(
                    """
                    SELECT request_id FROM agent_message_scope_requests
                    WHERE sender=? AND recipient=? AND policy='until_revoked'
                    """, (sender, recipient),
                ) if row["request_id"] in configured
            ]
        if len(matching) > 1:
            raise ValueError("Multiple configured standing DM scopes match this exact pair")
        return next(iter(matching), None)

    def offer_reply(self, db: Connection, parent_id: str) -> None:
        db.execute(
            "INSERT OR IGNORE INTO agent_message_reply_rights (parent_id, expires_at) VALUES (?, ?)",
            (parent_id, time.time() + REVIEW_SECONDS),
        )

    def authorize_reply(self, db: Connection, parent_id: str, reply_id: str, *, claim: bool = False) -> str | None:
        row = db.execute(
            """
            SELECT r.expires_at, r.reply_id, m.sender, m.sender_session, m.recipient,
                   m.recipient_session, s.request_id
            FROM agent_message_reply_rights r
            JOIN agent_messages m ON m.id = r.parent_id AND m.state = 'delivered'
            JOIN agent_message_scope_links s ON s.message_id = r.parent_id
            WHERE r.parent_id = ?
            """,
            (parent_id,),
        ).fetchone()
        if row is None:
            return None
        if row["expires_at"] <= time.time():
            raise ValueError("DM reply permission expired")
        if row["reply_id"] != reply_id and (row["reply_id"] is not None or not claim):
            raise ValueError("The original DM already has an authorized reply")
        self.authorize(
            db, row["request_id"], sender=row["sender"], sender_session=row["sender_session"],
            recipient=row["recipient"], recipient_session=row["recipient_session"], message_id=parent_id,
        )
        if claim:
            db.execute("UPDATE agent_message_reply_rights SET reply_id = ? WHERE parent_id = ?", (reply_id, parent_id))
        return row["request_id"]

    def pending_count(self) -> int:
        with self.connect() as db:
            return db.execute(
                "SELECT COUNT(*) FROM agent_message_scope_requests WHERE state='pending' AND expires_at > ?",
                (time.time(),),
            ).fetchone()[0]

    def list(self) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute(
                """
                SELECT * FROM agent_message_scope_requests
                WHERE state IN ('pending', 'approved') ORDER BY created_at DESC
                """
            ).fetchall()
        return [
            view for row in rows
            if (view := self._view(dict(row)))["state"] in {"pending", "approved", "inactive"}
        ]
