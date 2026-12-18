"""Session-authenticated plain messages over managed PBX delivery."""

from __future__ import annotations

import asyncio
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
import sqlite3
import time
from typing import Any, Callable, Iterator
from uuid import UUID, uuid4

from websockets.exceptions import WebSocketException

from .codex.event_bridge import AppServerBridgeError
from .codex.queue_delivery import (
    QUEUE_TARGET_ENV,
    CodexQueueDelivery,
    QueueBusy,
    QueueReceipt,
    QueueTarget,
    QueueUnavailable,
)
from .message_scope import MessageScopes
from .persistence.transactions import begin_immediate
from .security import generate_token
from .terminal_delivery import (
    IdleTargetDeliveryOutcome,
    IdleTargetDeliveryRequest,
    IdleTargetDeliveryService,
    ManagedTerminalIdentity,
)

TOKEN_KIND = "managed-agent-messaging"
TOKEN_ENV = "AGENT_PBX_MESSAGING_TOKEN"
STANDING_SCOPE_ENV = "AGENT_PBX_DM_AUTO_SCOPES"
MESSAGE_TOOLS = ("pbx_message_send", "pbx_message_status")
MESSAGE_SCOPE_TOOLS = (
    "pbx_message_scope_request", "pbx_message_scope_status",
    "pbx_message_scope_wait", "pbx_message_acknowledge",
)
CALLER_TOOLS = (
    "pbx_agent_runbook", "pbx_register_agent", "pbx_report_turn", "pbx_set_active",
    "pbx_pr_context", "pbx_issue_context", "pbx_joplin_status",
    "pbx_joplin_create_document",
)
RETRY_OUTCOMES = {
    IdleTargetDeliveryOutcome.TARGET_NOT_READY,
    IdleTargetDeliveryOutcome.OVERLAY_ACTIVE,
    IdleTargetDeliveryOutcome.STALE_MAPPING,
}
RETRY_REASONS = {"writer_lease_unavailable", "mapping_changed_after_writer_lease"}
QUEUE_ERRORS = (QueueUnavailable, AppServerBridgeError, OSError, WebSocketException)
logger = logging.getLogger(__name__)
ACTIVE_ASSIGNMENTS = {"pending", "waiting", "sent", "acknowledged", "running", "working"}


class MessageRouteError(ValueError):
    def __init__(self, permitted_peers: list[str]) -> None:
        super().__init__("message target is outside the sender's paired relationship")
        self.permitted_peers = permitted_peers


@dataclass(frozen=True)
class MessagingIdentity:
    agent_id: str
    session_id: str
    agent_type: str
    credential_id: str | None = field(default=None, compare=False, repr=False)


messaging_identity: ContextVar[MessagingIdentity | None] = ContextVar(
    "messaging_identity", default=None
)


def metadata(agent: dict[str, Any]) -> dict[str, Any]:
    return agent.get("metadata") or {}


def session_id(agent: dict[str, Any]) -> str:
    meta = metadata(agent)
    return str(
        meta.get("fork_codex_session_id") or meta.get("last_resume_codex_session_id")
        or meta.get("codex_session_id") or ""
    ).strip()


def message_uuid(value: str) -> str:
    try:
        return str(UUID(value))
    except (TypeError, ValueError) as exc:
        raise ValueError("message ID must be a UUID") from exc


