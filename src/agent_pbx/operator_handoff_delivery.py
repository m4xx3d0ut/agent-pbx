"""Durable APRV attempt history and the exact pre-paste retry gate."""

from __future__ import annotations

import json
from sqlite3 import Connection
from typing import Any, Protocol

from .persistence.transactions import begin_immediate
from .security import now_ts

APPROVAL_STATUSES = ("proposed", "approved", "pending_launch")
PRE_PASTE_REFUSALS = {"target_not_ready", "overlay_active", "blocked", "stale_mapping"}


def delivery_phase(command: dict[str, Any]) -> str:
    result = command.get("result") or {}
    outcome = result.get("outcome")
    if outcome == "delivered" and command.get("status") == "sent":
        return "submitted"
    payload = command.get("payload") or {}
    if payload.get("resolved_delivery") == "queue" and command.get("status") in {"queued", "delivered", "acked"}:
        return "queued"
    if outcome in PRE_PASTE_REFUSALS and outcome == command.get("status"):
        return "refused"
    return "ambiguous"


class HandoffDeliveryStore(Protocol):
    def connect(self) -> Connection: ...

    def get_command(self, command_id: str) -> dict[str, Any] | None: ...

    def get_operator_handoff(self, handoff_id: str) -> dict[str, Any] | None: ...


