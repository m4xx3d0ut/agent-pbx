"""Exact campaign assignment delivery evidence and one durable retry claim."""

from __future__ import annotations

import json
from sqlite3 import Connection
from typing import Literal, Protocol
import uuid

from pydantic import BaseModel, ConfigDict, Field

from .persistence.transactions import begin_immediate
from .security import now_ts


START_SOURCE = "operator_campaign_start"
RETRY_SOURCE = "operator_campaign_retry"
ACK_EVENT = "assignment_delivery_acknowledged"
CLAIM_EVENT = "assignment_delivery_retry_reserved"
RESULT_EVENT = "assignment_delivery_retry_settled"
REFUSALS = frozenset({"target_not_ready", "overlay_active", "blocked"})
DELIVERY_VERSION = "agent-pbx.idle-target-delivery/v1"


class OperatorAssignmentDeliveryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operator_agent_id: str = Field(min_length=1, max_length=120)
    action: Literal["owner_relay", "human_ack", "retry"]
    original_command_id: str = Field(min_length=1, max_length=120)
    recipient_agent_id: str = Field(min_length=1, max_length=120)
    operator_fork_id: str = Field(min_length=1, max_length=120)
    payload_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class AssignmentDeliveryStore(Protocol):
    def connect(self) -> Connection: ...


def proved_pre_paste(result: dict) -> bool:
    identity = result.get("target_identity_sha256")
    return (
        result.get("api_version") == DELIVERY_VERSION
        and result.get("input_phase") == "pre_paste"
        and result.get("outcome") in REFUSALS
        and isinstance(identity, str)
        and len(identity) == 64
        and all(character in "0123456789abcdef" for character in identity)
        and result.get("replayed") is False
    )