class AgentMessagingService:
    def __init__(
        self, store: Any, path: Path, *, orchestrator: str, audience: str,
        codex_queue: CodexQueueDelivery | None = None,
        scope_requests: bool = False,
        scope_agents: frozenset[str] = frozenset(),
        standing_scopes: frozenset[str] = frozenset(),
    ) -> None:
        self.store = store
        self.path = path
        self.orchestrator = orchestrator
        self.audience = audience
        self.seat_credentials_admitted = None
        self.codex_queue = codex_queue
        self.standing_scopes = standing_scopes
        self.follow_up: Callable[[], None] | None = None
        self.delivery = IdleTargetDeliveryService(store)
        path.touch(mode=0o600, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS agent_messages (
                    id TEXT PRIMARY KEY, sender TEXT NOT NULL, sender_session TEXT NOT NULL,
                    recipient TEXT NOT NULL, recipient_session TEXT NOT NULL, reply_to TEXT,
                    body TEXT NOT NULL, digest TEXT NOT NULL, state TEXT NOT NULL,
                    reason TEXT, created_at REAL NOT NULL, next_attempt REAL NOT NULL,
                    attempt INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS agent_messages_due
                    ON agent_messages(state, next_attempt);
                CREATE TABLE IF NOT EXISTS agent_message_codex_queue (
                    message_id TEXT PRIMARY KEY REFERENCES agent_messages(id),
                    client_id TEXT NOT NULL UNIQUE, server_generation TEXT NOT NULL,
                    runtime_sha256 TEXT NOT NULL, queue_id TEXT, turn_id TEXT
                );
                CREATE TABLE IF NOT EXISTS agent_message_work_items (
                    message_id TEXT PRIMARY KEY REFERENCES agent_messages(id),
                    assignment_id TEXT NOT NULL,
                    work_revision TEXT NOT NULL
                );
                """
            )

        scope_store = MessageScopes(self._connect, self.store, scope_agents, session_id)
        self.scopes = scope_store if scope_requests else None

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=10)) as conn:
            conn.row_factory = sqlite3.Row
            with conn:
                yield conn

    def issue(self, agent_id: str, thread: str) -> dict[str, str]:
        if self.seat_credentials_admitted is not None and not self.seat_credentials_admitted(agent_id):
            raise ValueError("managed plugin seat is not admitted for messaging")
        agent = self.store.get_agent(agent_id)
        if not agent or not thread or thread != session_id(agent):
            raise ValueError("managed Agent session does not match the registered Codex thread")
        token = generate_token()
        record = self.store.add_token(
            token, kind=TOKEN_KIND, role="controller", audience=self.audience,
            client_id=thread, allowed_agent_ids=[agent_id],
        )
        return {"token": token, "token_id": record.token_id}

    def authenticate(self, record: Any) -> MessagingIdentity | None:
        if (
            record.kind != TOKEN_KIND or record.audience != self.audience
            or len(record.allowed_agent_ids) != 1
        ):
            return None
        agent_id = record.allowed_agent_ids[0]
        if self.seat_credentials_admitted is not None and not self.seat_credentials_admitted(agent_id):
            return None
        agent = self.store.get_agent(agent_id)
        if not agent or not record.client_id or session_id(agent) != record.client_id:
            return None
        return MessagingIdentity(agent["agent_id"], record.client_id, agent["agent_type"], record.token_id)

    def _paired(self, caller: str) -> str:
        operators = {
            row["agent_id"]: row
            for row in self.store.list_agents(include_hidden=True)
            if row["agent_type"] == "operator"
            and metadata(row).get("operator_role") != "fork"
            and row.get("pbx_active")
        }
        roots = {
            operator for operator, row in operators.items()
            if metadata(row).get("default_source_caller_agent_id") == caller
        }
        if not roots:
            roots = {
                fork["logical_operator_agent_id"]
                for fork in self.store.list_operator_forks(
                    source_caller_agent_id=caller, include_edges=False, limit=500,
                )
                if fork["logical_operator_agent_id"] in operators and fork.get("fork_purpose") == "edit"
            }
        if len(roots) == 1:
            return roots.pop()
        if not roots:
            raise ValueError("caller has no paired root Operator")
        raise ValueError("caller has more than one paired root Operator")

    def _authorize(
        self, sender: dict[str, Any], recipient: dict[str, Any], reply_to: str | None
    ) -> None:
        if not sender.get("pbx_active") or not recipient.get("pbx_active"):
            raise ValueError("both message participants must be active in Agent PBX")
        source, target = sender["agent_id"], recipient["agent_id"]
        if source == target:
            raise ValueError("a message must target another registered participant")
        if reply_to:
            self._validate_reply(sender, recipient, reply_to)
            if target == self.orchestrator and recipient["agent_type"] == "caller":
                return
        if source == self.orchestrator and sender["agent_type"] == "caller":
            return
        if (
            sender["agent_type"] == "caller" and recipient["agent_type"] == "operator"
            and self._paired_or_none(source) == target
        ) or (
            sender["agent_type"] == "operator" and recipient["agent_type"] == "caller"
            and self._paired_or_none(target) == source
        ):
            return
        raise MessageRouteError(self.permitted_peers(sender))

    def _validate_reply(self, sender: dict[str, Any], recipient: dict[str, Any], reply_to: str) -> None:
        root = self._get(reply_to)
        if not (
            root and root["sender"] == recipient["agent_id"] and root["recipient"] == sender["agent_id"]
            and root["recipient_session"] == session_id(sender)
            and root["sender_session"] == session_id(recipient)
            and root["state"] in {"delivered", "queued"}
        ):
            raise ValueError("reply must reference a delivered message between these sessions")

    def require_message_scopes(self) -> MessageScopes:
        if self.scopes is None:
            raise ValueError("DM scope requests are disabled")
        return self.scopes

    def acknowledge_message(self, identity: MessagingIdentity, message_id: str) -> dict[str, Any]:
        self.require_message_scopes()
        row = self._get(message_uuid(message_id))
        recipient = self.store.get_agent(identity.agent_id)
        if (
            not row or row["state"] != "delivered" or not recipient
            or row["recipient"] != identity.agent_id or row["recipient_session"] != identity.session_id
            or session_id(recipient) != identity.session_id
        ):
            raise ValueError("only the current recipient can acknowledge a delivered message")
        with self._connect() as db:
            db.execute(
                """
                INSERT OR IGNORE INTO agent_message_acknowledgements
                    (message_id, recipient, recipient_session, acknowledged_at)
                VALUES (?, ?, ?, ?)
                """,
                (row["id"], identity.agent_id, identity.session_id, time.time()),
            )
        return self.status(identity, row["id"])

    def prompt_scope_sender(self, grant: dict[str, Any]) -> dict[str, Any]:
        scopes = self.require_message_scopes()
        request_id = grant["request_id"]
        sender = grant["sender"]
        sender_session = grant["sender_session"]

        def approved() -> bool:
            return scopes.status(request_id, sender, sender_session)["state"] == "approved"

        if not approved():
            raise ValueError("DM scope grant is no longer approved")
        recipient = grant["recipient"]
        prompt = (
            f"Agent PBX owner-approved DM scope {request_id}. "
            f"Contact {recipient} using pbx_message_send and scope_request_id={request_id}. "
            f"For Once, use message_id={grant['message_id']}. "
            f"Reason: {grant['reason']}\n"
            "Use your existing project authority for any work the exchange proposes."
        )
        return self.delivery.deliver(IdleTargetDeliveryRequest(
            request_id=f"owner-dm-scope-prompt-{request_id}",
            expected_codex_session_id=sender_session, entity_id=sender, message=prompt,
            requested_delivery="tmux", source="owner_dm_scope_prompt",
            payload={"scope_request_id": request_id}, before_send=approved,
        )).public_dict()

    def _paired_or_none(self, caller: str) -> str | None:
        try:
            return self._paired(caller)
        except ValueError:
            return None

    def permitted_peers(self, sender: dict[str, Any]) -> list[str]:
        if sender["agent_type"] == "caller":
            peer = self._paired_or_none(sender["agent_id"])
            return [peer] if peer else []
        peers = []
        for agent in self.store.list_agents(include_hidden=False):
            if agent["agent_type"] != "caller" or not agent.get("pbx_active"):
                continue
            if self._paired_or_none(agent["agent_id"]) == sender["agent_id"]:
                peers.append(agent["agent_id"])
        return sorted(peers)

    def _work_revision(self, assignment_id: str, sender: str, recipient: str) -> str:
        with self.store.connect() as conn:
            row = conn.execute(
                """
                SELECT a.campaign_id, a.target_agent_id, a.operator_fork_id,
                       a.title, a.prompt, a.criteria_json, a.delivery_topology,
                       a.state, a.completed_at AS assignment_completed,
                       c.status AS campaign_status, c.completed_at AS campaign_completed,
                       c.operator_agent_id, f.fork_agent_id
                FROM operator_campaign_assignments AS a
                JOIN operator_campaigns AS c ON c.campaign_id = a.campaign_id
                LEFT JOIN operator_forks AS f ON f.operator_fork_id = a.operator_fork_id
                WHERE a.assignment_id = ?
                """,
                (assignment_id,),
            ).fetchone()
        if not row:
            raise ValueError("work_item_unavailable")
        target = row["target_agent_id"] if row["delivery_topology"] == "direct_caller" else row["fork_agent_id"]
        if sender != row["operator_agent_id"] or recipient != target:
            raise ValueError("work_item_recipient_mismatch")
        if (
            row["campaign_status"] != "running" or row["campaign_completed"] is not None
            or row["state"] not in ACTIVE_ASSIGNMENTS or row["assignment_completed"] is not None
        ):
            raise ValueError("work_item_no_longer_active")
        data = tuple(row[key] for key in (
            "campaign_id", "target_agent_id", "operator_fork_id", "title",
            "prompt", "criteria_json", "delivery_topology",
        ))
        return hashlib.sha256(json.dumps(data, ensure_ascii=False).encode()).hexdigest()

    def _get(self, message_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT m.*, w.assignment_id, w.work_revision, s.request_id AS scope_request_id,
                       a.acknowledged_at, r.parent_id AS reply_grant_parent
                FROM agent_messages m LEFT JOIN agent_message_work_items w ON w.message_id = m.id
                LEFT JOIN agent_message_scope_links s ON s.message_id = m.id
                LEFT JOIN agent_message_acknowledgements a ON a.message_id = m.id
                LEFT JOIN agent_message_reply_rights r ON r.reply_id = m.id
                WHERE m.id = ?
                """, (message_id,)
            ).fetchone()
        return dict(row) if row else None

    @staticmethod
    def _public(row: dict[str, Any]) -> dict[str, Any]:
        result = {key: row[key] for key in ("id", "sender", "recipient", "reply_to", "state", "reason")}
        result["created_at"] = row["created_at"]
        result["delivery_phase"] = "acknowledged" if row.get("acknowledged_at") else {
            "pending": "pending", "queued": "accepted", "delivered": "delivered",
        }.get(row["state"], row["state"])
        for key in ("assignment_id", "scope_request_id", "acknowledged_at", "reply_grant_parent"):
            if row.get(key) is not None:
                result[key] = row[key]
        if str(row["reason"] or "").startswith("codex_queue_"):
            result["delivery_transport"] = "codex_queue"
            result["status_label"] = {
                "pending": "Waiting for Codex",
                "queued": "Queued in Codex",
                "delivered": "Committed in Codex",
                "ambiguous": "Delivery uncertain",
                "blocked": "Delivery blocked",
            }[row["state"]]
        return result

    def status(self, identity: MessagingIdentity, message_id: str) -> dict[str, Any]:
        row = self._get(message_uuid(message_id))
        if not row or not any(
            row[role] == identity.agent_id and row[f"{role}_session"] == identity.session_id
            for role in ("sender", "recipient")
        ):
            raise ValueError("message is unavailable for this session")
        return self._public(row)

    def send(self, identity: MessagingIdentity, *, recipient_id: str, message: str,
             message_id: str, reply_to: str | None = None,
             assignment_id: str | None = None,
             scope_request_id: str | None = None,
             expected_recipient_session: str | None = None) -> dict[str, Any]:
        message_id = message_uuid(message_id)
        reply_to = message_uuid(reply_to) if reply_to else None
        body = message.strip()
        if not body or len(body.encode("utf-8")) > 8192 or any(
            ord(char) < 32 and char not in "\n\t" for char in body
        ) or "\x7f" in body:
            raise ValueError("message must be 1–8192 bytes of plain text")
        sender = self.store.get_agent(identity.agent_id)
        recipient = self.store.get_agent(recipient_id)
        if not sender or session_id(sender) != identity.session_id:
            raise ValueError("sender session changed")
        if not recipient or not session_id(recipient):
            raise ValueError("recipient has no registered Codex thread")
        if expected_recipient_session is not None and session_id(recipient) != expected_recipient_session:
            raise ValueError("recipient session changed")
        scope_request_id = message_uuid(scope_request_id) if scope_request_id is not None else None
        if scope_request_id is None and reply_to is None and self.scopes is not None:
            scope_request_id = self.scopes.standing_request(
                sender=identity.agent_id, recipient=recipient_id, configured=self.standing_scopes,
            )
        binding = (identity.agent_id, identity.session_id, recipient_id, session_id(recipient), reply_to)
        digest = hashlib.sha256(body.encode()).hexdigest()
        assignment_id = message_uuid(assignment_id) if assignment_id is not None else None
        exact = (*binding, digest, assignment_id, scope_request_id)
        binding_keys = (
            "sender", "sender_session", "recipient", "recipient_session",
            "reply_to", "digest", "assignment_id", "scope_request_id",
        )
        existing = self._get(message_id)
        if existing is not None:
            if existing["reply_grant_parent"] is not None:
                existing["scope_request_id"] = None
                if tuple(existing[k] for k in binding_keys) == exact:
                    return self.status(identity, message_id)
            elif tuple(existing[k] for k in binding_keys) == exact:
                return self._public(existing)
            raise ValueError("message ID already belongs to a different exact request")
        pairing_error = None
        if scope_request_id is None:
            try:
                self._authorize(sender, recipient, reply_to)
            except MessageRouteError as error:
                if not reply_to or self.scopes is None:
                    raise
                pairing_error = error
        else:
            self.require_message_scopes()
            if reply_to is not None:
                self._validate_reply(sender, recipient, reply_to)
        revision = self._work_revision(assignment_id, identity.agent_id, recipient_id) if assignment_id else None
        now = time.time()
        with self._connect() as conn:
            if scope_request_id is None and reply_to is not None and self.scopes is not None:
                begin_immediate(conn)
                settled = conn.execute(
                    """
                    SELECT r.parent_id FROM agent_messages m
                    LEFT JOIN agent_message_reply_rights r ON r.reply_id = m.id
                    WHERE m.id = ?
                    """,
                    (message_id,),
                ).fetchone()
                if settled is None or settled["parent_id"] == reply_to:
                    scope_request_id = self.scopes.authorize_reply(conn, reply_to, message_id, claim=True)
                elif conn.execute(
                    "SELECT 1 FROM agent_message_reply_rights WHERE parent_id = ?", (reply_to,),
                ).fetchone():
                    raise ValueError("message ID already belongs to a different exact request")
                if scope_request_id is None and pairing_error is not None:
                    raise pairing_error
                exact = (*binding, digest, assignment_id, scope_request_id)
            elif scope_request_id is not None:
                begin_immediate(conn)
                self.require_message_scopes().authorize(
                    conn, scope_request_id, sender=binding[0], sender_session=binding[1],
                    recipient=binding[2], recipient_session=binding[3], message_id=message_id,
                )
            inserted = conn.execute(
                """
                INSERT OR IGNORE INTO agent_messages
                (id, sender, sender_session, recipient, recipient_session, reply_to,
                 body, digest, state, created_at, next_attempt)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (message_id, *binding, body, digest, now, now),
            )
            if inserted.rowcount and scope_request_id:
                conn.execute(
                    "INSERT INTO agent_message_scope_links (message_id, request_id) VALUES (?, ?)",
                    (message_id, scope_request_id),
                )
            if inserted.rowcount and assignment_id:
                conn.execute(
                    "INSERT INTO agent_message_work_items (message_id, assignment_id, work_revision) VALUES (?, ?, ?)",
                    (message_id, assignment_id, revision),
                )
        row = self._get(message_id)
        assert row is not None
        if tuple(row[k] for k in binding_keys) != exact:
            raise ValueError("message ID already belongs to a different exact request")
        return self._public(row)

    def deliver_due(self) -> None:
        lock = self.path.with_suffix(".lock")
        descriptor = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)
        with os.fdopen(descriptor, "r+b") as owner:
            try:
                fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            with self._connect() as conn:
                rows = conn.execute(
                    """
                    SELECT m.*, q.client_id AS codex_client_id, q.runtime_sha256 AS queue_runtime_sha256,
                           q.server_generation, q.queue_id, w.assignment_id, w.work_revision,
                           s.request_id AS scope_request_id, r.parent_id AS reply_grant_parent,
                           COALESCE(g.allow_reply, 0) AS offers_reply
                    FROM agent_messages m LEFT JOIN agent_message_codex_queue q ON q.message_id = m.id
                    LEFT JOIN agent_message_work_items w ON w.message_id = m.id
                    LEFT JOIN agent_message_scope_links s ON s.message_id = m.id
                    LEFT JOIN agent_message_scope_requests g ON g.request_id = s.request_id
                    LEFT JOIN agent_message_reply_rights r ON r.reply_id = m.id
                    WHERE m.next_attempt <= ? AND (
                        m.state = 'pending' OR
                        (q.message_id IS NOT NULL AND m.state IN ('queued', 'ambiguous') AND m.created_at > ?)
                    )
                    ORDER BY m.next_attempt, m.created_at LIMIT 8
                    """, (time.time(), time.time() - 86400)
                ).fetchall()
            for row in rows:
                self._deliver(dict(row))

    def _authorized_recipient(self, row: dict[str, Any]) -> dict[str, Any]:
        sender = self.store.get_agent(row["sender"])
        recipient = self.store.get_agent(row["recipient"])
        if not sender or not recipient or (
            session_id(sender), session_id(recipient)
        ) != (row["sender_session"], row["recipient_session"]):
            raise ValueError("participant_thread_changed")
        if row.get("scope_request_id"):
            scopes = self.require_message_scopes()
            with self._connect() as db:
                if row.get("reply_grant_parent"):
                    if scopes.authorize_reply(db, row["reply_grant_parent"], row["id"]) != row["scope_request_id"]:
                        raise ValueError("DM reply permission is unavailable")
                else:
                    scopes.authorize(
                        db, row["scope_request_id"], sender=row["sender"],
                        sender_session=row["sender_session"], recipient=row["recipient"],
                        recipient_session=row["recipient_session"], message_id=row["id"],
                    )
            if row["reply_to"]:
                self._validate_reply(sender, recipient, row["reply_to"])
        else:
            self._authorize(sender, recipient, row["reply_to"])
        if row["created_at"] + 86400 < time.time():
            raise ValueError("delivery_expired")
        if row.get("assignment_id"):
            revision = self._work_revision(row["assignment_id"], row["sender"], row["recipient"])
            if revision != row["work_revision"]:
                raise ValueError("work_item_superseded")
        return recipient

    def _deliver(self, row: dict[str, Any]) -> None:
        if row.get("codex_client_id"):
            self._reconcile_codex_queue(row)
            return
        try:
            recipient = self._authorized_recipient(row)
        except ValueError as exc:
            self._record(row, "blocked", str(exc))
            return
        reply_instruction = "To reply, use pbx_message_send with reply_to set to this message ID."
        if row.get("offers_reply") and not row.get("reply_grant_parent"):
            reply_instruction = "The owner approved one reply to this message. Use pbx_message_send with reply_to set to this message ID."
        elif row.get("scope_request_id"):
            reply_instruction += " If no return route exists, request a DM scope or ask the owner to review one in /dm scopes."
        prompt = (
            f"Agent PBX message from {row['sender']}\n"
            f"Message ID: {row['id']}\n"
            f"{reply_instruction}\n\n"
            "Act within your existing project and campaign authority.\n\n"
            f"{row['body']}"
        )
        has_scope = bool(row.get("scope_request_id"))
        if not has_scope and self.codex_queue and self.codex_queue.target.entity_id == row["recipient"]:
            self._deliver_codex_queue(row, recipient, prompt)
            return
        refusal: str | None = None

        def work_is_current() -> bool:
            nonlocal refusal
            try:
                self._authorized_recipient(row)
                return True
            except ValueError as error:
                refusal = str(error)
                return False

        result = self.delivery.deliver(IdleTargetDeliveryRequest(
            request_id=f"agent-message-{row['id']}-{row['attempt']}",
            entity_id=row["recipient"], message=prompt, requested_delivery="tmux" if has_scope else "auto",
            source="agent_message",
            payload={"message_id": row["id"], "sender_agent_id": row["sender"]},
            expected_codex_session_id=row["recipient_session"],
            before_send=work_is_current if has_scope or row.get("assignment_id") else None,
        ))
        if refusal is not None:
            self._record(row, "blocked", refusal)
            return
        if (
            result.outcome in RETRY_OUTCOMES or result.reason_code in RETRY_REASONS
        ) and result.reason_code != "recipient_thread_changed":
            self._record(row, "pending", result.reason_code)
        else:
            self._record(row, result.outcome.value, result.reason_code)

    def _queue_identity(
        self, row: dict[str, Any], recipient: dict[str, Any] | None,
    ) -> ManagedTerminalIdentity:
        target = self.codex_queue.target if self.codex_queue else None
        if (
            target is None or recipient is None or target.entity_id != row["recipient"]
            or target.thread_id != row["recipient_session"]
            or str(metadata(recipient).get("pbx_mode") or "report").strip().lower() != "report"
        ):
            raise ValueError("codex_queue_target_changed")
        try:
            identity = self.delivery.resolve_managed_identity(recipient)
        except RuntimeError as exc:
            raise QueueUnavailable("Exact managed Codex mapping is unavailable") from exc
        if identity.digest() != target.runtime_sha256:
            raise ValueError("codex_queue_target_changed")
        return identity

    def _deliver_codex_queue(self, row: dict[str, Any], recipient: dict[str, Any], prompt: str) -> None:
        client_id = None

        def claim(generation: str) -> str | None:
            nonlocal client_id
            refreshed = self._queue_identity(row, self._authorized_recipient(row))
            try:
                self.delivery.validate_managed_pane_identity(refreshed)
            except (RuntimeError, OSError) as exc:
                raise QueueUnavailable("Exact live managed Codex pane could not be verified") from exc
            # Read the participants and mapping again after the live pane check.
            self._queue_identity(row, self._authorized_recipient(row))
            client_id = self._claim_codex_queue(row, refreshed.digest(), generation)
            return client_id

        try:
            identity = self._queue_identity(row, recipient)
            receipt = asyncio.run(self.codex_queue.admit(cwd=identity.workspace_path, message=prompt, claim=claim))
        except QueueBusy:
            self._record(row, "pending", "codex_queue_target_busy")
            return
        except ValueError as exc:
            if client_id is None:
                self._record(row, "blocked", str(exc))
            # An exception after claiming cannot reopen the send.
            return
        except QUEUE_ERRORS:
            if client_id is None:
                self._record(row, "pending", "codex_queue_unavailable")
            return
        if receipt is not None and client_id is not None:
            self._settle_codex_queue(row, client_id, receipt)

    def _claim_codex_queue(self, row: dict[str, Any], runtime: str, generation: str) -> str | None:
        client_id = str(uuid4())
        with self._connect() as conn:
            reserved = conn.execute(
                """
                UPDATE agent_messages SET state = 'ambiguous', reason = 'codex_queue_send_unconfirmed',
                    body = '', next_attempt = ?
                WHERE id = ? AND state = 'pending' AND attempt = ?
                """, (time.time(), row["id"], row["attempt"]),
            )
            if not reserved.rowcount:
                return None
            conn.execute(
                """
                INSERT INTO agent_message_codex_queue
                    (message_id, client_id, runtime_sha256, server_generation)
                VALUES (?, ?, ?, ?)
                """, (row["id"], client_id, runtime, generation),
            )
        self._audit_queue(row, "ambiguous", "codex_queue_send_unconfirmed")
        return client_id

    def _reconcile_codex_queue(self, row: dict[str, Any]) -> None:
        reason = "codex_queue_send_unconfirmed"
        try:
            identity = self._queue_identity(row, self.store.get_agent(row["recipient"]))
            if identity.digest() != row["queue_runtime_sha256"]:
                raise ValueError("codex_queue_target_changed")
            receipt = asyncio.run(self.codex_queue.reconcile(
                cwd=identity.workspace_path, generation=row["server_generation"],
                client_id=row["codex_client_id"], queue_id=row["queue_id"],
            ))
        except ValueError:
            receipt = QueueReceipt()
            reason = "codex_queue_target_changed"
        except QUEUE_ERRORS:
            receipt = QueueReceipt()
            reason = "codex_queue_readback_unavailable"
        self._settle_codex_queue(row, row["codex_client_id"], receipt, uncertain_reason=reason)

    def _settle_codex_queue(
        self, row: dict[str, Any], client_id: str, receipt: QueueReceipt,
        *, uncertain_reason: str = "codex_queue_send_unconfirmed",
    ) -> None:
        if receipt.turn_id:
            state, reason = "delivered", "codex_queue_item_committed"
        elif receipt.queue_id:
            state, reason = "queued", "codex_queue_item_admitted"
        else:
            state, reason = "ambiguous", uncertain_reason
        delay = min(60, 3 * 2 ** min(row["attempt"], 5))
        with self._connect() as conn:
            previous = conn.execute(
                "SELECT state, reason FROM agent_messages WHERE id = ?", (row["id"],),
            ).fetchone()
            updated = conn.execute(
                """
                UPDATE agent_messages SET state = ?, reason = ?, next_attempt = ?, attempt = attempt + 1
                WHERE id = ? AND state IN ('queued', 'ambiguous') AND EXISTS (
                    SELECT 1 FROM agent_message_codex_queue WHERE message_id = ? AND client_id = ?
                )
                """, (state, reason, time.time() + delay, row["id"], row["id"], client_id),
            )
            if updated.rowcount:
                conn.execute(
                    """
                    UPDATE agent_message_codex_queue SET queue_id = COALESCE(?, queue_id),
                        turn_id = COALESCE(?, turn_id) WHERE message_id = ? AND client_id = ?
                    """, (receipt.queue_id, receipt.turn_id, row["id"], client_id),
                )
        if updated.rowcount and (previous["state"], previous["reason"]) != (state, reason):
            self._audit_queue(row, state, reason)

    def _audit_queue(self, row: dict[str, Any], state: str, reason: str) -> None:
        self.store.append_event(
            "agent_message_delivery",
            {"message_id": row["id"], "sender": row["sender"], "state": state, "reason": reason},
            row["recipient"],
        )

    def _record(self, row: dict[str, Any], state: str, reason: str) -> None:
        delay = min(60, 3 * 2 ** min(row["attempt"], 5))
        with self._connect() as conn:
            updated = conn.execute(
                """
                UPDATE agent_messages
                SET state = ?, reason = ?, body = ?, attempt = attempt + 1, next_attempt = ?
                WHERE id = ? AND state = 'pending' AND attempt = ?
                """,
                (state, reason, row["body"] if state == "pending" else "",
                 time.time() + delay, row["id"], row["attempt"]),
            )
            if updated.rowcount and state == "delivered" and row.get("offers_reply") and not row.get("reply_grant_parent"):
                self.require_message_scopes().offer_reply(conn, row["id"])
        if updated.rowcount and (state != "pending" or not row["attempt"]):
            self.store.append_event(
                "agent_message_delivery",
                {"message_id": row["id"], "sender": row["sender"], "state": state, "reason": reason},
                row["recipient"],
            )

    async def run(self) -> None:
        while True:
            try:
                await asyncio.to_thread(self.deliver_due)
                if self.follow_up is not None:
                    await asyncio.to_thread(self.follow_up)
            except Exception:
                logger.exception("Agent PBX message delivery worker failed")
            await asyncio.sleep(2)


def configured_messaging(
    store: Any, path: Path, audience: str, *, allow_codex_queue: bool = False,
) -> AgentMessagingService | None:
    if os.environ.get("AGENT_PBX_MESSAGING_ENABLED") != "1":
        return None
    queue_config = os.environ.get(QUEUE_TARGET_ENV)
    codex_queue = CodexQueueDelivery(QueueTarget.from_config(queue_config)) if queue_config and allow_codex_queue else None
    return AgentMessagingService(
        store, path, orchestrator=os.environ.get("AGENT_PBX_MESSAGING_ORCHESTRATOR", "").strip(),
        audience=audience,
        codex_queue=codex_queue,
        scope_requests=os.environ.get("AGENT_PBX_DM_SCOPE_REQUESTS") == "1",
        standing_scopes=frozenset(
            message_uuid(scope.strip()) for scope in os.environ.get(STANDING_SCOPE_ENV, "").split(",") if scope.strip()
        ),
        scope_agents=frozenset(
            agent.strip() for agent in os.environ.get("AGENT_PBX_DM_SCOPE_AGENTS", "").split(",")
            if agent.strip()
        ),
    )