class HandoffDeliveryAttempts:
    def __init__(self, store: HandoffDeliveryStore) -> None:
        self.store = store

    def latest(self, handoff_id: str) -> dict[str, Any] | None:
        with self.store.connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM operator_handoff_delivery_attempts
                WHERE handoff_id = ? ORDER BY attempt DESC LIMIT 1
                """,
                (handoff_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    @staticmethod
    def _legacy_command_id(conn, handoff_id: str) -> str | None:
        row = conn.execute(
            """
            SELECT command_id FROM commands
            WHERE json_extract(payload_json, '$.source') = 'operator_handoff'
              AND json_extract(payload_json, '$.handoff_id') = ?
            ORDER BY created_at DESC, command_id DESC LIMIT 1
            """,
            (handoff_id,),
        ).fetchone()
        return row["command_id"] if row is not None else None

    @staticmethod
    def purge_thread_commands(conn: Connection, agent_id: str) -> None:
        """Purge thread commands except evidence still fencing handoff approval."""
        conn.execute(
            """
            DELETE FROM commands
            WHERE agent_id = ?
              AND command_id NOT IN (
                  SELECT command_id FROM operator_handoffs
                  WHERE command_id IS NOT NULL AND status IN (?, ?, ?)
              )
              AND NOT EXISTS (
                  SELECT 1 FROM operator_handoffs h
                  WHERE json_extract(commands.payload_json, '$.source') = 'operator_handoff'
                    AND h.handoff_id = json_extract(commands.payload_json, '$.handoff_id')
                    AND h.status IN (?, ?, ?)
              )
            """,
            (agent_id, *APPROVAL_STATUSES, *APPROVAL_STATUSES),
        )
        # A retained receipt must not survive the purge as pollable work.
        conn.execute(
            """
            UPDATE commands
            SET status = CASE WHEN status = 'queued' THEN 'canceled' ELSE status END,
                payload_json = json_remove(payload_json, '$.message', '$.text')
            WHERE agent_id = ?
            """,
            (agent_id,),
        )

    def legacy_command(self, handoff_id: str) -> dict[str, Any] | None:
        with self.store.connect() as conn:
            command_id = self._legacy_command_id(conn, handoff_id)
        return self.store.get_command(command_id) if command_id is not None else None

    @staticmethod
    def withdrawal_receipt(conn, handoff_id: str, command_id: str | None) -> str | None:
        """Check the latest exact delivery evidence inside the withdrawal transaction."""
        attempt = conn.execute(
            """
            SELECT a.*, c.agent_id AS command_agent_id, c.status AS command_status,
                   c.result_json, c.payload_json
            FROM operator_handoff_delivery_attempts a
            LEFT JOIN commands c ON c.command_id = a.command_id
            WHERE a.handoff_id = ? ORDER BY a.attempt DESC LIMIT 1
            """,
            (handoff_id,),
        ).fetchone()
        if attempt is None:
            if command_id is None and HandoffDeliveryAttempts._legacy_command_id(conn, handoff_id) is None:
                return None
        elif command_id is not None and attempt["command_id"] == command_id and attempt["phase"] == "refused":
            receipt = json.loads(attempt["receipt_json"] or "{}")
            result = json.loads(attempt["result_json"] or "{}")
            payload = json.loads(attempt["payload_json"] or "{}")
            identity = result.get("target_identity_sha256")
            if (
                result.get("input_phase") == receipt.get("input_phase") == "pre_paste"
                and result.get("outcome") in PRE_PASTE_REFUSALS
                and result["outcome"] == attempt["command_status"]
                and result.get("command_id") == receipt.get("command_id") == command_id
                and result.get("request_id") == attempt["request_id"]
                and result.get("entity_id") == attempt["entity_id"] == attempt["command_agent_id"]
                and identity and identity == receipt.get("target_identity_sha256")
                and payload.get("source") == "operator_handoff"
                and payload.get("handoff_id") == handoff_id
                and payload.get("message_sha256") == attempt["message_sha256"]
            ):
                return command_id
        raise ValueError("handoff delivery evidence does not prove a pre-paste withdrawal")

    def reserve(
        self,
        handoff: dict[str, Any],
        *,
        request_id: str,
        entity_id: str,
        target_fork_id: str | None,
        mode: str,
        message_sha256: str,
        retry_command_id: str | None,
    ) -> dict[str, Any]:
        handoff_id = handoff["handoff_id"]
        with self.store.connect() as conn:
            begin_immediate(conn)
            row = conn.execute(
                "SELECT * FROM operator_handoffs WHERE handoff_id = ?", (handoff_id,)
            ).fetchone()
            current = now_ts()
            if row is None or row["status"] not in APPROVAL_STATUSES:
                raise ValueError("handoff no longer awaits approval")
            if row["expires_at"] is not None and row["expires_at"] <= current:
                raise ValueError("handoff has expired")
            if row["updated_at"] != handoff["updated_at"]:
                raise ValueError("handoff changed during approval; refresh the review")
            prior = conn.execute(
                """
                SELECT * FROM operator_handoff_delivery_attempts
                WHERE handoff_id = ? ORDER BY attempt DESC LIMIT 1
                """,
                (handoff_id,),
            ).fetchone()
            target_sha256 = None
            if retry_command_id is None:
                if (
                    prior is not None
                    or row["command_id"] is not None
                    or self._legacy_command_id(conn, handoff_id) is not None
                ):
                    raise ValueError("handoff already has a delivery attempt")
                attempt = 1
            else:
                if (
                    prior is None
                    or prior["attempt"] != 1
                    or prior["phase"] != "refused"
                    or prior["command_id"] != retry_command_id
                    or row["command_id"] != retry_command_id
                    or prior["entity_id"] != entity_id
                    or prior["target_fork_id"] != target_fork_id
                    or prior["mode"] != "tmux"
                    or mode != "tmux"
                    or prior["message_sha256"] != message_sha256
                ):
                    raise ValueError("retry requires the exact prior refused attempt, recipient and payload")
                command = conn.execute(
                    "SELECT agent_id, status, payload_json, result_json FROM commands WHERE command_id = ?",
                    (retry_command_id,),
                ).fetchone()
                receipt = json.loads(prior["receipt_json"])
                if command is None or command["agent_id"] != entity_id:
                    raise ValueError("prior delivery command is unavailable")
                payload = json.loads(command["payload_json"] or "{}")
                result = json.loads(command["result_json"] or "{}")
                target_sha256 = result.get("target_identity_sha256")
                if (
                    result.get("input_phase") != "pre_paste"
                    or result.get("outcome") not in PRE_PASTE_REFUSALS
                    or result.get("outcome") != command["status"]
                    or result.get("command_id") != retry_command_id
                    or result.get("request_id") != prior["request_id"]
                    or result.get("entity_id") != entity_id
                    or not target_sha256
                    or target_sha256 != receipt.get("target_identity_sha256")
                    or payload.get("delivery_request_id") != prior["request_id"]
                    or payload.get("source") != "operator_handoff"
                    or payload.get("handoff_id") != handoff_id
                    or payload.get("message_sha256") != message_sha256
                ):
                    raise ValueError("prior delivery lacks durable exact pre-paste proof")
                attempt = 2
            conn.execute(
                """
                INSERT INTO operator_handoff_delivery_attempts
                    (handoff_id, attempt, request_id, entity_id, target_fork_id,
                     mode, message_sha256, phase)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'dispatching')
                """,
                (handoff_id, attempt, request_id, entity_id, target_fork_id, mode, message_sha256),
            )
            conn.execute(
                """
                UPDATE operator_handoffs
                SET status = 'approved', target_operator_fork_id = COALESCE(?, target_operator_fork_id),
                    updated_at = ?
                WHERE handoff_id = ?
                """,
                (target_fork_id, current, handoff_id),
            )
        return {
            "handoff_id": handoff_id,
            "attempt": attempt,
            "request_id": request_id,
            "entity_id": entity_id,
            "message_sha256": message_sha256,
            "reserved_at": current,
            "expected_target_sha256": target_sha256,
        }

    def can_dispatch(self, attempt: dict[str, Any]) -> bool:
        with self.store.connect() as conn:
            return conn.execute(
                """
                SELECT 1 FROM operator_handoff_delivery_attempts a
                JOIN operator_handoffs h USING (handoff_id)
                WHERE a.handoff_id = ? AND a.request_id = ? AND a.phase = 'dispatching'
                  AND h.status = 'approved' AND h.updated_at = ?
                  AND (h.expires_at IS NULL OR h.expires_at > ?)
                """,
                (attempt["handoff_id"], attempt["request_id"], attempt["reserved_at"], now_ts()),
            ).fetchone() is not None

    def project(self, handoff: dict[str, Any]) -> dict[str, Any]:
        latest = self.latest(handoff["handoff_id"])
        evidence = dict(handoff.get("delivery_evidence") or {})
        if latest is None:
            if handoff.get("command_id") or handoff.get("status") not in APPROVAL_STATUSES:
                return handoff
            legacy = self.legacy_command(handoff["handoff_id"])
            if legacy is None:
                return handoff
            result = legacy.get("result") or {}
            evidence.update(
                phase=delivery_phase(legacy),
                retry_available=False,
                prior_receipt={
                    "command_id": legacy["command_id"],
                    "request_id": result.get("request_id"),
                    "outcome": result.get("outcome") or legacy["status"],
                    "reason_code": result.get("reason_code"),
                },
            )
            return {
                **handoff,
                "safe_to_start": False,
                "command_id": legacy["command_id"],
                "delivery_status": legacy["status"],
                "delivery_evidence": evidence,
            }
        if latest["phase"] == "dispatching":
            seen = evidence.get("attempt_receipt")
            evidence.update(
                phase="dispatching",
                retry_available=False,
                prior_receipt=seen,
                pending_request_id=latest["request_id"],
            )
        elif handoff.get("status") != "approved" or handoff.get("expired"):
            evidence["retry_available"] = False
        return {
            **handoff,
            "delivery_evidence": evidence,
            "safe_to_start": handoff["safe_to_start"] and latest["phase"] in {"submitted", "queued"},
        }

    def finish(
        self,
        attempt: dict[str, Any],
        command: dict[str, Any],
        evidence: dict[str, Any],
        metadata: dict[str, Any],
    ) -> dict[str, Any]:
        handoff_id = attempt["handoff_id"]
        command_id = command["command_id"]
        payload = command.get("payload") or {}
        if (
            command.get("agent_id") != attempt["entity_id"]
            or payload.get("handoff_id") != handoff_id
            or payload.get("delivery_request_id") != attempt["request_id"]
            or payload.get("message_sha256") != attempt["message_sha256"]
        ):
            raise ValueError("handoff command does not match its exact delivery reservation")
        result = command.get("result") or {}
        phase = delivery_phase(command)
        receipt = {
            "attempt": attempt["attempt"],
            "request_id": attempt["request_id"],
            "command_id": command_id,
            "phase": phase,
            "outcome": result.get("outcome") or command["status"],
            "reason_code": result.get("reason_code"),
            "input_phase": result.get("input_phase"),
            "target_identity_sha256": result.get("target_identity_sha256"),
        }
        retry_available = (
            attempt["attempt"] == 1
            and phase == "refused"
            and result.get("input_phase") == "pre_paste"
            and bool(result.get("target_identity_sha256"))
        )
        with self.store.connect() as conn:
            begin_immediate(conn)
            row = conn.execute(
                "SELECT * FROM operator_handoffs WHERE handoff_id = ?", (handoff_id,)
            ).fetchone()
            if row is None:
                raise ValueError("handoff disappeared during delivery")
            changed = conn.execute(
                """
                UPDATE operator_handoff_delivery_attempts
                SET phase = ?, command_id = ?, receipt_json = ?
                WHERE handoff_id = ? AND request_id = ? AND phase = 'dispatching'
                """,
                (phase, command_id, json.dumps(receipt), handoff_id, attempt["request_id"]),
            )
            if changed.rowcount != 1:
                raise ValueError("handoff delivery attempt already settled")
            prior = conn.execute(
                """
                SELECT receipt_json FROM operator_handoff_delivery_attempts
                WHERE handoff_id = ? AND attempt < ? ORDER BY attempt DESC LIMIT 1
                """,
                (handoff_id, attempt["attempt"]),
            ).fetchone()
            combined = {
                **evidence,
                "phase": phase,
                "attempt_receipt": receipt,
                "prior_receipt": json.loads(prior["receipt_json"]) if prior is not None else None,
                "retry_available": retry_available and row["status"] == "approved",
                "agent_acknowledged": bool(row["acknowledged_at"]),
                "agent_started": bool(row["started_at"]),
            }
            status = row["status"]
            if status == "approved" and phase in {"submitted", "queued"}:
                status = "sent"
            conn.execute(
                """
                UPDATE operator_handoffs
                SET status = ?, command_id = ?, tmux_pane_id = ?, delivery_status = ?,
                    delivery_evidence_json = ?, metadata_json = ?, updated_at = ?
                WHERE handoff_id = ?
                """,
                (status, command_id, evidence.get("tmux_pane_id"), command["status"],
                 json.dumps(combined), json.dumps({**json.loads(row["metadata_json"] or "{}"), **metadata}),
                 now_ts(), handoff_id),
            )
        updated = self.store.get_operator_handoff(handoff_id)
        if updated is None:
            raise RuntimeError("handoff delivery projection disappeared")
        return self.project(updated)