class AssignmentDeliveryReceipts:
    def __init__(self, store: AssignmentDeliveryStore) -> None:
        self.store = store

    def link_followup(self, assignment_id: str, command: dict) -> None:
        """Advance an active assignment while preserving historical completion."""
        payload = command["payload"]
        current = now_ts()
        with self.store.connect() as conn:
            conn.execute(
                """
                UPDATE operator_campaign_assignments
                SET state = ?, last_command_id = ?, updated_at = ?,
                    operator_fork_id = COALESCE(?, operator_fork_id),
                    fork_track_id = COALESCE(?, fork_track_id)
                WHERE assignment_id = ? AND completed_at IS NULL
                  AND EXISTS (SELECT 1 FROM operator_campaigns c
                              WHERE c.campaign_id = operator_campaign_assignments.campaign_id
                                AND c.completed_at IS NULL)
                """,
                ("sent" if command["status"] == "sent" else "waiting", command["command_id"], current,
                 payload.get("operator_fork_id"), payload.get("fork_track_id"), assignment_id),
            )

    def is_original_payload(self, campaign_id: str, assignment_id: str, digest: str) -> bool:
        with self.store.connect() as conn:
            return conn.execute(
                """
                SELECT 1 FROM operator_campaign_events e LEFT JOIN commands c
                    ON c.command_id = COALESCE(e.command_id, json_extract(e.detail_json, '$.delivery_error.command_id'))
                WHERE e.campaign_id = ? AND e.assignment_id = ?
                  AND e.event_type IN ('assignment_dispatched', 'dispatch_failed')
                  AND COALESCE(json_extract(e.detail_json, '$.payload_sha256'),
                               json_extract(c.payload_json, '$.message_sha256')) = ?
                LIMIT 1
                """,
                (campaign_id, assignment_id, digest),
            ).fetchone() is not None

    def followup_is_available(self, campaign_id: str, assignment_id: str) -> bool:
        with self.store.connect() as conn:
            return not self._retry_is_unsettled(
                conn, {"campaign_id": campaign_id, "assignment_id": assignment_id},
            )

    def initial_send_is_current(self, campaign_id: str, assignment_id: str) -> bool:
        with self.store.connect() as conn:
            return conn.execute(
                """
                SELECT 1 FROM operator_campaign_assignments a
                JOIN operator_campaigns c USING (campaign_id)
                WHERE a.campaign_id = ? AND a.assignment_id = ? AND a.state = 'pending'
                  AND a.completed_at IS NULL AND c.completed_at IS NULL
                  AND a.last_command_id IS NULL
                """,
                (campaign_id, assignment_id),
            ).fetchone() is not None

    @staticmethod
    def _append(conn, row, actor, event_type, summary, command_id, detail) -> dict:
        cursor = conn.execute(
            """
            INSERT INTO operator_campaign_events
                (campaign_id, assignment_id, operator_agent_id, target_agent_id,
                 event_type, summary, command_id, detail_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (row["campaign_id"], row["assignment_id"], actor, row["target_agent_id"],
             event_type, summary, command_id, json.dumps(detail), now_ts()),
        )
        return {"event_id": cursor.lastrowid, **detail}

    def record_or_reserve(
        self,
        campaign_id: str,
        assignment_id: str,
        request: OperatorAssignmentDeliveryRequest,
        *,
        authenticated_recipient_session_id: str | None = None,
    ) -> dict:
        with self.store.connect() as conn:
            begin_immediate(conn)
            row = conn.execute(
                """
                SELECT a.*, c.operator_agent_id AS campaign_owner,
                       c.completed_at AS campaign_completed_at
                FROM operator_campaign_assignments a JOIN operator_campaigns c USING (campaign_id)
                WHERE a.campaign_id = ? AND a.assignment_id = ?
                """,
                (campaign_id, assignment_id),
            ).fetchone()
            if row is None or row["delivery_topology"] != "operator_fork":
                raise ValueError("managed fork assignment not found for campaign")
            fork = conn.execute(
                """SELECT fork_agent_id, logical_operator_agent_id, source_caller_agent_id,
                          fork_codex_session_id
                   FROM operator_forks WHERE operator_fork_id = ?""",
                (request.operator_fork_id,),
            ).fetchone()
            if (
                fork is None
                or fork["fork_agent_id"] != request.recipient_agent_id
                or fork["logical_operator_agent_id"] != row["campaign_owner"]
                or fork["source_caller_agent_id"] != row["target_agent_id"]
                or row["operator_fork_id"] not in (None, request.operator_fork_id)
            ):
                raise ValueError("assignment delivery recipient or fork changed")
            actor = request.operator_agent_id
            expected_actor = request.recipient_agent_id if request.action == "human_ack" else row["campaign_owner"]
            if actor != expected_actor:
                raise ValueError("assignment delivery action requires the exact owner or recipient")

            if authenticated_recipient_session_id is not None and (
                request.action != "human_ack"
                or fork["fork_codex_session_id"] != authenticated_recipient_session_id
            ):
                raise ValueError("recipient acknowledgement requires the current fork thread")
            attempt, automation, retryable = self._original(conn, row, request)
            if request.action != "retry":
                provenance = (
                    "owner_attestation" if request.action == "owner_relay"
                    else "recipient_acknowledgement" if authenticated_recipient_session_id is not None
                    else "controller_attested_recipient_acknowledgement"
                )
                return self._acknowledge(conn, row, request, attempt, automation, provenance)
            if (
                not retryable
                or row["state"] != "waiting"
                or row["last_command_id"] != request.original_command_id
                or row["last_report_id"] is not None
                or row["completed_at"] is not None
                or row["campaign_completed_at"] is not None
            ):
                raise ValueError("assignment delivery has no current retryable pre-paste refusal")
            if self._event(conn, row, ACK_EVENT) or self._event(conn, row, CLAIM_EVENT):
                raise ValueError("assignment delivery already acknowledged or retry reserved")
            return self._append(
                conn, row, actor, CLAIM_EVENT, "Exact assignment retry reserved", request.original_command_id,
                {
                    "original": attempt,
                    "automation": automation,
                    "request_id": f"campaign-assignment-retry-{uuid.uuid4().hex}",
                },
            )

    @staticmethod
    def _original(conn, row, request) -> tuple[dict, dict, bool]:
        events = conn.execute(
            """
            SELECT event_id, event_type, detail_json FROM operator_campaign_events
            WHERE campaign_id = ? AND assignment_id = ?
              AND event_type IN ('assignment_dispatched', 'dispatch_failed')
              AND COALESCE(command_id, json_extract(detail_json, '$.delivery_error.command_id')) = ?
            ORDER BY event_id
            """,
            (row["campaign_id"], row["assignment_id"], request.original_command_id),
        ).fetchall()
        command = conn.execute(
            "SELECT agent_id, type, payload_json, result_json, status FROM commands WHERE command_id = ?",
            (request.original_command_id,),
        ).fetchone()
        if len(events) != 1 or command is None or command["type"] != "send_input":
            raise ValueError("exact original assignment delivery evidence is unavailable")
        event = events[0]
        payload = json.loads(command["payload_json"])
        result = json.loads(command["result_json"] or "{}")
        if (
            command["agent_id"] != request.recipient_agent_id
            or payload.get("source") != START_SOURCE
            or payload.get("campaign_id") != row["campaign_id"]
            or payload.get("assignment_id") != row["assignment_id"]
            or payload.get("operator_fork_id") != request.operator_fork_id
            or payload.get("fork_agent_id") != request.recipient_agent_id
            or payload.get("target_agent_id") != row["target_agent_id"]
            or payload.get("message_sha256") != request.payload_sha256
        ):
            raise ValueError("original assignment delivery payload or recipient does not match")
        original = {
            "campaign_id": row["campaign_id"],
            "assignment_id": row["assignment_id"],
            "command_id": request.original_command_id,
            "recipient_agent_id": request.recipient_agent_id,
            "operator_fork_id": request.operator_fork_id,
            "payload_sha256": request.payload_sha256,
            "event_id": event["event_id"],
        }
        snapshot = json.loads(event["detail_json"])
        if snapshot.get("payload_sha256", request.payload_sha256) != request.payload_sha256:
            raise ValueError("original assignment event payload changed")
        failed = event["event_type"] == "dispatch_failed"
        observed = snapshot.get("delivery_error") if failed else None
        terminal = observed if isinstance(observed, dict) else {}
        automation = {
            "outcome": terminal.get("outcome") or snapshot.get("delivery_status") or "unknown",
            "input_phase": terminal.get("input_phase"),
            "target_identity_sha256": terminal.get("target_identity_sha256"),
        }
        safe = (
            failed
            and terminal == result
            and result.get("command_id") == request.original_command_id
            and result.get("request_id") == payload.get("delivery_request_id")
            and result.get("entity_id") == request.recipient_agent_id
            and result.get("outcome") == command["status"]
            and payload.get("resolved_delivery") == "tmux"
            and proved_pre_paste(result)
        )
        return original, automation, safe

    @staticmethod
    def _event(conn, row, event_type):
        return conn.execute(
            """
            SELECT event_id, detail_json FROM operator_campaign_events
            WHERE campaign_id = ? AND assignment_id = ? AND event_type = ?
            ORDER BY event_id DESC LIMIT 1
            """,
            (row["campaign_id"], row["assignment_id"], event_type),
        ).fetchone()

    def _retry_is_unsettled(self, conn, row) -> bool:
        return self._event(conn, row, CLAIM_EVENT) is not None and self._event(conn, row, RESULT_EVENT) is None

    def _acknowledge(self, conn, row, request, original, automation, provenance) -> dict:
        if self._retry_is_unsettled(conn, row):
            raise ValueError("assignment delivery retry is in flight or unresolved")
        existing = self._event(conn, row, ACK_EVENT)
        if existing is not None:
            detail = json.loads(existing["detail_json"])
            if (
                detail["original"] == original and detail["acknowledgement"] == request.action
                and detail["acknowledgement_provenance"]["kind"] == provenance
            ):
                return {"event_id": existing["event_id"], **detail}
            raise ValueError("assignment delivery already has a different acknowledgement")
        return self._append(
            conn, row, request.operator_agent_id, ACK_EVENT, "Exact assignment acknowledgement recorded",
            request.original_command_id,
            {
                "original": original,
                "automation": automation,
                "acknowledgement": request.action,
                "acknowledgement_provenance": {
                    "kind": provenance,
                    "actor_agent_id": request.operator_agent_id,
                },
            },
        )

    def retry_is_current(self, claim: dict) -> bool:
        original = claim["original"]
        with self.store.connect() as conn:
            row = conn.execute(
                """
                SELECT a.campaign_id, a.assignment_id FROM operator_campaign_assignments a
                JOIN operator_campaigns c USING (campaign_id)
                JOIN operator_forks f ON f.operator_fork_id = a.operator_fork_id
                WHERE a.campaign_id = ? AND a.assignment_id = ? AND a.operator_fork_id = ?
                  AND f.fork_agent_id = ? AND f.logical_operator_agent_id = c.operator_agent_id
                  AND f.source_caller_agent_id = a.target_agent_id
                  AND a.state = 'waiting' AND a.last_command_id = ?
                  AND a.last_report_id IS NULL AND a.completed_at IS NULL AND c.completed_at IS NULL
                """,
                (original["campaign_id"], original["assignment_id"], original["operator_fork_id"],
                 original["recipient_agent_id"], original["command_id"]),
            ).fetchone()
            if row is None or self._event(conn, row, ACK_EVENT):
                return False
            reserved = self._event(conn, row, CLAIM_EVENT)
            return reserved is not None and reserved["event_id"] == claim["event_id"]

    def settle_retry(self, claim: dict, actor: str, result: dict) -> dict:
        original = claim["original"]
        with self.store.connect() as conn:
            begin_immediate(conn)
            row = conn.execute(
                "SELECT * FROM operator_campaign_assignments WHERE assignment_id = ? AND campaign_id = ?",
                (original["assignment_id"], original["campaign_id"]),
            ).fetchone()
            reserved = self._event(conn, row, CLAIM_EVENT)
            if (
                reserved is None
                or reserved["event_id"] != claim["event_id"]
                or self._event(conn, row, RESULT_EVENT)
                or result["request_id"] != claim["request_id"]
                or result["entity_id"] != original["recipient_agent_id"]
            ):
                raise ValueError("exact assignment retry reservation changed")
            if result["outcome"] == "delivered":
                conn.execute(
                    """
                    UPDATE operator_campaign_assignments
                    SET state = 'sent', last_command_id = ?, updated_at = ?
                    WHERE assignment_id = ? AND state = 'waiting' AND last_command_id = ?
                      AND completed_at IS NULL AND last_report_id IS NULL
                      AND EXISTS (SELECT 1 FROM operator_campaigns c
                                  WHERE c.campaign_id = operator_campaign_assignments.campaign_id
                                    AND c.completed_at IS NULL)
                    """,
                    (result["command_id"], now_ts(), original["assignment_id"], original["command_id"]),
                )
            return self._append(
                conn, row, actor, RESULT_EVENT, "Exact assignment retry settled", result["command_id"],
                {
                    "original": original,
                    "retry": {
                        "command_id": result["command_id"],
                        "outcome": result["outcome"],
                        "reason_code": result["reason_code"],
                        "input_phase": result.get("input_phase"),
                    },
                },
            )
