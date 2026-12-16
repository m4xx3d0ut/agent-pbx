from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import hashlib
import json
import os
import re
import sqlite3
import socket
import uuid
from pathlib import Path
from typing import Any

from . import tmux as tmux_support
from .project_spawn import (
    PROJECT_SPAWN_MODES,
    validate_project_spawn_preflight,
)
from .schemas import (
    AgentRegisterRequest,
    CommandCreateRequest,
    OperatorAssignmentCreate,
    ReportCreateRequest,
)
from .runtime_tmux import (
    process_start_ticks as runtime_process_start_ticks,
    runtime_mapping_tmux_binary,
)
from .security import now_ts
from .store import Store
from .operator_authority import (
    OPERATOR_AUTHORITY_TRUSTED_WORKBENCH,
    OperatorAuthorityService,
)
from .operator_delegation import (
    delegation_lease_matches_handoff,
    execution_scope_requires_manual_approval,
    normalize_delegation_lease_scope,
    normalize_execution_scope,
)
from .operator_actions import project_handoff_action
from .operator_assignment_delivery import (
    RETRY_SOURCE,
    START_SOURCE,
    AssignmentDeliveryReceipts,
    OperatorAssignmentDeliveryRequest,
    proved_pre_paste,
)
from .operator_handoff_delivery import HandoffDeliveryAttempts, delivery_phase
from .operator_kb_sync import (
    OperatorKbBundleV2Service,
    logical_project_identity,
)
from .durable_helpers import DurableHelperRegistry
from .dynamic_resources import DynamicResourceBroker
from .terminal_delivery import (
    IdleTargetDeliveryError,
    IdleTargetDeliveryOutcome,
    IdleTargetDeliveryRequest,
    IdleTargetDeliveryService,
)
from .tmux_binary import configured_tmux_binary


CALLER_AGENT_TYPE = "caller"
OPERATOR_AGENT_TYPE = "operator"
TERMINAL_OPERATOR_BASE_STATES = {
    "done",
    "complete",
    "completed",
    "blocked",
    "failed",
    "canceled",
    "cancelled",
    "superseded",
}
TERMINAL_OPERATOR_STATE_PREFIXES = (
    "complete_",
    "complete-",
    "completed_",
    "completed-",
    "blocked_",
    "blocked-",
    "failed_",
    "failed-",
    "canceled_",
    "canceled-",
    "cancelled_",
    "cancelled-",
)
NOHUP_MODE = "nohup"
FORK_READY_STATUSES = {"starting", "running", "ready"}
DEFAULT_FORK_TRACK_ID = "default"
DEFAULT_FORK_PURPOSE = "edit"
DEFAULT_FORK_ACCESS_MODE = "edit"
CAMPAIGN_DELIVERY_TOPOLOGIES = {"operator_fork", "direct_caller"}
FORK_RESUME_IDENTITY_METADATA_KEYS = (
    "fork_codex_session_id",
    "codex_session_id",
    "codex_thread_id",
    "last_resume_codex_session_id",
)


@dataclass(frozen=True)
class _TmuxDeliveryTarget:
    pane: tmux_support.TmuxPane
    tmux_bin: str
    socket_path: str | None = None
    runtime_mapped: bool = False
    codex_like_target: bool = False
    codex_detection: str | None = None
    pane_mode_cleared: bool = False


REVIEW_FORK_PURPOSE = "review"
REVIEW_FORK_ACCESS_MODE = "review_readonly"
REVIEW_ESCALATION_ROUTES = {
    "primary_idle_edit_fork",
    "root_operator",
    "new_write_operator",
}
KNOWLEDGE_LINK_TYPES = {
    "handoff",
    "consult",
    "domain_context",
    "review_context",
}
KNOWLEDGE_LINK_STATUSES = {
    "proposed",
    "active",
    "closed",
    "canceled",
    "cancelled",
}
KNOWLEDGE_TURN_TYPES = {
    "handoff",
    "question",
    "answer",
    "note",
}
KNOWLEDGE_TERMINAL_STATUSES = {"closed", "canceled", "cancelled"}
HANDOFF_STATUSES = {
    "proposed",
    "approved",
    "pending_launch",
    "sent",
    "acknowledged",
    "running",
    "complete",
    "completed",
    "blocked",
    "failed",
    "expired",
    "canceled",
    "cancelled",
}
HANDOFF_TERMINAL_STATUSES = {
    "complete",
    "completed",
    "blocked",
    "failed",
    "expired",
    "canceled",
    "cancelled",
}
HANDOFF_PRESTART_STATUSES = {
    "proposed",
    "approved",
    "pending_launch",
    "sent",
    "acknowledged",
}
HANDOFF_CANCELABLE_STATUSES = {"proposed", "approved", "pending_launch"}
HANDOFF_CANCEL_REASONS = {
    "superseded",
    "no_longer_needed",
    "duplicate",
    "test_or_uat_artifact",
    "created_in_error",
    "other",
}
HANDOFF_INVALID_REPLACEMENT_STATUSES = {
    "blocked",
    "failed",
    "expired",
    "canceled",
    "cancelled",
}
OPERATOR_KB_STATUSES = {
    "proposed",
    "active",
    "retired",
    "rejected",
}
OPERATOR_KB_SCOPES = {"global", "project", "repo", "operator", "caller"}
OPERATOR_KB_REDACTION_STATUSES = {
    "unreviewed",
    "clean",
    "needs_review",
    "blocked",
}
OPERATOR_KB_SEED_RUN_STATUSES = {
    "requested",
    "queued",
    "sent",
    "failed",
    "complete",
    "completed",
    "canceled",
    "cancelled",
}
OPERATOR_KB_SEED_TERMINAL_STATUSES = {
    "failed",
    "complete",
    "completed",
    "canceled",
    "cancelled",
}
OPERATOR_KB_SECRET_PATTERNS = (
    re.compile(
        r"(?i)\b(api[_-]?key|token|password|secret|credential|private[_-]?key)"
        r"\s*[:=]\s*['\"]?[^\s'\"`]+"
    ),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{12,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
)
OPERATOR_KB_REPORT_CANDIDATE_KEYS = (
    "operator_kb_candidates",
    "kb_candidates",
    "kb_proposals",
)
DEFAULT_OPERATOR_TMUX_SESSION = "agent-pbx-operators"
OPERATOR_TMUX_SESSION_ENV = "AGENT_PBX_TUI_OPERATOR_TMUX_SESSION"
ID_SAFE = re.compile(r"[^A-Za-z0-9_.-]+")
FORK_LAUNCH_REQUIRED_REASON = (
    "operator fork has not been launched; use the TUI to create the first fork for this caller"
)


def operator_state_is_terminal(state: str) -> bool:
    normalized = str(state or "").strip().lower()
    return bool(
        normalized
        and (
            normalized in TERMINAL_OPERATOR_BASE_STATES
            or normalized.startswith(TERMINAL_OPERATOR_STATE_PREFIXES)
        )
    )


def operator_runbook_payload() -> dict[str, Any]:
    return {
        "title": "Agent PBX Operator Runbook",
        "summary": (
            "Operator agents coordinate caller agents through tracked campaigns. "
            "Campaign tables are the source of truth; caller reports and commands "
            "remain the audit trail."
        ),
        "loop": [
            "Start a campaign with title, objective, shared criteria, and one assignment per caller.",
            "Dispatch or follow up through pbx_operator_start_campaign and pbx_operator_send_followup.",
            "Use operator handoffs for executable domain transfers between operators or review forks without changing fork ownership.",
            "Use manual KB seed runs to ask an operator or fork to propose durable knowledge from its current context.",
            "Compile explicit KB candidates from operator reports when normal work surfaces durable reusable guidance.",
            "Keep the root operator turn active while assignments are running; periodically recheck campaign state.",
            "Inspect caller reports and threads with pbx_operator_get_thread.",
            "Mark each assignment complete, blocked, or needing follow-up with pbx_operator_report_assignment.",
            "Finish the campaign with pbx_operator_finish_campaign only after every assignment is terminal and every actionable handoff, broker request, transaction, and completion receipt is durably validated or acknowledged.",
        ],
        "delivery": [
            "Operator work is routed only to the per-caller Agent PBX forked operator session.",
            "A PBX fork is the visible tmux/Codex pane registered as operator-<n>-fork-<caller>-<hash>.",
            "Each caller session has a default/edit fork; review forks use separate fork_track_id values such as review-1.",
            "Read-only review work should use review forks and write only to the configured work_root outside the caller project directory.",
            "When review work finds an edit task, escalate it to the root operator or to the idle default/edit fork; do not let review forks edit the source project.",
            "When review work needs a new sibling project, request it with pbx_operator_request_project_spawn; the TUI must approve and launch the new caller agent.",
            "When review work needs to transfer domain context to another operator, propose a knowledge handoff; the TUI/root operator approves delivery, either directly or through a bounded campaign lease it explicitly granted.",
            "Campaign delegation leases are available only when source and target Operators have the same activated Trusted Workbench workspace identity. They never cover credentials, provider/cloud work, deploy, publication, push/tag/release, workspace expansion, authority elevation, destructive work, or ambiguous prose-only scopes.",
            "Operator handoffs track required target fork launch, delivery evidence, receiver acknowledgement, running state, TTL expiry, artifact summaries, and terminal state.",
            "A root Operator may use pbx_operator_reconcile_handoff to supersede an already-delivered source-owned handoff that is durably obsolete; this terminally reconciles any retained broker transaction without deleting receipts. Pre-delivery withdrawal still uses ordinary cancellation.",
            "A root Operator may use pbx_operator_deliver_caller for bounded audited coordination with an exact existing caller when no campaign ownership transfer or Operator fork is required. Fork sessions cannot invoke this root-only delivery path.",
            "Every terminal handoff update creates one idempotent completion receipt addressed to the exact source root or source fork; sources review and acknowledge receipts independently of the terminal result.",
            "Report-mode completion injection requires an exact managed tmux mapping or recorded pane. Without exact evidence the durable receipt stays pending for TUI review instead of targeting a guessed pane.",
            "For new handoffs, provide execution_scope with an action_class, mutation_mode, campaign and workspace-set identity where applicable; exact Git commit brokers also require exact_paths, expected_git_parent, and commit_subject.",
            "On a host with root-supervised broker mode enabled, a root Operator may preflight and request one exact Git checkpoint for its own trusted-workbench edit fork with pbx_operator_preflight_broker_checkpoint and pbx_operator_request_broker_checkpoint. The request and awaiting_broker_approval report are durable before F8 returns. The local TUI executes the durable stop, exact broker commit, and same-session resume; the root reads pbx_operator_get_broker_checkpoint and must call pbx_operator_validate_broker_checkpoint with the exact terminal transaction before assignment completion. Edit and review forks cannot request this workflow.",
            "If durable work is discovered after a campaign became terminal, use pbx_operator_create_campaign_successor. It creates one idempotent running successor and never rewrites the predecessor campaign or its reports.",
            "Manual KB seed runs deliver a seed prompt to the selected operator or fork; that session proposes KB entries and updates seed-run status when finished.",
            "Use pbx_operator_kb_context or handoff metadata.kb_query to attach existing active KB entries before transferring domain context; context lookup uses SQLite-local hybrid keyword/semantic retrieval by default and returns query_id/match_id values for pbx_operator_kb_feedback.",
            "Use pbx_operator_kb_list_queries, pbx_operator_kb_get_query, and pbx_operator_kb_feedback to inspect query history, review top matched chunks, record accepted/rejected retrievals, and report misses.",
            "Promote durable operator knowledge into the PBX-managed KB only from the root operator; forks may propose entries, compile explicit report candidates, update their seed-run status, and read active entries.",
            "Knowledge links and handoffs do not create fork edges, campaign assignments, or source-session ownership.",
            "The root operator coordinates campaigns and reviews evidence; it must not implement caller repo changes directly.",
            "Native Codex children may perform bounded local decomposition for this Operator, but they inherit the Operator/fork workspace and tool restrictions; they must not poll or acknowledge PBX commands as another identity, become campaign assignees, route work to PBX peers, or perform durable cross-project work. Do not call the legacy multi_agent_v1 control path.",
            "delivery='queue' creates normal PBX send_input commands for nohup fork sessions.",
            "delivery='tmux' sends directly to a uniquely matched local tmux Codex pane for the fork.",
            "delivery='auto' queues nohup forks and uses tmux for report-mode forks.",
            "Callers must register metadata.codex_session_id before Agent PBX can create a fork.",
        ],
        "guardrails": [
            "Do not poll or ack commands for caller agents.",
            "Treat campaign criteria as completion criteria, not loose guidance.",
            "Use explicit blocked states when a caller cannot complete its assignment.",
            "Free-form allowed_mutation_scope is retained for compatibility but never qualifies a handoff for delegated approval; use the structured execution_scope contract.",
            "Keep operator reports concise and put full review notes in detail.",
        ],
    }


class OperatorService:
    def __init__(
        self,
        store: Store,
        *,
        tmux_bin: str = "tmux",
        durable_helpers: DurableHelperRegistry | None = None,
        dynamic_resources: DynamicResourceBroker | None = None,
        codex_runtime: Any | None = None,
    ) -> None:
        self.store = store
        self.tmux_bin = configured_tmux_binary(tmux_bin)
        self.durable_helpers = durable_helpers
        self.dynamic_resources = dynamic_resources
        snapshot = getattr(codex_runtime, "snapshot", None)
        self.handoff_delivery_attempts = HandoffDeliveryAttempts(store)
        self.assignment_delivery_receipts = AssignmentDeliveryReceipts(store)
        self.idle_target_delivery = IdleTargetDeliveryService(
            store,
            runtime_snapshot=snapshot if callable(snapshot) else None,
            tmux_bin=self.tmux_bin,
        )

    def list_agents(self, *, agent_type: str = "caller") -> list[dict[str, Any]]:
        requested = str(agent_type or "caller").strip().lower()
        agents = self.store.list_agents()
        if requested == "all":
            return agents
        if requested not in {CALLER_AGENT_TYPE, OPERATOR_AGENT_TYPE}:
            raise ValueError("agent_type must be caller, operator, or all")
        return [agent for agent in agents if agent.get("agent_type") == requested]

    def get_thread(self, agent_id: str, *, limit: int = 50) -> list[dict[str, Any]]:
        self._require_agent(agent_id)
        return self.store.list_thread(agent_id, limit=limit)

    def list_forks(
        self,
        *,
        operator_agent_id: str | None = None,
        source_caller_agent_id: str | None = None,
        fork_track_id: str | None = None,
        campaign_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        logical_operator_id = None
        if operator_agent_id:
            logical_operator_id = self._logical_operator_agent_id(
                self._require_operator(operator_agent_id)
            )
        return self.store.list_operator_forks(
            logical_operator_agent_id=logical_operator_id,
            source_caller_agent_id=source_caller_agent_id,
            fork_track_id=(
                self.normalize_fork_track_id(fork_track_id)
                if fork_track_id
                else None
            ),
            campaign_id=campaign_id,
            status=status,
            limit=limit,
        )

    def rebind_fork_source_session(
        self,
        *,
        operator_agent_id: str,
        operator_fork_id: str,
        source_caller_agent_id: str,
        old_source_codex_session_id: str,
        new_source_codex_session_id: str,
        source_cwd: str | None = None,
        codex_host_id: str | None = None,
        reason: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        operator = self._require_operator(operator_agent_id)
        logical_operator_id = self._logical_operator_agent_id(operator)
        caller = self._require_caller(source_caller_agent_id)
        caller_metadata = (
            caller.get("metadata") if isinstance(caller.get("metadata"), dict) else {}
        )
        caller_session_id = str(caller_metadata.get("codex_session_id") or "").strip()
        caller_cwd = str(caller_metadata.get("cwd") or "").strip()
        caller_host_id = str(caller_metadata.get("codex_host_id") or "").strip()
        old_session_id = str(old_source_codex_session_id or "").strip()
        new_session_id = str(new_source_codex_session_id or "").strip()
        if not old_session_id or not new_session_id:
            raise ValueError("old and new source Codex session ids are required")
        if old_session_id == new_session_id:
            raise ValueError("old and new source Codex session ids must differ")
        if not caller_session_id:
            raise ValueError("source caller metadata.codex_session_id is required")
        if caller_session_id != new_session_id:
            raise ValueError("new source Codex session id does not match caller metadata")

        fork = self.store.get_operator_fork(operator_fork_id)
        if fork is None:
            raise ValueError("operator_fork_id not found")
        if str(fork.get("logical_operator_agent_id") or "") != logical_operator_id:
            raise ValueError("operator fork belongs to a different operator")
        if str(fork.get("source_caller_agent_id") or "") != source_caller_agent_id:
            raise ValueError("operator fork belongs to a different source caller")
        if str(fork.get("source_codex_session_id") or "") != old_session_id:
            raise ValueError("operator fork is not associated with the old source session")

        fork_metadata = fork.get("metadata") if isinstance(fork.get("metadata"), dict) else {}
        fork_source_cwd = str(
            fork.get("source_cwd") or fork_metadata.get("source_cwd") or ""
        ).strip()
        requested_source_cwd = str(source_cwd or caller_cwd or "").strip()
        if (
            requested_source_cwd
            and fork_source_cwd
            and requested_source_cwd != fork_source_cwd
        ):
            raise ValueError("source cwd does not match operator fork association")
        resolved_source_cwd = requested_source_cwd or fork_source_cwd or None

        fork_host_id = str(
            fork.get("codex_host_id") or fork_metadata.get("codex_host_id") or ""
        ).strip()
        requested_host_id = str(codex_host_id or caller_host_id or "").strip()
        if (
            requested_host_id
            and fork_host_id
            and requested_host_id != fork_host_id
        ):
            raise ValueError("Codex host id does not match operator fork association")
        resolved_host_id = requested_host_id or fork_host_id or None

        fork_track_id = self.normalize_fork_track_id(
            str(fork.get("fork_track_id") or DEFAULT_FORK_TRACK_ID)
        )
        collision = self.store.get_operator_fork_for_source(
            logical_operator_agent_id=logical_operator_id,
            source_caller_agent_id=source_caller_agent_id,
            source_codex_session_id=new_session_id,
            fork_track_id=fork_track_id,
        )
        if (
            collision is not None
            and collision["operator_fork_id"] != operator_fork_id
        ):
            raise ValueError("current source session already has this fork track")

        previous_sessions = fork_metadata.get("previous_source_codex_session_ids")
        if not isinstance(previous_sessions, list):
            previous_sessions = []
        previous_session_values = [
            str(item)
            for item in previous_sessions
            if isinstance(item, str) and item.strip()
        ]
        if old_session_id not in previous_session_values:
            previous_session_values.append(old_session_id)
        rebind_metadata: dict[str, Any] = {
            **(metadata or {}),
            "agent_type": OPERATOR_AGENT_TYPE,
            "operator_role": "fork",
            "logical_operator_id": logical_operator_id,
            "source_caller_agent_id": source_caller_agent_id,
            "source_codex_session_id": new_session_id,
            "fork_track_id": fork_track_id,
            "fork_purpose": str(fork.get("fork_purpose") or DEFAULT_FORK_PURPOSE),
            "access_mode": str(fork.get("access_mode") or DEFAULT_FORK_ACCESS_MODE),
            "source_cwd": resolved_source_cwd or "",
            "previous_source_codex_session_ids": previous_session_values,
            "rebound_from_source_codex_session_id": old_session_id,
            "source_session_rebound_at": now_ts(),
        }
        if resolved_host_id:
            rebind_metadata["codex_host_id"] = resolved_host_id
        try:
            updated = self.store.update_operator_fork_source_session(
                operator_fork_id,
                old_source_codex_session_id=old_session_id,
                new_source_codex_session_id=new_session_id,
                source_cwd=resolved_source_cwd,
                codex_host_id=resolved_host_id,
                metadata=rebind_metadata,
                touch=True,
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError(
                "current source session already has this fork track"
            ) from exc
        if updated is None:
            raise RuntimeError("operator fork source session rebind failed")

        fork_agent_id = str(updated.get("fork_agent_id") or "")
        existing_agent = self.store.get_agent(fork_agent_id)
        if existing_agent is not None:
            existing_metadata = (
                existing_agent.get("metadata")
                if isinstance(existing_agent.get("metadata"), dict)
                else {}
            )
            self.store.register_agent(
                AgentRegisterRequest(
                    agent_id=fork_agent_id,
                    project=str(
                        existing_agent.get("project")
                        or operator.get("project")
                        or "agent-pbx-operator"
                    ),
                    name=str(existing_agent.get("name") or fork_agent_id),
                    agent_type=OPERATOR_AGENT_TYPE,
                    metadata={**existing_metadata, **rebind_metadata},
                    pbx_active=bool(existing_agent.get("pbx_active", True)),
                )
            )

        self.store.append_event(
            "operator_fork_source_session_rebound",
            {
                "operator_fork_id": operator_fork_id,
                "logical_operator_agent_id": logical_operator_id,
                "source_caller_agent_id": source_caller_agent_id,
                "fork_agent_id": fork_agent_id,
                "fork_track_id": fork_track_id,
                "old_source_codex_session_id": old_session_id,
                "new_source_codex_session_id": new_session_id,
                "reason": str(reason or "").strip(),
            },
            operator_fork_id,
        )
        return updated

    def ensure_fork(
        self,
        *,
        operator_agent_id: str,
        source_caller_agent_id: str,
        fork_agent_id: str | None = None,
        fork_track_id: str | None = None,
        fork_purpose: str | None = None,
        access_mode: str | None = None,
        source_cwd: str | None = None,
        work_root: str | None = None,
        campaign_id: str | None = None,
        tmux_pane_id: str | None = None,
        fork_codex_session_id: str | None = None,
        clear_fork_codex_session_id: bool = False,
        status: str | None = None,
        summary: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if clear_fork_codex_session_id and str(fork_codex_session_id or "").strip():
            raise ValueError(
                "clear_fork_codex_session_id cannot be combined with "
                "fork_codex_session_id"
            )
        requested_metadata = dict(metadata or {})
        if clear_fork_codex_session_id:
            for key in FORK_RESUME_IDENTITY_METADATA_KEYS:
                requested_metadata.pop(key, None)
        operator = self._require_operator(operator_agent_id)
        caller = self._require_caller(source_caller_agent_id)
        logical_operator_id = self._logical_operator_agent_id(operator)
        caller_metadata = caller.get("metadata") if isinstance(caller.get("metadata"), dict) else {}
        source_session_id = str(caller_metadata.get("codex_session_id") or "").strip()
        caller_cwd = str(caller_metadata.get("cwd") or "").strip()
        resolved_source_cwd = str(source_cwd or caller_cwd).strip()
        resolved_work_root = str(work_root or resolved_source_cwd).strip()
        resolved_cwd = resolved_work_root or resolved_source_cwd or str(caller.get("project") or "")
        resolved_track_id = self.normalize_fork_track_id(fork_track_id)
        resolved_purpose = self.normalize_fork_label(
            fork_purpose,
            default=(
                DEFAULT_FORK_PURPOSE
                if resolved_track_id == DEFAULT_FORK_TRACK_ID
                else REVIEW_FORK_PURPOSE
            ),
        )
        resolved_access_mode = self.normalize_fork_label(
            access_mode,
            default=(
                DEFAULT_FORK_ACCESS_MODE
                if resolved_purpose == DEFAULT_FORK_PURPOSE
                else REVIEW_FORK_ACCESS_MODE
            ),
        )
        source_codex_home = str(caller_metadata.get("codex_home") or "").strip() or None
        source_host_id = str(caller_metadata.get("codex_host_id") or "").strip() or None
        local_host_id = self.local_codex_host_id()
        blocked_reason = self._fork_blocked_reason(
            source_session_id=source_session_id,
            source_cwd=resolved_source_cwd,
            source_host_id=source_host_id,
            local_host_id=local_host_id,
        )
        if source_session_id:
            existing = self.store.get_operator_fork_for_source(
                logical_operator_agent_id=logical_operator_id,
                source_caller_agent_id=source_caller_agent_id,
                source_codex_session_id=source_session_id,
                fork_track_id=resolved_track_id,
            )
            if existing is not None:
                resolved_fork_agent_id = fork_agent_id or str(existing["fork_agent_id"])
                ready_status = str(status or "").strip().lower() in FORK_READY_STATUSES
                launching = bool(tmux_pane_id or fork_codex_session_id or ready_status)
                existing_metadata = (
                    existing.get("metadata") if isinstance(existing.get("metadata"), dict) else {}
                )
                existing_metadata = dict(existing_metadata)
                if clear_fork_codex_session_id:
                    for key in FORK_RESUME_IDENTITY_METADATA_KEYS:
                        existing_metadata.pop(key, None)
                fork_metadata = {
                    **existing_metadata,
                    "agent_type": OPERATOR_AGENT_TYPE,
                    "operator_role": "fork",
                    "logical_operator_id": logical_operator_id,
                    "source_caller_agent_id": source_caller_agent_id,
                    "source_codex_session_id": source_session_id,
                    "fork_track_id": resolved_track_id,
                    "fork_purpose": resolved_purpose,
                    "access_mode": resolved_access_mode,
                    "source_cwd": resolved_source_cwd,
                    "work_root": resolved_work_root,
                    "cwd": resolved_cwd,
                }
                if tmux_pane_id:
                    fork_metadata["tmux_pane_id"] = tmux_pane_id
                if fork_codex_session_id:
                    fork_metadata["fork_codex_session_id"] = fork_codex_session_id
                merged_metadata = {**fork_metadata, **requested_metadata}
                merged_metadata.update(
                    {
                        "agent_type": OPERATOR_AGENT_TYPE,
                        "operator_role": "fork",
                        "logical_operator_id": logical_operator_id,
                        "source_caller_agent_id": source_caller_agent_id,
                        "source_codex_session_id": source_session_id,
                        "fork_track_id": resolved_track_id,
                        "fork_purpose": resolved_purpose,
                        "access_mode": resolved_access_mode,
                        "source_cwd": resolved_source_cwd,
                        "work_root": resolved_work_root,
                        "cwd": resolved_cwd,
                    }
                )
                if tmux_pane_id:
                    merged_metadata["tmux_pane_id"] = tmux_pane_id
                if fork_codex_session_id:
                    merged_metadata["fork_codex_session_id"] = fork_codex_session_id
                if clear_fork_codex_session_id:
                    for key in FORK_RESUME_IDENTITY_METADATA_KEYS:
                        fork_metadata.pop(key, None)
                        merged_metadata.pop(key, None)
                if launching and not blocked_reason:
                    fork_metadata["operator_fork_pending"] = False
                    merged_metadata["operator_fork_pending"] = False
                    fork_agent = self.store.get_agent(resolved_fork_agent_id) or {}
                    self.store.register_agent(
                        AgentRegisterRequest(
                            agent_id=resolved_fork_agent_id,
                            project=str(
                                fork_agent.get("project")
                                or operator.get("project")
                                or "agent-pbx-operator"
                            ),
                            name=(
                                str(fork_agent["name"])
                                if fork_agent.get("name")
                                else resolved_fork_agent_id
                            ),
                            agent_type=OPERATOR_AGENT_TYPE,
                            metadata=merged_metadata,
                            pbx_active=True,
                        )
                    )
                updated = self.store.update_operator_fork(
                    existing["operator_fork_id"],
                    fork_agent_id=resolved_fork_agent_id,
                    campaign_id=campaign_id,
                    tmux_pane_id=tmux_pane_id,
                    fork_codex_session_id=fork_codex_session_id,
                    clear_fork_codex_session_id=clear_fork_codex_session_id,
                    status=status,
                    summary=summary,
                    cwd=resolved_cwd,
                    fork_purpose=resolved_purpose,
                    access_mode=resolved_access_mode,
                    source_cwd=resolved_source_cwd,
                    work_root=resolved_work_root,
                    metadata=merged_metadata,
                    touch=True,
                    complete=False if launching and not blocked_reason else None,
                ) or existing
                if launching and not blocked_reason:
                    updated_metadata = dict(merged_metadata)
                    for key in (
                        "cwd",
                        "source_cwd",
                        "work_root",
                        "fork_codex_session_id",
                        "tmux_pane_id",
                    ):
                        value = str(updated.get(key) or "").strip()
                        if value:
                            updated_metadata[key] = value
                    fork_agent = self.store.get_agent(resolved_fork_agent_id) or {}
                    self.store.register_agent(
                        AgentRegisterRequest(
                            agent_id=resolved_fork_agent_id,
                            project=str(
                                fork_agent.get("project")
                                or operator.get("project")
                                or "agent-pbx-operator"
                            ),
                            name=(
                                str(fork_agent["name"])
                                if fork_agent.get("name")
                                else resolved_fork_agent_id
                            ),
                            agent_type=OPERATOR_AGENT_TYPE,
                            metadata=updated_metadata,
                            pbx_active=True,
                        )
                    )
                    self.store.append_event(
                        "operator_fork_ensured",
                        {
                            "operator_fork_id": updated["operator_fork_id"],
                            "logical_operator_agent_id": logical_operator_id,
                            "source_caller_agent_id": source_caller_agent_id,
                            "fork_agent_id": resolved_fork_agent_id,
                            "fork_track_id": resolved_track_id,
                        },
                        updated["operator_fork_id"],
                    )
                return updated
        if not blocked_reason and not tmux_pane_id and fork_agent_id is None:
            blocked_reason = FORK_LAUNCH_REQUIRED_REASON
        unlaunchable_block = (
            bool(blocked_reason) and blocked_reason != FORK_LAUNCH_REQUIRED_REASON
        )
        resolved_session_id = source_session_id or "missing"
        resolved_fork_agent_id = fork_agent_id or self.default_fork_agent_id(
            logical_operator_id,
            source_caller_agent_id,
            resolved_session_id,
            fork_track_id=resolved_track_id,
        )
        fork_metadata = {
            "agent_type": OPERATOR_AGENT_TYPE,
            "operator_role": "fork",
            "logical_operator_id": logical_operator_id,
            "source_caller_agent_id": source_caller_agent_id,
            "source_codex_session_id": source_session_id,
            "fork_track_id": resolved_track_id,
            "fork_purpose": resolved_purpose,
            "access_mode": resolved_access_mode,
            "source_cwd": resolved_source_cwd,
            "work_root": resolved_work_root,
            "cwd": resolved_cwd,
            "operator_fork_pending": bool(blocked_reason),
        }
        if tmux_pane_id:
            fork_metadata["tmux_pane_id"] = tmux_pane_id
        if fork_codex_session_id:
            fork_metadata["fork_codex_session_id"] = fork_codex_session_id
        if blocked_reason:
            fork_metadata["operator_fork_blocked_reason"] = blocked_reason
        if unlaunchable_block:
            fork_metadata["operator_fork_launchable"] = False
        fork_metadata.update(requested_metadata)
        fork_metadata.update(
            {
                "agent_type": OPERATOR_AGENT_TYPE,
                "operator_role": "fork",
                "logical_operator_id": logical_operator_id,
                "source_caller_agent_id": source_caller_agent_id,
                "source_codex_session_id": source_session_id,
                "fork_track_id": resolved_track_id,
                "fork_purpose": resolved_purpose,
                "access_mode": resolved_access_mode,
                "source_cwd": resolved_source_cwd,
                "work_root": resolved_work_root,
                "cwd": resolved_cwd,
            }
        )
        if tmux_pane_id:
            fork_metadata["tmux_pane_id"] = tmux_pane_id
        if fork_codex_session_id:
            fork_metadata["fork_codex_session_id"] = fork_codex_session_id
        if clear_fork_codex_session_id:
            for key in FORK_RESUME_IDENTITY_METADATA_KEYS:
                fork_metadata.pop(key, None)
        self.store.register_agent(
            AgentRegisterRequest(
                agent_id=resolved_fork_agent_id,
                project=str(operator.get("project") or "agent-pbx-operator"),
                name=resolved_fork_agent_id,
                agent_type=OPERATOR_AGENT_TYPE,
                metadata=fork_metadata,
                pbx_active=not bool(blocked_reason),
            )
        )
        if unlaunchable_block:
            self.store.dismiss_agent(resolved_fork_agent_id)
        resolved_status = (
            "blocked"
            if unlaunchable_block
            else status or ("blocked" if blocked_reason else "starting")
        )
        resolved_summary = blocked_reason if unlaunchable_block else summary or blocked_reason
        fork = self.store.create_operator_fork(
            logical_operator_agent_id=logical_operator_id,
            fork_agent_id=resolved_fork_agent_id,
            source_caller_agent_id=source_caller_agent_id,
            source_codex_session_id=resolved_session_id,
            fork_codex_session_id=fork_codex_session_id,
            campaign_id=campaign_id,
            cwd=resolved_cwd,
            fork_track_id=resolved_track_id,
            fork_purpose=resolved_purpose,
            access_mode=resolved_access_mode,
            source_cwd=resolved_source_cwd,
            work_root=resolved_work_root,
            codex_home=source_codex_home,
            codex_host_id=source_host_id or local_host_id,
            tmux_pane_id=tmux_pane_id,
            status=resolved_status,
            summary=resolved_summary,
            metadata={
                **fork_metadata,
                "source_caller_project": caller.get("project"),
                "local_codex_host_id": local_host_id,
            },
        )
        if blocked_reason:
            self.store.append_event(
                "operator_fork_blocked",
                {
                    "operator_fork_id": fork["operator_fork_id"],
                    "logical_operator_agent_id": logical_operator_id,
                    "source_caller_agent_id": source_caller_agent_id,
                    "fork_track_id": resolved_track_id,
                    "reason": blocked_reason,
                },
                fork["operator_fork_id"],
            )
        else:
            self.store.append_event(
                "operator_fork_ensured",
                {
                    "operator_fork_id": fork["operator_fork_id"],
                    "logical_operator_agent_id": logical_operator_id,
                    "source_caller_agent_id": source_caller_agent_id,
                    "fork_agent_id": resolved_fork_agent_id,
                    "fork_track_id": resolved_track_id,
                },
                fork["operator_fork_id"],
            )
        return fork

    def link_forks(
        self,
        *,
        from_fork_id: str,
        to_fork_id: str,
        edge_type: str,
        summary: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if self.store.get_operator_fork(from_fork_id) is None:
            raise ValueError("from_fork_id not found")
        if self.store.get_operator_fork(to_fork_id) is None:
            raise ValueError("to_fork_id not found")
        return self.store.create_operator_fork_edge(
            from_fork_id=from_fork_id,
            to_fork_id=to_fork_id,
            edge_type=edge_type,
            summary=summary,
            metadata=metadata or {},
        )

    def create_knowledge_link(
        self,
        *,
        operator_agent_id: str,
        source_agent_id: str,
        target_agent_id: str,
        link_type: str = "domain_context",
        status: str = "active",
        source_operator_fork_id: str | None = None,
        summary: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        operator = self._require_operator(operator_agent_id)
        logical_operator_id = self._logical_operator_agent_id(operator)
        self._require_agent(source_agent_id)
        self._require_agent(target_agent_id)
        normalized_type = self._normalize_knowledge_link_type(link_type)
        normalized_status = self._normalize_knowledge_link_status(status)
        fork_id = self._validated_knowledge_source_fork_id(
            logical_operator_id=logical_operator_id,
            source_agent_id=source_agent_id,
            source_operator_fork_id=source_operator_fork_id,
        )
        link = self.store.create_operator_knowledge_link(
            logical_operator_agent_id=logical_operator_id,
            operator_agent_id=operator_agent_id,
            source_agent_id=source_agent_id,
            target_agent_id=target_agent_id,
            source_operator_fork_id=fork_id,
            link_type=normalized_type,
            status=normalized_status,
            summary=summary,
            metadata=metadata or {},
        )
        self.store.append_event(
            "operator_knowledge_link_created",
            {
                "link_id": link["link_id"],
                "operator_agent_id": operator_agent_id,
                "logical_operator_agent_id": logical_operator_id,
                "source_agent_id": source_agent_id,
                "target_agent_id": target_agent_id,
                "source_operator_fork_id": fork_id,
                "link_type": normalized_type,
                "status": normalized_status,
            },
            link["link_id"],
        )
        return link

    def propose_knowledge_handoff(
        self,
        *,
        operator_agent_id: str,
        source_agent_id: str,
        target_agent_id: str,
        message: str,
        link_type: str = "domain_context",
        source_operator_fork_id: str | None = None,
        summary: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        link = self.create_knowledge_link(
            operator_agent_id=operator_agent_id,
            source_agent_id=source_agent_id,
            target_agent_id=target_agent_id,
            source_operator_fork_id=source_operator_fork_id,
            link_type=link_type,
            status="proposed",
            summary=summary or "Knowledge handoff proposed",
            metadata={**(metadata or {}), "requires_operator_delivery": True},
        )
        turn = self.store.create_operator_knowledge_turn(
            link_id=link["link_id"],
            sender_agent_id=source_agent_id,
            recipient_agent_id=target_agent_id,
            turn_type="handoff",
            message=self._knowledge_turn_message(
                link=link,
                message=message,
                turn_type="handoff",
            ),
            delivery_status="pending_approval",
            metadata={
                **(metadata or {}),
                "proposed_by_operator_agent_id": operator_agent_id,
                "requires_operator_delivery": True,
            },
        )
        self.store.append_event(
            "operator_knowledge_handoff_proposed",
            {
                "link_id": link["link_id"],
                "turn_id": turn["turn_id"],
                "operator_agent_id": operator_agent_id,
                "source_agent_id": source_agent_id,
                "target_agent_id": target_agent_id,
                "source_operator_fork_id": link.get("source_operator_fork_id"),
            },
            link["link_id"],
        )
        handoff = self.create_handoff(
            operator_agent_id=operator_agent_id,
            source_agent_id=source_agent_id,
            target_operator_agent_id=target_agent_id,
            message=message,
            objective=str((metadata or {}).get("objective") or summary or message).strip(),
            source_operator_fork_id=link.get("source_operator_fork_id"),
            target_caller_agent_id=str(
                (metadata or {}).get("target_caller_agent_id") or ""
            ).strip()
            or None,
            target_operator_fork_id=str(
                (metadata or {}).get("target_operator_fork_id") or ""
            ).strip()
            or None,
            knowledge_link_id=link["link_id"],
            knowledge_turn_id=turn["turn_id"],
            allowed_mutation_scope=(
                str((metadata or {}).get("allowed_mutation_scope") or "").strip()
                or None
            ),
            required_artifacts=(
                (metadata or {}).get("required_artifacts")
                if isinstance((metadata or {}).get("required_artifacts"), list)
                else []
            ),
            artifact_bundle=(
                (metadata or {}).get("artifact_bundle")
                if isinstance((metadata or {}).get("artifact_bundle"), list)
                else []
            ),
            expires_at=self._float_or_none((metadata or {}).get("expires_at")),
            needs_ack=bool((metadata or {}).get("needs_ack", True)),
            summary=summary or "Knowledge handoff proposed",
            metadata={**(metadata or {}), "created_from_knowledge_proposal": True},
        )
        refreshed = self.store.get_operator_knowledge_link(link["link_id"]) or link
        return {"link": refreshed, "turn": turn, "handoff": handoff}

    def list_knowledge_links(
        self,
        *,
        operator_agent_id: str | None = None,
        source_agent_id: str | None = None,
        target_agent_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        logical_operator_id = None
        if operator_agent_id:
            logical_operator_id = self._logical_operator_agent_id(
                self._require_operator(operator_agent_id)
            )
        return self.store.list_operator_knowledge_links(
            logical_operator_agent_id=logical_operator_id,
            source_agent_id=source_agent_id,
            target_agent_id=target_agent_id,
            status=status,
            limit=limit,
        )

    def knowledge_context(
        self,
        *,
        link_id: str,
        operator_agent_id: str | None = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        link = self._require_knowledge_link(link_id)
        if operator_agent_id:
            operator = self._require_operator(operator_agent_id)
            logical_operator_id = self._logical_operator_agent_id(operator)
            if str(link.get("logical_operator_agent_id") or "") != logical_operator_id:
                raise ValueError("knowledge link belongs to a different operator")
        turns = self.store.list_operator_knowledge_turns(
            link_id=link_id,
            limit=limit,
        )
        return {"link": link, "turns": turns}

    def send_knowledge_turn(
        self,
        *,
        operator_agent_id: str,
        link_id: str,
        sender_agent_id: str,
        recipient_agent_id: str,
        message: str,
        turn_type: str = "note",
        delivery: str = "auto",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        operator = self._require_operator(operator_agent_id)
        logical_operator_id = self._logical_operator_agent_id(operator)
        link = self._require_knowledge_link_for_operator(link_id, logical_operator_id)
        if str(link.get("status") or "") in KNOWLEDGE_TERMINAL_STATUSES:
            raise ValueError("knowledge link is closed")
        self._require_agent(sender_agent_id)
        self._require_agent(recipient_agent_id)
        self._validate_knowledge_participant(link, sender_agent_id)
        self._validate_knowledge_participant(link, recipient_agent_id)
        normalized_type = self._normalize_knowledge_turn_type(turn_type)
        if str(link.get("status") or "") == "proposed":
            link = self.store.update_operator_knowledge_link(link_id, status="active") or link
        turn = self.store.create_operator_knowledge_turn(
            link_id=link_id,
            sender_agent_id=sender_agent_id,
            recipient_agent_id=recipient_agent_id,
            turn_type=normalized_type,
            message=self._knowledge_turn_message(
                link=link,
                message=message,
                turn_type=normalized_type,
            ),
            delivery_status="recorded",
            metadata=metadata or {},
        )
        delivered = self._deliver_knowledge_turn(
            turn,
            operator_agent_id=operator_agent_id,
            link=link,
            delivery=delivery,
            metadata=metadata or {},
        )
        refreshed_link = self.store.get_operator_knowledge_link(link_id) or link
        return {
            "link": refreshed_link,
            "turn": delivered["turn"],
            "command": delivered.get("command"),
        }

    def approve_knowledge_turn(
        self,
        *,
        operator_agent_id: str,
        link_id: str,
        turn_id: str,
        delivery: str = "auto",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        operator = self._require_operator(operator_agent_id)
        logical_operator_id = self._logical_operator_agent_id(operator)
        link = self._require_knowledge_link_for_operator(link_id, logical_operator_id)
        if str(link.get("status") or "") in KNOWLEDGE_TERMINAL_STATUSES:
            raise ValueError("knowledge link is closed")
        turn = self.store.get_operator_knowledge_turn(turn_id)
        if turn is None or str(turn.get("link_id") or "") != link_id:
            raise ValueError("knowledge turn not found for link")
        if str(turn.get("delivery_status") or "") != "pending_approval":
            raise ValueError("knowledge turn is not pending approval")
        link = self.store.update_operator_knowledge_link(link_id, status="active") or link
        delivered = self._deliver_knowledge_turn(
            turn,
            operator_agent_id=operator_agent_id,
            link=link,
            delivery=delivery,
            metadata={
                **(metadata or {}),
                "approved_by_operator_agent_id": operator_agent_id,
            },
        )
        refreshed_link = self.store.get_operator_knowledge_link(link_id) or link
        return {
            "link": refreshed_link,
            "turn": delivered["turn"],
            "command": delivered.get("command"),
        }

    def close_knowledge_link(
        self,
        *,
        operator_agent_id: str,
        link_id: str,
        status: str = "closed",
        summary: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        operator = self._require_operator(operator_agent_id)
        logical_operator_id = self._logical_operator_agent_id(operator)
        self._require_knowledge_link_for_operator(link_id, logical_operator_id)
        normalized_status = self._normalize_knowledge_link_status(status)
        if normalized_status not in KNOWLEDGE_TERMINAL_STATUSES:
            raise ValueError("knowledge link close status must be closed, canceled, or cancelled")
        link = self.store.update_operator_knowledge_link(
            link_id,
            status=normalized_status,
            summary=summary,
            metadata=metadata or {},
        )
        if link is None:
            raise RuntimeError("knowledge link close failed")
        self.store.append_event(
            "operator_knowledge_link_closed",
            {
                "link_id": link_id,
                "operator_agent_id": operator_agent_id,
                "logical_operator_agent_id": logical_operator_id,
                "status": normalized_status,
                "summary": summary,
            },
            link_id,
        )
        return link

    def propose_kb_entry(
        self,
        *,
        operator_agent_id: str,
        title: str,
        summary: str,
        body: str,
        scope: str = "project",
        project: str | None = None,
        repo_root: str | None = None,
        git_remote: str | None = None,
        branch: str | None = None,
        tags: list[str] | None = None,
        source_knowledge_link_id: str | None = None,
        source_handoff_id: str | None = None,
        source_turn_ids: list[str] | None = None,
        stale_after: float | None = None,
        expires_at: float | None = None,
        metadata: dict[str, Any] | None = None,
        sources: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        operator = self._require_operator(operator_agent_id)
        logical_operator_id = self._logical_operator_agent_id(operator)
        metadata_payload = metadata or {}
        normalized_turn_ids = self._require_operator_kb_source_context(
            logical_operator_id=logical_operator_id,
            source_knowledge_link_id=source_knowledge_link_id,
            source_handoff_id=source_handoff_id,
            source_turn_ids=source_turn_ids or [],
        )
        seed_sources: list[dict[str, Any]] = []
        seed_run_id = str(metadata_payload.get("seed_run_id") or "").strip()
        if seed_run_id:
            seed_run = self._require_operator_kb_seed_run_usable(
                seed_run_id,
                logical_operator_id,
                operator_agent_id,
            )
            seed_sources.append(
                {
                    "source_type": "kb_seed_run",
                    "source_id": seed_run_id,
                    "metadata": {
                        "seed_type": seed_run.get("seed_type"),
                        "seed_sync_key": metadata_payload.get("seed_sync_key"),
                    },
                }
            )
        redaction_status = self._operator_kb_redaction_status(
            title=title,
            summary=summary,
            body=body,
            metadata=metadata_payload,
        )
        entry = self.store.create_operator_kb_entry(
            scope=scope,
            project=project,
            repo_root=repo_root,
            git_remote=git_remote,
            branch=branch,
            title=title,
            summary=summary,
            body=body,
            tags=tags or [],
            status="proposed",
            redaction_status=redaction_status,
            created_by_operator_agent_id=logical_operator_id,
            created_by_agent_id=operator_agent_id,
            source_knowledge_link_id=source_knowledge_link_id,
            source_handoff_id=source_handoff_id,
            source_turn_ids=normalized_turn_ids,
            stale_after=stale_after,
            expires_at=expires_at,
            metadata={
                **metadata_payload,
                "proposed_by_operator_agent_id": operator_agent_id,
            },
            sources=[*seed_sources, *(sources or [])],
        )
        self._record_kb_event(
            "operator_kb_proposed",
            entry,
            operator_agent_id=operator_agent_id,
            summary=summary,
        )
        return entry

    def propose_kb_from_link(
        self,
        *,
        operator_agent_id: str,
        link_id: str,
        title: str,
        summary: str | None = None,
        scope: str = "project",
        project: str | None = None,
        repo_root: str | None = None,
        git_remote: str | None = None,
        branch: str | None = None,
        tags: list[str] | None = None,
        include_turn_ids: list[str] | None = None,
        stale_after: float | None = None,
        expires_at: float | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        operator = self._require_operator(operator_agent_id)
        logical_operator_id = self._logical_operator_agent_id(operator)
        link = self._require_knowledge_link_visible_to_operator(
            link_id,
            logical_operator_id,
        )
        turns = self.store.list_operator_knowledge_turns(link_id=link_id, limit=500)
        requested_turn_ids = {
            str(turn_id or "").strip()
            for turn_id in (include_turn_ids or [])
            if str(turn_id or "").strip()
        }
        if requested_turn_ids:
            available_turn_ids = {str(turn.get("turn_id") or "") for turn in turns}
            missing_turn_ids = sorted(requested_turn_ids - available_turn_ids)
            if missing_turn_ids:
                raise ValueError(
                    "knowledge turn not found for link: "
                    + ", ".join(missing_turn_ids)
                )
            turns = [
                turn
                for turn in turns
                if str(turn.get("turn_id") or "") in requested_turn_ids
            ]
        source_agent = self.store.get_agent(str(link.get("source_agent_id") or ""))
        default_project = (
            str(source_agent.get("project") or "").strip()
            if source_agent is not None
            else ""
        )
        return self.propose_kb_entry(
            operator_agent_id=operator_agent_id,
            scope=scope,
            project=project or default_project or None,
            repo_root=repo_root,
            git_remote=git_remote,
            branch=branch,
            title=title,
            summary=summary or str(link.get("summary") or title),
            body=self._operator_kb_body_from_link(link, turns),
            tags=tags or [],
            source_knowledge_link_id=link_id,
            source_turn_ids=[
                str(turn.get("turn_id") or "")
                for turn in turns
                if str(turn.get("turn_id") or "").strip()
            ],
            stale_after=stale_after,
            expires_at=expires_at,
            metadata={
                **(metadata or {}),
                "created_from_knowledge_link": True,
            },
        )

    def search_kb_entries(
        self,
        *,
        operator_agent_id: str,
        query: str | None = None,
        scope: str | None = None,
        project: str | None = None,
        repo_root: str | None = None,
        status: str | None = "active",
        tags: list[str] | None = None,
        include_expired: bool = False,
        semantic: bool = False,
        limit: int = 50,
        record_query: bool = False,
        query_source: str = "search",
        target_operator_agent_id: str | None = None,
        query_metadata: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        operator = self._require_operator(operator_agent_id)
        logical_operator_id = self._logical_operator_agent_id(operator)
        target_logical_operator_id = None
        if target_operator_agent_id:
            target_operator = self._require_operator(target_operator_agent_id)
            target_logical_operator_id = self._logical_operator_agent_id(target_operator)
        normalized_status = (
            self._normalize_operator_kb_status(status)
            if status is not None
            else None
        )
        entries = self.store.search_operator_kb_entries(
            query=query,
            scope=scope,
            project=project,
            repo_root=repo_root,
            status=normalized_status,
            tags=tags or [],
            include_expired=include_expired,
            semantic=semantic,
            limit=limit,
        )
        visible_entries = [
            entry
            for entry in entries
            if self._operator_can_read_kb_entry(entry, logical_operator_id)
        ]
        if record_query and str(query or "").strip():
            visible_entries, _query_record = self._attach_kb_query_record(
                operator_agent_id=operator_agent_id,
                logical_operator_id=logical_operator_id,
                target_operator_agent_id=target_logical_operator_id,
                query=str(query or "").strip(),
                scope=scope,
                project=project,
                repo_root=repo_root,
                tags=tags or [],
                include_expired=include_expired,
                include_proposed=normalized_status is None,
                semantic=semantic,
                retrieval_mode="hybrid" if semantic else "keyword",
                source=query_source,
                limit=limit,
                entries=visible_entries,
                metadata=query_metadata or {},
            )
        return visible_entries

    def kb_context_for_request(
        self,
        *,
        operator_agent_id: str,
        query: str,
        target_operator_agent_id: str | None = None,
        scope: str | None = None,
        project: str | None = None,
        repo_root: str | None = None,
        tags: list[str] | None = None,
        include_expired: bool = False,
        include_proposed: bool = False,
        semantic: bool = True,
        limit: int = 5,
    ) -> dict[str, Any]:
        operator = self._require_operator(operator_agent_id)
        logical_operator_id = self._logical_operator_agent_id(operator)
        target_logical_operator_id = None
        if target_operator_agent_id:
            target_operator = self._require_operator(target_operator_agent_id)
            target_logical_operator_id = self._logical_operator_agent_id(target_operator)
        normalized_query = str(query or "").strip()
        if not normalized_query:
            raise ValueError("KB context query is required")
        defaults = self._operator_kb_seed_defaults(operator)
        resolved_project = project if project is not None else defaults.get("project")
        resolved_repo_root = repo_root if repo_root is not None else None
        status = None if include_proposed else "active"
        entries = self.search_kb_entries(
            operator_agent_id=operator_agent_id,
            query=normalized_query,
            scope=scope,
            project=resolved_project,
            repo_root=resolved_repo_root,
            status=status,
            tags=tags or [],
            include_expired=include_expired,
            semantic=semantic,
            limit=limit,
        )
        if include_proposed:
            entries = [
                entry
                for entry in entries
                if str(entry.get("status") or "") == "active"
                or str(entry.get("created_by_operator_agent_id") or "")
                == logical_operator_id
            ]
        entries, query_record = self._attach_kb_query_record(
            operator_agent_id=operator_agent_id,
            logical_operator_id=logical_operator_id,
            target_operator_agent_id=target_logical_operator_id,
            query=normalized_query,
            scope=scope,
            project=resolved_project,
            repo_root=resolved_repo_root,
            tags=tags or [],
            include_expired=include_expired,
            include_proposed=include_proposed,
            semantic=semantic,
            retrieval_mode="hybrid" if semantic else "keyword",
            source="context",
            limit=limit,
            entries=entries,
            metadata={"requested_by": "kb_context_for_request"},
        )
        semantic_match_count = 0
        for entry in entries:
            metadata = entry.get("metadata") if isinstance(entry, dict) else {}
            retrieval = (
                metadata.get("retrieval")
                if isinstance(metadata, dict)
                else None
            )
            sources = (
                retrieval.get("sources")
                if isinstance(retrieval, dict)
                else []
            )
            if isinstance(sources, list) and "semantic" in sources:
                semantic_match_count += 1
        return {
            "operator_agent_id": operator_agent_id,
            "logical_operator_agent_id": logical_operator_id,
            "target_operator_agent_id": target_logical_operator_id,
            "query": normalized_query,
            "scope": scope,
            "project": resolved_project,
            "repo_root": resolved_repo_root,
            "tags": tags or [],
            "include_expired": include_expired,
            "include_proposed": include_proposed,
            "retrieval_mode": "hybrid" if semantic else "keyword",
            "semantic": semantic,
            "semantic_match_count": semantic_match_count,
            "query_id": query_record.get("query_id"),
            "satisfied_by_kb": bool(entries),
            "match_count": len(entries),
            "kb_entries": entries,
        }

    def _attach_kb_query_record(
        self,
        *,
        operator_agent_id: str,
        logical_operator_id: str,
        target_operator_agent_id: str | None,
        query: str,
        scope: str | None,
        project: str | None,
        repo_root: str | None,
        tags: list[str],
        include_expired: bool,
        include_proposed: bool,
        semantic: bool,
        retrieval_mode: str,
        source: str,
        limit: int,
        entries: list[dict[str, Any]],
        metadata: dict[str, Any],
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        query_record = self.store.create_operator_kb_query(
            logical_operator_agent_id=logical_operator_id,
            operator_agent_id=operator_agent_id,
            target_operator_agent_id=target_operator_agent_id,
            query=query,
            scope=scope,
            project=project,
            repo_root=repo_root,
            tags=tags,
            include_expired=include_expired,
            include_proposed=include_proposed,
            semantic=semantic,
            retrieval_mode=retrieval_mode,
            source=source,
            limit=limit,
            matches=entries,
            metadata=metadata,
        )
        matches = (
            query_record.get("matches")
            if isinstance(query_record.get("matches"), list)
            else []
        )
        match_by_kb = {
            str(match.get("kb_id") or ""): match
            for match in matches
            if isinstance(match, dict) and str(match.get("kb_id") or "").strip()
        }
        annotated: list[dict[str, Any]] = []
        for index, entry in enumerate(entries, start=1):
            copied = dict(entry)
            metadata_payload = (
                dict(copied.get("metadata"))
                if isinstance(copied.get("metadata"), dict)
                else {}
            )
            retrieval = (
                dict(metadata_payload.get("retrieval"))
                if isinstance(metadata_payload.get("retrieval"), dict)
                else {}
            )
            match = match_by_kb.get(str(copied.get("kb_id") or ""))
            retrieval.setdefault("mode", retrieval_mode if semantic else "keyword")
            retrieval.setdefault("sources", ["semantic"] if semantic else ["keyword"])
            retrieval.setdefault("keyword_rank", index)
            retrieval["query_id"] = query_record["query_id"]
            if match is not None:
                retrieval["match_id"] = match.get("match_id")
                retrieval["rank"] = match.get("rank")
            metadata_payload["retrieval"] = retrieval
            copied["metadata"] = metadata_payload
            annotated.append(copied)
        return annotated, query_record

    def list_kb_queries(
        self,
        *,
        operator_agent_id: str,
        misses: bool = False,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        operator = self._require_operator(operator_agent_id)
        logical_operator_id = self._logical_operator_agent_id(operator)
        return self.store.list_operator_kb_queries(
            logical_operator_agent_id=logical_operator_id,
            misses=misses,
            limit=limit,
        )

    def get_kb_query(
        self,
        *,
        operator_agent_id: str,
        query_id: str,
    ) -> dict[str, Any]:
        operator = self._require_operator(operator_agent_id)
        logical_operator_id = self._logical_operator_agent_id(operator)
        query = self.store.get_operator_kb_query(query_id)
        if query is None:
            raise ValueError("KB query not found")
        if str(query.get("logical_operator_agent_id") or "") != logical_operator_id:
            raise ValueError("KB query belongs to a different operator")
        return query

    def create_kb_feedback(
        self,
        *,
        operator_agent_id: str,
        feedback: str,
        query_id: str | None = None,
        match_id: str | None = None,
        kb_id: str | None = None,
        summary: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        operator = self._require_operator(operator_agent_id)
        logical_operator_id = self._logical_operator_agent_id(operator)
        if kb_id:
            entry = self._require_operator_kb_entry(kb_id)
            if not self._operator_can_read_kb_entry(entry, logical_operator_id):
                raise ValueError("KB entry belongs to a different operator")
        return self.store.create_operator_kb_feedback(
            logical_operator_agent_id=logical_operator_id,
            operator_agent_id=operator_agent_id,
            query_id=query_id,
            match_id=match_id,
            kb_id=kb_id,
            feedback=feedback,
            summary=summary,
            metadata=metadata or {},
        )

    def compile_kb_candidates_from_report(
        self,
        *,
        operator_agent_id: str,
        report_id: str | None = None,
        report: dict[str, Any] | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        operator = self._require_operator(operator_agent_id)
        logical_operator_id = self._logical_operator_agent_id(operator)
        selected_report = report
        if selected_report is None:
            if not report_id:
                raise ValueError("report_id is required")
            selected_report = self.store.get_report(report_id)
        if selected_report is None:
            raise ValueError("report not found")
        selected_report_id = str(selected_report.get("report_id") or "").strip()
        report_agent_id = str(selected_report.get("agent_id") or "").strip()
        if not self._agent_resolves_to_logical_operator(
            report_agent_id,
            logical_operator_id,
        ):
            raise ValueError("report belongs to a different operator")
        candidates = self._operator_kb_candidates_from_report(selected_report)
        safe_limit = min(max(int(limit), 1), 100)
        entries: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        defaults = self._operator_kb_seed_defaults(operator)
        for index, candidate in enumerate(candidates[:safe_limit]):
            if not isinstance(candidate, dict):
                skipped.append({"index": index, "reason": "candidate is not an object"})
                continue
            try:
                title = str(candidate.get("title") or "").strip()
                summary = str(candidate.get("summary") or "").strip()
                body = str(candidate.get("body") or candidate.get("content") or "").strip()
                if not title or not summary or not body:
                    raise ValueError("candidate requires title, summary, and body")
                candidate_metadata = (
                    candidate.get("metadata")
                    if isinstance(candidate.get("metadata"), dict)
                    else {}
                )
                content_hash = self._operator_kb_content_hash(
                    logical_operator_id=logical_operator_id,
                    title=title,
                    summary=summary,
                    body=body,
                )
                duplicate = self.store.find_operator_kb_entry_by_content_hash(
                    logical_operator_agent_id=logical_operator_id,
                    content_hash=content_hash,
                    statuses=["proposed", "active"],
                )
                if duplicate is not None:
                    skipped.append(
                        {
                            "index": index,
                            "reason": "duplicate_content_hash",
                            "kb_id": duplicate.get("kb_id"),
                        }
                    )
                    continue
                tags = candidate.get("tags") if isinstance(candidate.get("tags"), list) else []
                entry = self.propose_kb_entry(
                    operator_agent_id=operator_agent_id,
                    scope=str(candidate.get("scope") or "project"),
                    project=candidate.get("project", defaults.get("project")),
                    repo_root=candidate.get("repo_root", defaults.get("repo_root")),
                    git_remote=candidate.get("git_remote", defaults.get("git_remote")),
                    branch=candidate.get("branch", defaults.get("branch")),
                    title=title,
                    summary=summary,
                    body=body,
                    tags=tags,
                    stale_after=self._float_or_none(candidate.get("stale_after")),
                    expires_at=self._float_or_none(candidate.get("expires_at")),
                    metadata={
                        **candidate_metadata,
                        "compiled_from_report_id": selected_report_id,
                        "compiled_from_report_agent_id": report_agent_id,
                        "compile_source": "report_metadata",
                        "content_hash": content_hash,
                    },
                    sources=[
                        {
                            "source_type": "report",
                            "source_id": selected_report_id,
                            "metadata": {
                                "agent_id": report_agent_id,
                                "status": selected_report.get("status"),
                                "candidate_index": index,
                            },
                        }
                    ],
                )
            except Exception as exc:  # noqa: BLE001 - one bad candidate should not drop the report.
                skipped.append({"index": index, "reason": str(exc)})
                continue
            entries.append(entry)
        if len(candidates) > safe_limit:
            skipped.extend(
                {
                    "index": index,
                    "reason": "candidate limit exceeded",
                }
                for index in range(safe_limit, len(candidates))
            )
        self.store.append_event(
            "operator_kb_report_compiled",
            {
                "operator_agent_id": operator_agent_id,
                "logical_operator_agent_id": logical_operator_id,
                "report_id": selected_report_id,
                "report_agent_id": report_agent_id,
                "proposed_count": len(entries),
                "skipped_count": len(skipped),
            },
            selected_report_id,
        )
        return {
            "operator_agent_id": operator_agent_id,
            "logical_operator_agent_id": logical_operator_id,
            "report_id": selected_report_id,
            "proposed_count": len(entries),
            "skipped_count": len(skipped),
            "entries": entries,
            "skipped": skipped,
        }

    def get_kb_entry(
        self,
        *,
        operator_agent_id: str,
        kb_id: str,
    ) -> dict[str, Any]:
        operator = self._require_operator(operator_agent_id)
        logical_operator_id = self._logical_operator_agent_id(operator)
        entry = self._require_operator_kb_entry(kb_id)
        if not self._operator_can_read_kb_entry(entry, logical_operator_id):
            raise ValueError("KB entry belongs to a different operator")
        return entry

    def update_kb_entry(
        self,
        *,
        operator_agent_id: str,
        kb_id: str,
        updates: dict[str, Any],
        redaction_status: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        operator = self._require_root_operator(operator_agent_id)
        logical_operator_id = self._logical_operator_agent_id(operator)
        entry = self._require_operator_kb_entry(kb_id)
        self._require_operator_kb_owner(entry, logical_operator_id)
        allowed_update_keys = {
            "scope",
            "project",
            "repo_root",
            "git_remote",
            "branch",
            "title",
            "summary",
            "body",
            "tags",
            "stale_after",
            "expires_at",
        }
        normalized_updates = {
            key: value
            for key, value in updates.items()
            if key in allowed_update_keys
        }
        if not normalized_updates and redaction_status is None and not metadata:
            raise ValueError("KB update has no fields to change")
        merged_metadata = {
            **(entry.get("metadata") if isinstance(entry.get("metadata"), dict) else {}),
            **(metadata or {}),
        }
        scanned_redaction = self._operator_kb_redaction_status(
            title=str(normalized_updates.get("title", entry.get("title") or "")),
            summary=str(
                normalized_updates.get("summary", entry.get("summary") or "")
            ),
            body=str(normalized_updates.get("body", entry.get("body") or "")),
            metadata=merged_metadata,
        )
        requested_redaction = (
            self._normalize_operator_kb_redaction_status(redaction_status)
            if redaction_status is not None
            else scanned_redaction
        )
        if scanned_redaction != "clean" and requested_redaction == "clean" and not bool(
            (metadata or {}).get("redaction_override")
        ):
            requested_redaction = "needs_review"
        if str(entry.get("status") or "") == "active" and requested_redaction != "clean":
            raise ValueError(
                "active KB updates must be clean or manually redacted before saving"
            )
        updated = self.store.update_operator_kb_entry(
            kb_id,
            updates=normalized_updates,
            redaction_status=requested_redaction,
            metadata={
                **(metadata or {}),
                "updated_by_operator_agent_id": operator_agent_id,
            },
            event_type="operator_kb_updated",
            operator_agent_id=operator_agent_id,
            event_summary="KB entry updated",
        )
        if updated is None:
            raise RuntimeError("KB entry update failed")
        self._record_kb_event(
            "operator_kb_updated",
            updated,
            operator_agent_id=operator_agent_id,
            summary="KB entry updated",
        )
        return updated

    def promote_kb_entry(
        self,
        *,
        operator_agent_id: str,
        kb_id: str,
        redaction_status: str = "clean",
        summary: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        operator = self._require_root_operator(operator_agent_id)
        logical_operator_id = self._logical_operator_agent_id(operator)
        entry = self._require_operator_kb_entry(kb_id)
        self._require_operator_kb_owner(entry, logical_operator_id)
        normalized_redaction = self._normalize_operator_kb_redaction_status(
            redaction_status
        )
        if normalized_redaction != "clean":
            raise ValueError("KB entry must have clean redaction status before promotion")
        scanned_redaction = self._operator_kb_redaction_status(
            title=str(entry.get("title") or ""),
            summary=summary or str(entry.get("summary") or ""),
            body=str(entry.get("body") or ""),
            metadata={
                **(entry.get("metadata") if isinstance(entry.get("metadata"), dict) else {}),
                **(metadata or {}),
            },
        )
        if scanned_redaction != "clean" and not bool(
            (metadata or {}).get("redaction_override")
        ):
            raise ValueError(
                "KB entry appears to contain secrets; review/redact before promotion "
                "or set metadata.redaction_override after manual review"
            )
        updated = self.store.update_operator_kb_entry(
            kb_id,
            status="active",
            redaction_status=normalized_redaction,
            summary=summary,
            metadata={
                **(metadata or {}),
                "promoted_by_operator_agent_id": operator_agent_id,
            },
            event_type="operator_kb_promoted",
            operator_agent_id=operator_agent_id,
            event_summary=summary or "KB entry promoted",
        )
        if updated is None:
            raise RuntimeError("KB entry promotion failed")
        self._record_kb_event(
            "operator_kb_promoted",
            updated,
            operator_agent_id=operator_agent_id,
            summary=summary or "KB entry promoted",
        )
        return updated

    def reject_kb_entry(
        self,
        *,
        operator_agent_id: str,
        kb_id: str,
        summary: str,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        operator = self._require_root_operator(operator_agent_id)
        logical_operator_id = self._logical_operator_agent_id(operator)
        entry = self._require_operator_kb_entry(kb_id)
        self._require_operator_kb_owner(entry, logical_operator_id)
        if str(entry.get("status") or "") == "active":
            raise ValueError("active KB entries must be retired, not rejected")
        updated = self.store.update_operator_kb_entry(
            kb_id,
            status="rejected",
            summary=summary,
            metadata={
                **(metadata or {}),
                "rejected_by_operator_agent_id": operator_agent_id,
            },
            event_type="operator_kb_rejected",
            operator_agent_id=operator_agent_id,
            event_summary=summary,
        )
        if updated is None:
            raise RuntimeError("KB entry rejection failed")
        self._record_kb_event(
            "operator_kb_rejected",
            updated,
            operator_agent_id=operator_agent_id,
            summary=summary,
        )
        return updated

    def retire_kb_entry(
        self,
        *,
        operator_agent_id: str,
        kb_id: str,
        summary: str,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        operator = self._require_root_operator(operator_agent_id)
        logical_operator_id = self._logical_operator_agent_id(operator)
        entry = self._require_operator_kb_entry(kb_id)
        self._require_operator_kb_owner(entry, logical_operator_id)
        updated = self.store.update_operator_kb_entry(
            kb_id,
            status="retired",
            summary=summary,
            metadata={
                **(metadata or {}),
                "retired_by_operator_agent_id": operator_agent_id,
            },
            event_type="operator_kb_retired",
            operator_agent_id=operator_agent_id,
            event_summary=summary,
        )
        if updated is None:
            raise RuntimeError("KB entry retirement failed")
        self._record_kb_event(
            "operator_kb_retired",
            updated,
            operator_agent_id=operator_agent_id,
            summary=summary,
        )
        return updated

    def export_kb_entries(
        self,
        *,
        operator_agent_id: str,
        query: str | None = None,
        scope: str | None = None,
        project: str | None = None,
        repo_root: str | None = None,
        status: str | None = "active",
        tags: list[str] | None = None,
        include_expired: bool = False,
        limit: int = 500,
    ) -> dict[str, Any]:
        operator = self._require_root_operator(operator_agent_id)
        logical_operator_id = self._logical_operator_agent_id(operator)
        normalized_status = (
            self._normalize_operator_kb_status(status)
            if status is not None
            else None
        )
        bundle = self.store.export_operator_kb_entries(
            query=query,
            scope=scope,
            project=project,
            repo_root=repo_root,
            status=normalized_status,
            tags=tags or [],
            include_expired=include_expired,
            limit=limit,
        )
        entries = [
            entry
            for entry in bundle.get("entries", [])
            if isinstance(entry, dict)
            and self._operator_can_read_kb_entry(entry, logical_operator_id)
        ]
        bundle["entries"] = entries
        criteria = bundle.get("criteria") if isinstance(bundle.get("criteria"), dict) else {}
        criteria["operator_agent_id"] = operator_agent_id
        bundle["criteria"] = criteria
        return bundle

    def import_kb_entries(
        self,
        *,
        operator_agent_id: str,
        bundle: dict[str, Any],
        import_status: str = "proposed",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        operator = self._require_root_operator(operator_agent_id)
        logical_operator_id = self._logical_operator_agent_id(operator)
        normalized_status = self._normalize_operator_kb_status(import_status)
        prepared_bundle = dict(bundle)
        security_skipped: list[dict[str, Any]] = []
        entries = prepared_bundle.get("entries")
        if isinstance(entries, list):
            prepared_entries: list[Any] = []
            for index, item in enumerate(entries):
                if not isinstance(item, dict):
                    prepared_entries.append(item)
                    continue
                item_redaction = self._operator_kb_redaction_status(
                    title=str(item.get("title") or ""),
                    summary=str(item.get("summary") or ""),
                    body=str(item.get("body") or ""),
                    metadata={
                        **(
                            item.get("metadata")
                            if isinstance(item.get("metadata"), dict)
                            else {}
                        ),
                        **(metadata or {}),
                    },
                )
                if normalized_status == "active" and item_redaction != "clean" and not bool(
                    (metadata or {}).get("redaction_override")
                ):
                    security_skipped.append(
                        {
                            "index": index,
                            "reason": "entry appears to contain secrets",
                        }
                    )
                    continue
                prepared_item = dict(item)
                prepared_item["redaction_status"] = (
                    "clean" if normalized_status == "active" else item_redaction
                )
                prepared_entries.append(prepared_item)
            prepared_bundle["entries"] = prepared_entries
        result = self.store.import_operator_kb_entries(
            bundle=prepared_bundle,
            operator_agent_id=logical_operator_id,
            import_status=normalized_status,
            metadata={
                **(metadata or {}),
                "imported_by_operator_agent_id": operator_agent_id,
            },
        )
        if security_skipped:
            skipped = [*security_skipped, *(result.get("skipped") or [])]
            result["skipped"] = skipped
            result["skipped_count"] = len(skipped)
        self.store.append_event(
            "operator_kb_imported_bundle",
            {
                "operator_agent_id": operator_agent_id,
                "logical_operator_agent_id": logical_operator_id,
                "import_status": normalized_status,
                "imported_count": result.get("imported_count"),
                "skipped_count": result.get("skipped_count"),
            },
            operator_agent_id,
        )
        return result

    def export_kb_bundle_v2(
        self,
        *,
        operator_agent_id: str,
        project: str,
        repo_root: str | None = None,
        git_remote: str | None = None,
        parent_bundle_sha256: str | None = None,
        limit: int = 1000,
    ) -> dict[str, Any]:
        bundle_v1 = self.export_kb_entries(
            operator_agent_id=operator_agent_id,
            project=project,
            repo_root=repo_root,
            status=None,
            include_expired=True,
            limit=limit,
        )
        logical_project = logical_project_identity(
            project=project,
            repo_root=repo_root,
            git_remote=git_remote,
        )
        entries = bundle_v1["entries"]
        exportable = [
            entry
            for entry in entries
            if str(entry.get("status") or "") in {"retired", "rejected"}
            or str(entry.get("redaction_status") or "") == "clean"
        ]
        exclusions = [
            {
                "kb_id": str(entry.get("kb_id") or ""),
                "reason": "entry redaction status is not clean",
            }
            for entry in entries
            if entry not in exportable
        ]
        return OperatorKbBundleV2Service(self.store).export_bundle(
            entries=exportable,
            logical_project=logical_project,
            parent_bundle_sha256=parent_bundle_sha256,
            redaction_exclusions=exclusions,
        )

    def preview_kb_bundle_v2(
        self,
        *,
        operator_agent_id: str,
        bundle: dict[str, Any],
    ) -> dict[str, Any]:
        self._require_root_operator(operator_agent_id)
        return OperatorKbBundleV2Service(self.store).preview_import(bundle)

    def import_kb_bundle_v2(
        self,
        *,
        operator_agent_id: str,
        bundle: dict[str, Any],
    ) -> dict[str, Any]:
        operator = self._require_root_operator(operator_agent_id)
        logical_operator_id = self._logical_operator_agent_id(operator)
        service = OperatorKbBundleV2Service(self.store)
        validated = service.validate_bundle(bundle)
        redaction_statuses: dict[str, str] = {}
        trusted_reviewer_ids: set[str] = set()
        for record in validated["entries"]:
            if record["tombstone"]:
                continue
            entry = record["entry"]
            redaction_statuses[record["stable_id"]] = self._operator_kb_redaction_status(
                title=entry["title"],
                summary=entry["summary"],
                body=entry["body"],
                metadata={"source": "operator_kb_bundle_v2"},
            )
            reviewer_id = str(
                record["reviewer_evidence"].get("reviewer_operator_agent_id") or ""
            )
            if reviewer_id:
                try:
                    self._require_root_operator(reviewer_id)
                except ValueError:
                    pass
                else:
                    trusted_reviewer_ids.add(reviewer_id)
        result = service.import_bundle(
            bundle=validated,
            logical_operator_agent_id=logical_operator_id,
            importing_operator_agent_id=operator_agent_id,
            redaction_status_by_stable_id=redaction_statuses,
            trusted_reviewer_ids=trusted_reviewer_ids,
        )
        self.store.append_event(
            "operator_kb_bundle_v2_imported",
            {
                "operator_agent_id": operator_agent_id,
                "logical_operator_agent_id": logical_operator_id,
                "logical_project_id": result["logical_project_id"],
                "bundle_sha256": result["bundle_sha256"],
                "applied_count": result["applied_count"],
                "unchanged_count": result["unchanged_count"],
            },
            operator_agent_id,
        )
        return result

    def prepare_kb_bundle_v2_git_tree(
        self,
        *,
        operator_agent_id: str,
        bundle: dict[str, Any],
    ) -> dict[str, Any]:
        self._require_root_operator(operator_agent_id)
        return OperatorKbBundleV2Service(self.store).prepare_git_tree(bundle)

    def list_durable_helpers(
        self,
        *,
        operator_agent_id: str,
        status: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        self._require_root_operator(operator_agent_id)
        return self._durable_helper_registry().list(status=status, limit=limit)

    def propose_durable_helper(
        self,
        *,
        operator_agent_id: str,
        source_path: str,
        name: str,
        scopes: list[str],
        kb_refs: list[str],
    ) -> dict[str, Any]:
        self._require_root_operator(operator_agent_id)
        return self._durable_helper_registry().propose(
            source_path=source_path,
            name=name,
            scopes=scopes,
            kb_refs=kb_refs,
            operator_agent_id=operator_agent_id,
        )

    def validate_durable_helper(
        self,
        *,
        operator_agent_id: str,
        helper_id: str,
    ) -> dict[str, Any]:
        self._require_root_operator(operator_agent_id)
        return self._durable_helper_registry().validate(
            helper_id=helper_id,
            operator_agent_id=operator_agent_id,
        )

    def transition_durable_helper(
        self,
        *,
        operator_agent_id: str,
        helper_id: str,
        target_status: str,
    ) -> dict[str, Any]:
        self._require_root_operator(operator_agent_id)
        return self._durable_helper_registry().transition(
            helper_id=helper_id,
            target_status=target_status,
            operator_agent_id=operator_agent_id,
        )

    def export_durable_helper(
        self,
        *,
        operator_agent_id: str,
        helper_id: str,
    ) -> dict[str, Any]:
        self._require_root_operator(operator_agent_id)
        return self._durable_helper_registry().export_bundle(helper_id)

    def import_durable_helper(
        self,
        *,
        operator_agent_id: str,
        bundle: dict[str, Any],
    ) -> dict[str, Any]:
        self._require_root_operator(operator_agent_id)
        return self._durable_helper_registry().import_bundle(
            bundle=bundle,
            operator_agent_id=operator_agent_id,
        )

    def prepare_durable_helper_invocation(
        self,
        *,
        operator_agent_id: str,
        helper_id: str,
        scope: str,
    ) -> dict[str, Any]:
        self._require_root_operator(operator_agent_id)
        return self._durable_helper_registry().invocation_plan(
            helper_id=helper_id,
            scope=scope,
            operator_agent_id=operator_agent_id,
        )

    def durable_helper_measurements(
        self,
        *,
        operator_agent_id: str,
    ) -> dict[str, Any]:
        self._require_root_operator(operator_agent_id)
        return self._durable_helper_registry().measurements()

    def _durable_helper_registry(self) -> DurableHelperRegistry:
        if self.durable_helpers is None:
            raise ValueError("durable helper registry is not configured")
        return self.durable_helpers

    def list_dynamic_resources(
        self,
        *,
        operator_agent_id: str,
        status: str | None = None,
        campaign_id: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        self._require_root_operator(operator_agent_id)
        return self._dynamic_resource_broker().list(
            status=status,
            campaign_id=campaign_id,
            limit=limit,
        )

    def request_dynamic_resource(
        self,
        *,
        operator_agent_id: str,
        **kwargs: Any,
    ) -> dict[str, Any]:
        self._require_root_operator(operator_agent_id)
        return self._dynamic_resource_broker().request(
            operator_agent_id=operator_agent_id,
            **kwargs,
        )

    def decide_dynamic_resource(
        self,
        *,
        operator_agent_id: str,
        request_id: str,
        approval_method: str,
        confirmation: str,
        approve: bool,
    ) -> dict[str, Any]:
        self._require_root_operator(operator_agent_id)
        return self._dynamic_resource_broker().approve(
            request_id=request_id,
            operator_agent_id=operator_agent_id,
            approval_method=approval_method,
            confirmation=confirmation,
            approve=approve,
        )

    def acquire_dynamic_resource(
        self,
        *,
        operator_agent_id: str,
        request_id: str,
    ) -> dict[str, Any]:
        self._require_root_operator(operator_agent_id)
        return self._dynamic_resource_broker().acquire(
            request_id=request_id,
            operator_agent_id=operator_agent_id,
        )

    def use_dynamic_resource(
        self,
        *,
        operator_agent_id: str,
        request_id: str,
        requester_agent_id: str,
    ) -> dict[str, Any]:
        self._require_root_operator(operator_agent_id)
        return self._dynamic_resource_broker().use(
            request_id=request_id,
            requester_agent_id=requester_agent_id,
            operator_agent_id=operator_agent_id,
        )

    def release_dynamic_resource(
        self,
        *,
        operator_agent_id: str,
        request_id: str,
        revoke: bool = False,
    ) -> dict[str, Any]:
        self._require_root_operator(operator_agent_id)
        return self._dynamic_resource_broker().release(
            request_id=request_id,
            operator_agent_id=operator_agent_id,
            revoke=revoke,
        )

    def recover_dynamic_resource(
        self,
        *,
        operator_agent_id: str,
        request_id: str,
    ) -> dict[str, Any]:
        self._require_root_operator(operator_agent_id)
        return self._dynamic_resource_broker().recover(
            request_id=request_id,
            operator_agent_id=operator_agent_id,
        )

    def _dynamic_resource_broker(self) -> DynamicResourceBroker:
        if self.dynamic_resources is None:
            raise ValueError("dynamic resource broker is not configured")
        return self.dynamic_resources

    def start_kb_seed_run(
        self,
        *,
        operator_agent_id: str,
        seed_type: str = "operator_self_seed",
        scope: str = "project",
        project: str | None = None,
        repo_root: str | None = None,
        git_remote: str | None = None,
        branch: str | None = None,
        prompt: str | None = None,
        delivery: str = "auto",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        operator = self._require_operator(operator_agent_id)
        logical_operator_id = self._logical_operator_agent_id(operator)
        defaults = self._operator_kb_seed_defaults(operator)
        resolved_seed_type = str(seed_type or "operator_self_seed").strip().lower()
        resolved_scope = self._normalize_operator_kb_scope(scope)
        resolved_project = project or defaults.get("project")
        resolved_repo_root = repo_root or defaults.get("repo_root")
        resolved_git_remote = git_remote or defaults.get("git_remote")
        resolved_branch = branch or defaults.get("branch")
        seed_run_id = str(uuid.uuid4())
        base_metadata = {
            **defaults,
            **(metadata or {}),
            "seed_run_id": seed_run_id,
            "seed_type": resolved_seed_type,
            "seed_scope": resolved_scope,
            "source_operator_agent_id": operator_agent_id,
            "logical_operator_id": logical_operator_id,
            "extraction_version": "operator_kb_seed_v1",
        }
        sync_key = self._operator_kb_seed_sync_key(
            logical_operator_id=logical_operator_id,
            seed_type=resolved_seed_type,
            scope=resolved_scope,
            project=resolved_project,
            repo_root=resolved_repo_root,
            git_remote=resolved_git_remote,
            branch=resolved_branch,
        )
        base_metadata["seed_sync_key"] = sync_key
        rendered_prompt = str(prompt or "").strip() or self.render_kb_seed_prompt(
            operator_agent_id=operator_agent_id,
            logical_operator_id=logical_operator_id,
            seed_run_id=seed_run_id,
            seed_type=resolved_seed_type,
            scope=resolved_scope,
            project=resolved_project,
            repo_root=resolved_repo_root,
            git_remote=resolved_git_remote,
            branch=resolved_branch,
            seed_sync_key=sync_key,
        )
        base_metadata["content_fingerprint"] = hashlib.sha256(
            rendered_prompt.encode("utf-8")
        ).hexdigest()
        seed_run = self.store.create_operator_kb_seed_run(
            seed_run_id=seed_run_id,
            logical_operator_agent_id=logical_operator_id,
            source_operator_agent_id=operator_agent_id,
            seed_type=resolved_seed_type,
            scope=resolved_scope,
            project=resolved_project,
            repo_root=resolved_repo_root,
            git_remote=resolved_git_remote,
            branch=resolved_branch,
            prompt=rendered_prompt,
            metadata=base_metadata,
        )
        self._record_kb_seed_event(
            "operator_kb_seed_requested",
            seed_run,
            summary="Operator KB seed run requested",
        )
        try:
            command = self._deliver_operator_seed_run(
                seed_run=seed_run,
                delivery=delivery,
            )
        except Exception as exc:
            updated = self.store.update_operator_kb_seed_run(
                seed_run_id,
                status="failed",
                error=str(exc),
                metadata={"delivery": delivery},
            )
            if updated is None:
                raise RuntimeError("KB seed run failure update failed") from exc
            self._record_kb_seed_event(
                "operator_kb_seed_failed",
                updated,
                summary="Operator KB seed delivery failed",
            )
            return {"seed_run": updated, "command": None}
        evidence = self._seed_delivery_evidence(command)
        updated = self.store.update_operator_kb_seed_run(
            seed_run_id,
            status=str(command.get("status") or "queued"),
            command_id=str(command.get("command_id") or ""),
            tmux_pane_id=str(evidence.get("tmux_pane_id") or "") or None,
            delivery_status=str(command.get("status") or ""),
            metadata={"delivery": delivery, "delivery_evidence": evidence},
        )
        if updated is None:
            raise RuntimeError("KB seed run delivery update failed")
        self._record_kb_seed_event(
            "operator_kb_seed_sent"
            if str(command.get("status") or "") == "sent"
            else "operator_kb_seed_queued",
            updated,
            summary="Operator KB seed prompt delivered",
        )
        return {"seed_run": updated, "command": command}

    def list_kb_seed_runs(
        self,
        *,
        operator_agent_id: str,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        operator = self._require_operator(operator_agent_id)
        logical_operator_id = self._logical_operator_agent_id(operator)
        normalized_status = (
            self._normalize_operator_kb_seed_run_status(status)
            if status is not None
            else None
        )
        return self.store.list_operator_kb_seed_runs(
            logical_operator_agent_id=logical_operator_id,
            status=normalized_status,
            limit=limit,
        )

    def get_kb_seed_run(
        self,
        *,
        operator_agent_id: str,
        seed_run_id: str,
    ) -> dict[str, Any]:
        operator = self._require_operator(operator_agent_id)
        logical_operator_id = self._logical_operator_agent_id(operator)
        return self._require_operator_kb_seed_run_visible(
            seed_run_id,
            logical_operator_id,
        )

    def update_kb_seed_run(
        self,
        *,
        operator_agent_id: str,
        seed_run_id: str,
        status: str,
        summary: str | None = None,
        error: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        operator = self._require_operator(operator_agent_id)
        logical_operator_id = self._logical_operator_agent_id(operator)
        self._require_operator_kb_seed_run_usable(
            seed_run_id,
            logical_operator_id,
            operator_agent_id,
        )
        normalized_status = self._normalize_operator_kb_seed_run_status(status)
        updated = self.store.update_operator_kb_seed_run(
            seed_run_id,
            status=normalized_status,
            error=error,
            metadata={
                **(metadata or {}),
                "updated_by_operator_agent_id": operator_agent_id,
                "summary": summary,
            },
        )
        if updated is None:
            raise RuntimeError("KB seed run update failed")
        self._record_kb_seed_event(
            f"operator_kb_seed_{normalized_status}",
            updated,
            summary=summary or f"Operator KB seed run {normalized_status}",
        )
        return updated

    def create_handoff(
        self,
        *,
        operator_agent_id: str,
        source_agent_id: str,
        target_operator_agent_id: str,
        message: str,
        objective: str | None = None,
        source_operator_fork_id: str | None = None,
        target_caller_agent_id: str | None = None,
        target_operator_fork_id: str | None = None,
        knowledge_link_id: str | None = None,
        knowledge_turn_id: str | None = None,
        allowed_mutation_scope: str | None = None,
        execution_scope: dict[str, Any] | None = None,
        required_artifacts: list[Any] | None = None,
        artifact_bundle: list[Any] | None = None,
        expires_at: float | None = None,
        needs_ack: bool = True,
        summary: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        operator = self._require_operator(operator_agent_id)
        logical_operator_id = self._logical_operator_agent_id(operator)
        self._require_agent(source_agent_id)
        target_operator = self._require_operator(target_operator_agent_id)
        target_logical_operator_id = self._logical_operator_agent_id(target_operator)
        target_caller = (
            self._require_caller(target_caller_agent_id)
            if target_caller_agent_id
            else None
        )
        source_fork_id = self._validated_knowledge_source_fork_id(
            logical_operator_id=logical_operator_id,
            source_agent_id=source_agent_id,
            source_operator_fork_id=source_operator_fork_id,
        )
        target_fork_id = self._validated_handoff_target_fork_id(
            target_logical_operator_id=target_logical_operator_id,
            target_caller_agent_id=target_caller_agent_id,
            target_operator_fork_id=target_operator_fork_id,
        )
        if knowledge_link_id and self.store.get_operator_knowledge_link(knowledge_link_id) is None:
            raise ValueError("knowledge_link_id not found")
        if knowledge_turn_id and self.store.get_operator_knowledge_turn(knowledge_turn_id) is None:
            raise ValueError("knowledge_turn_id not found")
        normalized_message = str(message or "").strip()
        if not normalized_message:
            raise ValueError("handoff message is required")
        normalized_objective = str(objective or summary or normalized_message).strip()
        metadata_execution_scope = (metadata or {}).get("execution_scope")
        if isinstance(metadata_execution_scope, Mapping) and metadata_execution_scope:
            raise ValueError(
                "handoff execution_scope must use the top-level execution_scope "
                "argument; metadata.execution_scope is descriptive only and "
                "cannot grant delegated authority"
            )
        normalized_execution_scope = normalize_execution_scope(execution_scope)
        metadata_payload = self._metadata_with_requested_kb_context(
            metadata or {},
            operator_agent_id=operator_agent_id,
            target_operator_agent_id=target_logical_operator_id,
            default_query=normalized_objective or normalized_message,
        )
        handoff = self.store.create_operator_handoff(
            logical_operator_agent_id=logical_operator_id,
            source_operator_agent_id=operator_agent_id,
            target_operator_agent_id=target_logical_operator_id,
            source_agent_id=source_agent_id,
            source_operator_fork_id=source_fork_id,
            target_caller_agent_id=(
                str(target_caller["agent_id"]) if target_caller is not None else None
            ),
            target_operator_fork_id=target_fork_id,
            knowledge_link_id=knowledge_link_id,
            knowledge_turn_id=knowledge_turn_id,
            objective=normalized_objective,
            message=normalized_message,
            allowed_mutation_scope=allowed_mutation_scope,
            execution_scope=normalized_execution_scope,
            required_artifacts=required_artifacts or [],
            artifact_bundle=artifact_bundle or [],
            status="proposed",
            needs_ack=needs_ack,
            expires_at=expires_at,
            summary=summary or normalized_objective,
            metadata=metadata_payload,
        )
        self._record_handoff_event(
            "operator_handoff_created",
            handoff,
            summary=handoff.get("summary") or "Operator handoff created",
        )
        delegated = self._try_delegated_handoff_approval(handoff)
        return delegated or handoff

    def request_delegation_lease(
        self,
        *,
        source_operator_agent_id: str,
        target_operator_agent_ids: list[str],
        campaign_ids: list[str],
        workspace_set_digest: str,
        allowed_action_classes: list[str],
        allowed_roots: list[str],
        exact_paths: list[str],
        denied_actions: list[str],
        max_uses: int,
        ttl_seconds: int,
        requested_by: str,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        source = self._require_operator(source_operator_agent_id)
        source_id = self._logical_operator_agent_id(source)
        source_view = self._trusted_delegation_authority(source_id)
        target_ids = tuple(
            dict.fromkeys(
                self._logical_operator_agent_id(self._require_operator(agent_id))
                for agent_id in target_operator_agent_ids
            )
        )
        if not target_ids:
            raise ValueError("delegation lease requires at least one target Operator")
        digest = str(workspace_set_digest or "").strip().lower()
        source_digest = str(source_view["activated_workspace_set_digest"] or "")
        if not digest or digest != source_digest:
            raise ValueError("delegation lease workspace-set digest is not activated")
        for target_id in target_ids:
            target_view = self._trusted_delegation_authority(target_id)
            if str(target_view["activated_workspace_set_digest"] or "") != digest:
                raise ValueError(
                    f"target Operator {target_id} does not share the activated workspace set"
                )
        normalized_campaign_ids = tuple(
            dict.fromkeys(str(value or "").strip() for value in campaign_ids)
        )
        if not normalized_campaign_ids or any(not value for value in normalized_campaign_ids):
            raise ValueError("delegation lease requires at least one campaign")
        for campaign_id in normalized_campaign_ids:
            campaign = self.store.get_operator_campaign(campaign_id)
            if campaign is None or str(campaign.get("operator_agent_id") or "") != source_id:
                raise ValueError(f"campaign {campaign_id} does not belong to {source_id}")
            if campaign.get("completed_at") is not None:
                raise ValueError(f"campaign {campaign_id} is terminal")
        normalized = normalize_delegation_lease_scope(
            allowed_action_classes=allowed_action_classes,
            allowed_roots=allowed_roots,
            exact_paths=exact_paths,
            denied_actions=denied_actions,
        )
        workspace_set = source_view.get("workspace_set") or {}
        workspace_roots = {
            str(Path(str(member.get("path") or "")).resolve(strict=False))
            for member in workspace_set.get("members") or ()
            if isinstance(member, dict) and str(member.get("path") or "").strip()
        }
        if not set(normalized["allowed_roots"]).issubset(workspace_roots):
            raise ValueError("delegation lease roots exceed the activated workspace set")
        return self.store.create_operator_delegation_lease(
            source_operator_agent_id=source_id,
            target_operator_agent_ids=list(target_ids),
            campaign_ids=list(normalized_campaign_ids),
            workspace_set_digest=digest,
            allowed_action_classes=normalized["allowed_action_classes"],
            allowed_roots=normalized["allowed_roots"],
            exact_paths=normalized["exact_paths"],
            denied_actions=normalized["denied_actions"],
            max_uses=max_uses,
            expires_at=now_ts() + max(60, min(86400, int(ttl_seconds))),
            requested_by=requested_by,
            metadata=metadata,
        )

    def decide_delegation_lease(
        self,
        *,
        lease_id: str,
        approve: bool,
        decided_by: str,
    ) -> dict[str, Any]:
        lease = self.store.get_operator_delegation_lease(lease_id)
        if lease is None:
            raise ValueError("delegation lease not found")
        self._trusted_delegation_authority(
            str(lease["source_operator_agent_id"])
        )
        return self.store.decide_operator_delegation_lease(
            lease_id,
            approve=approve,
            approved_by=decided_by,
        )

    def list_delegation_leases(
        self,
        *,
        source_operator_agent_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        source_id = None
        if source_operator_agent_id:
            source_id = self._logical_operator_agent_id(
                self._require_operator(source_operator_agent_id)
            )
        return self.store.list_operator_delegation_leases(
            source_operator_agent_id=source_id,
            status=status,
            limit=limit,
        )

    def revoke_delegation_lease(
        self,
        *,
        lease_id: str,
        revoked_by: str,
    ) -> dict[str, Any]:
        return self.store.revoke_operator_delegation_lease(
            lease_id,
            revoked_by=revoked_by,
        )

    def apply_delegation_lease(
        self,
        *,
        lease_id: str,
        handoff_id: str,
    ) -> dict[str, Any]:
        lease = self.store.get_operator_delegation_lease(lease_id)
        if lease is None:
            raise ValueError("delegation lease not found")
        handoff = self._require_handoff(handoff_id)
        source_id = str(handoff.get("logical_operator_agent_id") or "")
        target_id = str(handoff.get("target_operator_agent_id") or "")
        if source_id != str(lease.get("source_operator_agent_id") or ""):
            raise ValueError("handoff source does not match delegation lease")
        source_view = self._trusted_delegation_authority(source_id)
        target_view = self._trusted_delegation_authority(target_id)
        matched, reason = delegation_lease_matches_handoff(
            lease,
            handoff,
            source_workspace_digest=str(
                source_view.get("activated_workspace_set_digest") or ""
            ),
            target_workspace_digest=str(
                target_view.get("activated_workspace_set_digest") or ""
            ),
        )
        if not matched:
            raise ValueError(reason)
        preflight = self.preflight_handoff_delivery(
            operator_agent_id=source_id,
            handoff_id=handoff_id,
            delivery="auto",
        )
        if not bool(preflight.get("ok")):
            raise ValueError(
                str(preflight.get("reason") or "delegated handoff preflight failed")
            )
        self.store.consume_operator_delegation_lease(
            lease_id,
            handoff_id=handoff_id,
        )
        return self.approve_handoff(
            operator_agent_id=source_id,
            handoff_id=handoff_id,
            delivery="auto",
            metadata={
                "delegated_approval": True,
                "delegation_lease_id": lease_id,
                "delegation_match": reason,
            },
        )

    def _trusted_delegation_authority(self, agent_id: str) -> dict[str, Any]:
        view = OperatorAuthorityService(self.store).get_assignment(agent_id)
        if view.get("effective_profile") != OPERATOR_AUTHORITY_TRUSTED_WORKBENCH:
            raise ValueError("delegation leases require Trusted Workbench authority")
        if view.get("pending_activation"):
            raise ValueError("Trusted Workbench authority is pending activation")
        if view.get("activated_profile") != OPERATOR_AUTHORITY_TRUSTED_WORKBENCH:
            raise ValueError("Trusted Workbench authority is not active")
        if not view.get("activated_workspace_set_digest"):
            raise ValueError("Trusted Workbench workspace identity is not active")
        return view

    def _try_delegated_handoff_approval(
        self,
        handoff: dict[str, Any],
    ) -> dict[str, Any] | None:
        scope = handoff.get("execution_scope")
        if not isinstance(scope, dict) or not scope:
            return None
        source_id = str(handoff.get("logical_operator_agent_id") or "")
        target_id = str(handoff.get("target_operator_agent_id") or "")
        try:
            source_view = self._trusted_delegation_authority(source_id)
            target_view = self._trusted_delegation_authority(target_id)
        except ValueError:
            return None
        leases = self.store.list_operator_delegation_leases(
            source_operator_agent_id=source_id,
            status="approved",
            limit=100,
        )
        for lease in leases:
            matched, reason = delegation_lease_matches_handoff(
                lease,
                handoff,
                source_workspace_digest=str(
                    source_view.get("activated_workspace_set_digest") or ""
                ),
                target_workspace_digest=str(
                    target_view.get("activated_workspace_set_digest") or ""
                ),
            )
            if not matched:
                continue
            result = self.apply_delegation_lease(
                lease_id=str(lease["lease_id"]),
                handoff_id=str(handoff["handoff_id"]),
            )
            return result.get("handoff")
        return None

    def list_handoffs(
        self,
        *,
        operator_agent_id: str | None = None,
        source_agent_id: str | None = None,
        target_operator_agent_id: str | None = None,
        target_caller_agent_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        logical_operator_id = None
        if operator_agent_id:
            logical_operator_id = self._logical_operator_agent_id(
                self._require_operator(operator_agent_id)
            )
        target_logical_operator_id = None
        if target_operator_agent_id:
            target_logical_operator_id = self._logical_operator_agent_id(
                self._require_operator(target_operator_agent_id)
            )
        handoffs = self.store.list_operator_handoffs(
            logical_operator_agent_id=logical_operator_id,
            source_agent_id=source_agent_id,
            target_operator_agent_id=target_logical_operator_id,
            target_caller_agent_id=target_caller_agent_id,
            status=status,
            limit=limit,
        )
        return [
            self.handoff_delivery_attempts.project(self._expire_handoff_if_due(handoff))
            for handoff in handoffs
        ]

    def get_handoff(
        self,
        *,
        handoff_id: str,
        operator_agent_id: str | None = None,
    ) -> dict[str, Any]:
        handoff = self._require_handoff(handoff_id)
        if operator_agent_id:
            operator = self._require_operator(operator_agent_id)
            logical_operator_id = self._logical_operator_agent_id(operator)
            if logical_operator_id not in {
                str(handoff.get("logical_operator_agent_id") or ""),
                str(handoff.get("target_operator_agent_id") or ""),
            }:
                raise ValueError("handoff belongs to a different operator")
        return self.handoff_delivery_attempts.project(self._expire_handoff_if_due(handoff))

    def preflight_handoff_execution(
        self,
        *,
        operator_agent_id: str,
        handoff_id: str,
    ) -> dict[str, Any]:
        """Return participant-visible local execution readiness without mutation."""

        handoff = self._require_handoff_for_participant(
            operator_agent_id=operator_agent_id,
            handoff_id=handoff_id,
        )
        handoff = self._expire_handoff_if_due(handoff)
        transaction = self.store.get_operator_action_transaction(
            handoff_id=handoff_id
        )
        target_agent = self._handoff_action_target_agent(handoff)
        action = project_handoff_action(
            handoff,
            target_agent=target_agent,
            transaction=transaction,
        )
        return {
            "ok": bool(
                action
                and bool(action.get("actionable"))
            ),
            "handoff": handoff,
            "action": action,
            "transaction": transaction,
            "participant_operator_agent_id": operator_agent_id,
        }

    def list_handoff_actions(
        self,
        *,
        target_agent_id: str | None = None,
        limit: int = 100,
        include_complete: bool = False,
    ) -> list[dict[str, Any]]:
        """Project target-visible local actions separately from approvals."""

        handoffs = self.store.list_operator_handoffs(limit=min(max(limit, 1), 500))
        actions: list[dict[str, Any]] = []
        for handoff in handoffs:
            transaction = self.store.get_operator_action_transaction(
                handoff_id=str(handoff.get("handoff_id") or "")
            )
            target_agent = self._handoff_action_target_agent(handoff)
            action = project_handoff_action(
                handoff,
                target_agent=target_agent,
                transaction=transaction,
            )
            if action is None:
                continue
            if target_agent_id and action.get("target_agent_id") != target_agent_id:
                continue
            if not include_complete and not bool(action.get("actionable")):
                continue
            actions.append(action)
        return sorted(
            actions,
            key=lambda item: (
                float(item.get("updated_at") or 0.0),
                str(item.get("handoff_id") or ""),
            ),
            reverse=True,
        )[: min(max(limit, 1), 500)]

    def reconcile_handoff(
        self,
        *,
        operator_agent_id: str,
        handoff_id: str,
        reason: str,
        replacement_handoff_ids: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Supersede one delivered source-owned handoff while preserving its audit trail."""

        self._require_root_operator(operator_agent_id)
        handoff = self._require_handoff_for_source_operator(
            operator_agent_id=operator_agent_id,
            handoff_id=handoff_id,
        )
        normalized_reason = str(reason or "").strip()
        if not normalized_reason:
            raise ValueError("handoff reconciliation reason is required")
        replacements = list(
            dict.fromkeys(
                str(value or "").strip()
                for value in replacement_handoff_ids or []
                if str(value or "").strip()
            )
        )
        if len(replacements) > 20:
            raise ValueError("handoff reconciliation accepts at most 20 replacements")
        if handoff_id in replacements:
            raise ValueError("handoff cannot supersede itself")
        logical_operator_id = str(handoff.get("logical_operator_agent_id") or "")
        for replacement_id in replacements:
            replacement = self._require_handoff(replacement_id)
            if (
                str(replacement.get("logical_operator_agent_id") or "")
                != logical_operator_id
            ):
                raise ValueError(
                    f"replacement handoff {replacement_id} belongs to a different operator"
                )

        current_status = str(handoff.get("status") or "").strip().lower()
        if current_status in HANDOFF_PRESTART_STATUSES:
            raise ValueError(
                "pre-delivery handoffs must use the ordinary cancellation workflow"
            )
        existing_metadata = (
            handoff.get("metadata")
            if isinstance(handoff.get("metadata"), dict)
            else {}
        )
        existing_reconciliation = existing_metadata.get("reconciliation")
        if isinstance(existing_reconciliation, dict) and (
            existing_reconciliation.get("disposition") == "superseded"
        ):
            transaction = self.store.get_operator_action_transaction(
                handoff_id=handoff_id
            )
            return {
                "handoff": handoff,
                "previous_status": str(
                    existing_reconciliation.get("previous_status") or current_status
                ),
                "action_transaction": transaction,
                "idempotent": True,
            }

        reconciliation = {
            "disposition": "superseded",
            "reason": normalized_reason,
            "reconciled_by": operator_agent_id,
            "previous_status": current_status,
            "replacement_handoff_ids": replacements,
            "reconciled_at": now_ts(),
        }
        summary = f"Superseded by root Operator reconciliation: {normalized_reason}"
        updated = self.store.update_operator_handoff(
            handoff_id,
            status="failed",
            summary=summary,
            metadata={
                **(metadata or {}),
                "reconciliation": reconciliation,
            },
            complete=True,
        )
        if updated is None:
            raise RuntimeError("handoff reconciliation update failed")
        transaction = self.store.supersede_operator_action_transaction(
            handoff_id=handoff_id,
            reason=normalized_reason,
            actor=operator_agent_id,
            replacement_handoff_ids=replacements,
        )
        self._record_handoff_event(
            "operator_handoff_superseded",
            updated,
            summary=summary,
            extra={
                "previous_status": current_status,
                "reconciled_by": operator_agent_id,
                "replacement_handoff_ids": replacements,
                "action_transaction_id": (
                    transaction.get("transaction_id") if transaction else None
                ),
            },
        )
        updated = self._deliver_terminal_completion_if_needed(updated)
        return {
            "handoff": updated,
            "previous_status": current_status,
            "action_transaction": transaction,
            "idempotent": False,
        }

    def preflight_direct_caller_delivery(
        self,
        *,
        operator_agent_id: str,
        target_caller_agent_id: str,
        delivery: str = "auto",
    ) -> dict[str, Any]:
        """Validate one root-to-caller delivery without creating an Operator fork."""

        self._require_root_operator(operator_agent_id)
        target = self._require_caller(target_caller_agent_id)
        requested = str(delivery or "auto").strip().lower() or "auto"
        mode = str((target.get("metadata") or {}).get("pbx_mode") or "report").lower()
        resolved = "queue" if requested == "auto" and mode == NOHUP_MODE else requested
        if requested == "auto" and mode != NOHUP_MODE:
            resolved = "tmux"
        base = {
            "operator_agent_id": operator_agent_id,
            "target_caller_agent_id": target_caller_agent_id,
            "requested_delivery": requested,
            "resolved_delivery": resolved,
            "checked_at": now_ts(),
            "target": self._delivery_target_payload(target),
            "ok": False,
            "status": "failed",
            "reason": None,
            "pane": None,
        }
        if resolved == "queue":
            if mode != NOHUP_MODE:
                return {
                    **base,
                    "reason": "queue delivery requires an explicit nohup caller",
                }
            return {**base, "ok": True, "status": "ready"}
        if resolved != "tmux":
            return {
                **base,
                "reason": "delivery must be auto, queue, or tmux",
            }
        pane_result = self._preflight_tmux_target(target)
        return {
            **base,
            "ok": bool(pane_result.get("ok")),
            "status": "ready" if pane_result.get("ok") else "failed",
            "reason": pane_result.get("reason"),
            "pane": pane_result.get("pane"),
            "warnings": pane_result.get("warnings") or [],
        }

    def deliver_direct_caller_message(
        self,
        *,
        operator_agent_id: str,
        target_caller_agent_id: str,
        message: str,
        purpose: str,
        delivery: str = "auto",
        metadata: dict[str, Any] | None = None,
        expected_codex_session_id: str | None = None,
        before_send: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        """Deliver a bounded, audited root-Operator message to an exact caller."""

        self._require_root_operator(operator_agent_id)
        target = self._require_caller(target_caller_agent_id)
        normalized_message = str(message or "").strip()
        normalized_purpose = str(purpose or "").strip()
        if not normalized_message:
            raise ValueError("direct caller delivery message is required")
        if not normalized_purpose:
            raise ValueError("direct caller delivery purpose is required")
        preflight = self.preflight_direct_caller_delivery(
            operator_agent_id=operator_agent_id,
            target_caller_agent_id=target_caller_agent_id,
            delivery=delivery,
        )
        if not bool(preflight.get("ok")):
            raise ValueError(
                str(preflight.get("reason") or "direct caller delivery preflight failed")
            )
        delivery_id = str(uuid.uuid4())
        prompt = "\n".join(
            [
                "Agent PBX direct caller request",
                "",
                f"Delivery: {delivery_id}",
                f"Source root Operator: {operator_agent_id}",
                f"Purpose: {normalized_purpose}",
                "",
                normalized_message,
                "",
                "Report the result through your normal Agent PBX caller identity.",
            ]
        )
        payload = {
            "source": "operator_direct_caller",
            "delivery_id": delivery_id,
            "operator_agent_id": operator_agent_id,
            "target_caller_agent_id": target_caller_agent_id,
            "purpose": normalized_purpose,
            "message_sha256": hashlib.sha256(
                normalized_message.encode("utf-8")
            ).hexdigest(),
            "preflight": preflight,
            "metadata": dict(metadata or {}),
        }
        request_id = self._idle_delivery_request_id(
            source="operator_direct_caller",
            target_agent_id=target_caller_agent_id,
            message=prompt,
            stable_parts=(delivery_id, operator_agent_id, normalized_purpose),
            deduplicate=True,
        )
        command = self._deliver_idle_target_command(
            target=target,
            message=prompt,
            requested_delivery=str(preflight["resolved_delivery"]),
            request_id=request_id,
            source="operator_direct_caller",
            payload=payload,
            expected_codex_session_id=expected_codex_session_id,
            before_send=before_send,
        )
        command_payload = (
            command.get("payload") if isinstance(command.get("payload"), dict) else {}
        )
        audit = {
            "delivery_id": delivery_id,
            "operator_agent_id": operator_agent_id,
            "target_caller_agent_id": target_caller_agent_id,
            "purpose": normalized_purpose,
            "message_sha256": payload["message_sha256"],
            "resolved_delivery": preflight["resolved_delivery"],
            "command_id": command.get("command_id"),
            "command_status": command.get("status"),
            "tmux_pane_id": command_payload.get("tmux_pane_id"),
            "created_at": now_ts(),
        }
        self.store.append_event(
            "operator_direct_caller_delivered",
            audit,
            delivery_id,
        )
        return {"delivery": audit, "command": command, "preflight": preflight}

    def record_handoff_action_receipt(
        self,
        *,
        operator_agent_id: str,
        handoff_id: str,
        step: str,
        outcome: str,
        actor: str,
        evidence: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        handoff = self._require_handoff_for_participant(
            operator_agent_id=operator_agent_id,
            handoff_id=handoff_id,
        )
        target_agent = self._handoff_action_target_agent(handoff)
        transaction = self.store.get_operator_action_transaction(
            handoff_id=handoff_id
        )
        projection = project_handoff_action(
            handoff,
            target_agent=target_agent,
            transaction=transaction,
        )
        if projection is None:
            raise ValueError("handoff does not expose a managed local action")
        if not bool(projection.get("actionable")):
            raise ValueError(
                str(
                    projection.get("reason")
                    or "handoff does not expose an actionable local step"
                )
            )
        if target_agent is None:
            raise ValueError("handoff target edit fork is unavailable")
        self._validate_handoff_action_receipt(
            projection=projection,
            target_agent=target_agent,
            step=step,
            outcome=outcome,
            evidence=evidence or {},
        )
        updated = self.store.append_operator_action_receipt(
            handoff_id=handoff_id,
            action_class=str(projection["action_class"]),
            target_agent_id=str(projection["target_agent_id"]),
            scope_sha256=str(projection["scope_sha256"]),
            initial_state=str(projection["state"]),
            step=step,
            outcome=outcome,
            actor=actor,
            evidence=evidence,
            metadata={"operator_agent_id": operator_agent_id},
        )
        refreshed = project_handoff_action(
            handoff,
            target_agent=self._handoff_action_target_agent(handoff),
            transaction=updated,
        )
        self.store.append_event(
            "operator_handoff_action_receipt",
            {
                "handoff_id": handoff_id,
                "transaction_id": updated["transaction_id"],
                "target_agent_id": updated["target_agent_id"],
                "step": step,
                "outcome": outcome,
                "state": updated["state"],
            },
            handoff_id,
        )
        return {"action": refreshed, "transaction": updated}

    def _handoff_action_target_agent(
        self,
        handoff: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        fork_id = str(handoff.get("target_operator_fork_id") or "").strip()
        metadata = handoff.get("metadata")
        if not fork_id and isinstance(metadata, Mapping):
            fork_id = str(metadata.get("target_operator_fork_id") or "").strip()
        if not fork_id:
            return None
        fork = self.store.get_operator_fork(fork_id)
        if fork is None:
            fork = self.store.get_operator_fork_for_agent(fork_id)
        if fork is None:
            return None
        agent_id = str(fork.get("fork_agent_id") or "").strip()
        return self.store.get_agent(agent_id) if agent_id else None

    @staticmethod
    def _validate_handoff_action_receipt(
        *,
        projection: Mapping[str, Any],
        target_agent: Mapping[str, Any],
        step: str,
        outcome: str,
        evidence: Mapping[str, Any],
    ) -> None:
        if outcome not in {"started", "succeeded", "failed", "restored"}:
            raise ValueError("operator action receipt outcome is invalid")
        if outcome != "succeeded":
            return
        if step == "stop" and not (
            str(target_agent.get("status") or "").casefold() == "canceled"
            and not bool(target_agent.get("pbx_active", True))
        ):
            raise ValueError("stop receipt requires the exact target fork to be stopped")
        if step == "resume" and (
            str(target_agent.get("status") or "").casefold() == "canceled"
            or not bool(target_agent.get("pbx_active", False))
        ):
            raise ValueError("resume receipt requires the exact target fork to be active")
        scope = projection.get("execution_scope")
        scope = scope if isinstance(scope, Mapping) else {}
        if step == "broker_review":
            if str(evidence.get("head") or "") != str(
                scope.get("expected_git_parent") or ""
            ):
                raise ValueError("broker receipt Git parent does not match approval")
            if str(evidence.get("commit_subject") or "") != str(
                scope.get("commit_subject") or ""
            ):
                raise ValueError("broker receipt subject does not match approval")
            if set(evidence.get("approved_stage_paths") or ()) != set(
                scope.get("exact_paths") or ()
            ):
                raise ValueError("broker receipt paths do not match approval")
        if step == "broker_commit":
            if str(evidence.get("old_head") or "") != str(
                scope.get("expected_git_parent") or ""
            ):
                raise ValueError("broker result parent does not match approval")
            if set(evidence.get("committed_paths") or ()) != set(
                scope.get("exact_paths") or ()
            ):
                raise ValueError("broker result paths do not match approval")

    def approve_handoff(
        self,
        *,
        operator_agent_id: str,
        handoff_id: str,
        delivery: str = "auto",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        handoff = self._require_handoff_for_source_operator(
            operator_agent_id=operator_agent_id,
            handoff_id=handoff_id,
        )
        handoff = self._expire_handoff_if_due(handoff)
        if str(handoff.get("status") or "") == "expired":
            raise ValueError("handoff has expired")
        if str(handoff.get("status") or "") in HANDOFF_TERMINAL_STATUSES:
            raise ValueError("handoff is already terminal")
        payload = dict(metadata or {})
        retry_command_id = payload.pop("retry_delivery_command_id", None)
        if retry_command_id is not None and (
            not isinstance(retry_command_id, str) or not retry_command_id or len(retry_command_id) > 120
        ):
            raise ValueError("retry requires an exact prior delivery command ID")
        if retry_command_id is None:
            projection = self.handoff_delivery_attempts.project(handoff)
            command_id = projection.get("command_id")
            if command_id or (projection.get("delivery_evidence") or {}).get("phase") == "dispatching":
                return {
                    "handoff": projection,
                    "command": self.store.get_command(command_id) if command_id else None,
                }
        if retry_command_id is not None and delivery not in {"auto", "tmux"}:
            raise ValueError("handoff retry is limited to the original managed terminal")
        approval_metadata = self._handoff_approval_metadata(
            handoff=handoff,
            operator_agent_id=operator_agent_id,
            metadata=payload,
        )
        if retry_command_id is None:
            target_fork = self._handoff_required_target_fork(handoff)
        else:
            target_fork = self._existing_handoff_target_fork(handoff)
            if handoff.get("target_operator_fork_id") and target_fork is None:
                raise ValueError("the original target fork is unavailable")
        preflight = self.preflight_handoff_delivery(
            operator_agent_id=operator_agent_id,
            handoff_id=handoff_id,
            delivery=delivery,
        )
        if target_fork is not None and not self._handoff_target_fork_ready(target_fork):
            if retry_command_id is not None:
                raise ValueError("the original target fork is unavailable")
            updated = self.store.update_operator_handoff(
                str(handoff["handoff_id"]),
                status="pending_launch",
                expected_updated_at=handoff["updated_at"],
                target_operator_fork_id=str(target_fork.get("operator_fork_id") or ""),
                summary="Required target operator fork is not launched.",
                metadata={
                    **approval_metadata,
                    "delivery_preflight": preflight,
                    "pending_launch_reason": target_fork.get("summary")
                    or target_fork.get("status"),
                    "target_fork_agent_id": target_fork.get("fork_agent_id"),
                },
            )
            if updated is None:
                raise RuntimeError("handoff pending-launch update failed")
            self._record_handoff_event(
                "operator_handoff_pending_launch",
                updated,
                summary="Required target operator fork is not launched.",
            )
            return {"handoff": updated, "command": None}
        resolved_delivery = str(delivery or "auto").strip().lower()
        if resolved_delivery == "record_only":
            updated = self.store.update_operator_handoff(
                str(handoff["handoff_id"]),
                status="approved",
                expected_updated_at=handoff["updated_at"],
                delivery_status="recorded",
                delivery_evidence={
                    "phase": "record_only",
                    "delivery_mode": "record_only",
                    "requested_delivery": resolved_delivery,
                    "resolved_delivery": "record_only",
                    "delivery_status": "recorded",
                    "pane_resolved": False,
                    "delivered_to_pane": False,
                    "text_pasted": False,
                    "pasted_to_input": False,
                    "enter_sent": False,
                    "submitted_to_codex": False,
                    "agent_acknowledged": False,
                    "agent_started": False,
                    "preflight": preflight,
                },
                metadata={
                    **approval_metadata,
                    "delivery_preflight": preflight,
                },
            )
            if updated is None:
                raise RuntimeError("handoff approval update failed")
            self._mark_handoff_knowledge_turn_delivered(
                updated,
                delivery_status="recorded",
                command=None,
            )
            self._record_handoff_event(
                "operator_handoff_approved",
                updated,
                summary="Operator handoff approved without delivery.",
            )
            return {"handoff": updated, "command": None}
        attempt, command = self._deliver_handoff(
            handoff=handoff,
            target_fork=target_fork,
            delivery=resolved_delivery,
            retry_command_id=retry_command_id,
        )
        evidence = self._handoff_delivery_evidence(command)
        evidence["preflight"] = preflight
        updated = self.handoff_delivery_attempts.finish(
            attempt,
            command,
            evidence,
            {
                **approval_metadata,
                "delivery_preflight": preflight,
                "approved_by_operator_agent_id": operator_agent_id,
            },
        )
        phase = delivery_phase(command)
        if phase in {"submitted", "queued"}:
            self._mark_handoff_knowledge_turn_delivered(
                updated, delivery_status=str(command["status"]), command=command,
            )
        self._record_handoff_event(
            "operator_handoff_sent" if phase in {"submitted", "queued"} else "operator_handoff_delivery_held",
            updated,
            summary=f"Operator handoff delivery: {phase}.",
            command=command,
        )
        return {"handoff": updated, "command": command}

    @staticmethod
    def _handoff_approval_metadata(
        *,
        handoff: Mapping[str, Any],
        operator_agent_id: str,
        metadata: dict[str, Any] | None,
    ) -> dict[str, Any]:
        payload = dict(metadata or {})
        scope = handoff.get("execution_scope")
        if not isinstance(scope, Mapping) or not execution_scope_requires_manual_approval(
            scope
        ):
            return payload
        action_class = str(scope.get("action_class") or "")
        if action_class not in {
            "host_process_identity_attestation",
            "protected_provider_merge_reconciliation",
        }:
            return payload
        if payload.get("approved_by") != "agent-pbx-tui":
            raise ValueError(
                f"{action_class} requires exact Agent PBX TUI approval"
            )
        campaign_id = str(scope.get("campaign_id") or "").strip()
        workspace_digest = str(scope.get("workspace_set_digest") or "").strip()
        if not campaign_id or len(workspace_digest) != 64:
            raise ValueError(
                f"{action_class} requires campaign and workspace identity"
            )
        approval_id = str(uuid.uuid4())
        manual_approval: dict[str, Any] = {
            "approved": True,
            "method": "f8",
            "approval_id": approval_id,
            "approved_at": now_ts(),
            "campaign_id": campaign_id,
            "handoff_id": str(handoff.get("handoff_id") or ""),
            "workspace_set_digest": workspace_digest,
        }
        if action_class == "protected_provider_merge_reconciliation":
            envelope = scope.get("protected_provider_merge_envelope")
            if not isinstance(envelope, Mapping) or not envelope.get(
                "envelope_sha256"
            ):
                raise ValueError(
                    "protected-provider reconciliation requires a reviewed envelope"
                )
            manual_approval.update(
                {
                    "action_class": action_class,
                    "envelope_sha256": str(envelope["envelope_sha256"]),
                }
            )
        payload.update(
            {
                "requires_f8_approval": True,
                "approved_by": "agent-pbx-tui",
                "approved_by_operator_agent_id": operator_agent_id,
                "manual_approval": manual_approval,
            }
        )
        return payload

    def preflight_handoff_delivery(
        self,
        *,
        operator_agent_id: str,
        handoff_id: str,
        delivery: str = "auto",
    ) -> dict[str, Any]:
        handoff = self._require_handoff_for_source_operator(
            operator_agent_id=operator_agent_id,
            handoff_id=handoff_id,
        )
        handoff = self._expire_handoff_if_due(handoff)
        requested_delivery = str(delivery or "auto").strip().lower() or "auto"
        target_operator_id = str(handoff.get("target_operator_agent_id") or "").strip()
        target = self._require_agent(target_operator_id)
        if target.get("agent_type") != OPERATOR_AGENT_TYPE:
            raise ValueError("logical root operator is not registered")
        target_fork = self._existing_handoff_target_fork(handoff)
        target_metadata = target.get("metadata") if isinstance(target.get("metadata"), dict) else {}
        mode = str(target_metadata.get("pbx_mode") or "report").strip().lower()
        resolved_delivery = requested_delivery
        if resolved_delivery == "auto":
            resolved_delivery = "queue" if mode == NOHUP_MODE else "tmux"
        kb_context = None
        metadata = handoff.get("metadata") if isinstance(handoff.get("metadata"), dict) else {}
        if isinstance(metadata.get("kb_context"), dict):
            kb_context = metadata["kb_context"]
        base = {
            "handoff_id": str(handoff.get("handoff_id") or ""),
            "operator_agent_id": operator_agent_id,
            "target_operator_agent_id": target_operator_id,
            "target_caller_agent_id": str(handoff.get("target_caller_agent_id") or "")
            or None,
            "checked_at": now_ts(),
            "requested_delivery": requested_delivery,
            "resolved_delivery": resolved_delivery,
            "ok": False,
            "delivery_possible": False,
            "status": "failed",
            "reason": None,
            "retryable": False,
            "target": self._delivery_target_payload(target),
            "target_fork": self._delivery_fork_payload(target_fork)
            if target_fork is not None
            else None,
            "pane": None,
            "warnings": [],
            "kb_context": kb_context,
            "metadata": {},
        }
        if str(handoff.get("status") or "") == "expired":
            return {
                **base,
                "status": "expired",
                "reason": "handoff has expired",
                "retryable": False,
            }
        if str(handoff.get("status") or "") in HANDOFF_TERMINAL_STATUSES:
            return {
                **base,
                "status": "terminal",
                "reason": "handoff is already terminal",
                "retryable": False,
            }
        if (
            str(handoff.get("target_caller_agent_id") or "").strip()
            and target_fork is None
        ):
            return {
                **base,
                "status": "pending_launch",
                "reason": "required target operator fork would be created on approval",
                "retryable": True,
            }
        if target_fork is not None and not self._handoff_target_fork_ready(target_fork):
            return {
                **base,
                "status": "pending_launch",
                "reason": target_fork.get("summary")
                or target_fork.get("status")
                or "required target operator fork is not launched",
                "retryable": True,
            }
        if resolved_delivery == "record_only":
            return {
                **base,
                "ok": True,
                "delivery_possible": True,
                "status": "ready",
                "reason": None,
            }
        if resolved_delivery == "queue":
            return {
                **base,
                "ok": True,
                "delivery_possible": True,
                "status": "ready",
                "reason": None,
                "metadata": {"target_pbx_mode": mode},
            }
        if resolved_delivery != "tmux":
            return {
                **base,
                "status": "failed",
                "reason": "delivery must be auto, queue, tmux, or record_only",
                "retryable": False,
            }
        pane_result = self._preflight_tmux_target(target)
        return {
            **base,
            "ok": bool(pane_result.get("ok")),
            "delivery_possible": bool(pane_result.get("ok")),
            "status": "ready" if pane_result.get("ok") else "failed",
            "reason": pane_result.get("reason"),
            "retryable": bool(pane_result.get("retryable")),
            "pane": pane_result.get("pane"),
            "warnings": pane_result.get("warnings") or [],
            "metadata": {
                "target_pbx_mode": mode,
                **(
                    pane_result.get("metadata")
                    if isinstance(pane_result.get("metadata"), dict)
                    else {}
                ),
            },
        }

    def ack_handoff(
        self,
        *,
        operator_agent_id: str,
        handoff_id: str,
        status: str = "acknowledged",
        summary: str,
        detail: str | None = None,
        artifact_bundle: list[Any] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        handoff = self._require_handoff_for_participant(
            operator_agent_id=operator_agent_id,
            handoff_id=handoff_id,
        )
        normalized_status = self._normalize_handoff_status(status)
        if normalized_status not in {
            "acknowledged",
            "running",
            "blocked",
            "failed",
            "complete",
            "completed",
            "expired",
            "canceled",
            "cancelled",
        }:
            raise ValueError("ack status must be acknowledged, running, or terminal")
        evidence = dict(handoff.get("delivery_evidence") or {})
        evidence["agent_acknowledged"] = True
        if normalized_status == "running":
            evidence["agent_started"] = True
        updated = self.store.update_operator_handoff(
            str(handoff["handoff_id"]),
            status=normalized_status,
            summary=summary,
            artifact_bundle=artifact_bundle if artifact_bundle is not None else None,
            delivery_evidence=evidence,
            metadata={
                **(metadata or {}),
                "acknowledged_by_operator_agent_id": operator_agent_id,
                "ack_detail": detail or "",
            },
            acknowledge=True,
            start=normalized_status == "running",
            complete=normalized_status in HANDOFF_TERMINAL_STATUSES,
        )
        if updated is None:
            raise RuntimeError("handoff ack update failed")
        self._record_handoff_event(
            "operator_handoff_acknowledged",
            updated,
            summary=summary,
        )
        return self._deliver_terminal_completion_if_needed(updated)

    def update_handoff(
        self,
        *,
        operator_agent_id: str,
        handoff_id: str,
        status: str,
        summary: str,
        detail: str | None = None,
        artifact_bundle: list[Any] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        handoff = self._require_handoff_for_participant(
            operator_agent_id=operator_agent_id,
            handoff_id=handoff_id,
        )
        normalized_status = self._normalize_handoff_status(status)
        evidence = dict(handoff.get("delivery_evidence") or {})
        if normalized_status in {"acknowledged", "running"}:
            evidence["agent_acknowledged"] = True
        if normalized_status == "running":
            evidence["agent_started"] = True
        updated = self.store.update_operator_handoff(
            str(handoff["handoff_id"]),
            status=normalized_status,
            summary=summary,
            artifact_bundle=artifact_bundle if artifact_bundle is not None else None,
            delivery_evidence=evidence,
            metadata={
                **(metadata or {}),
                "updated_by_operator_agent_id": operator_agent_id,
                "update_detail": detail or "",
            },
            acknowledge=normalized_status in {"acknowledged", "running"},
            start=normalized_status == "running",
            complete=normalized_status in HANDOFF_TERMINAL_STATUSES,
        )
        if updated is None:
            raise RuntimeError("handoff status update failed")
        self._record_handoff_event(
            f"operator_handoff_{normalized_status}",
            updated,
            summary=summary,
        )
        return self._deliver_terminal_completion_if_needed(updated)

    def list_handoff_completion_deliveries(
        self,
        *,
        recipient_agent_id: str | None = None,
        source_operator_agent_id: str | None = None,
        delivery_status: str | None = None,
        unacknowledged_only: bool = False,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        return self.store.list_operator_handoff_completion_deliveries(
            recipient_agent_id=recipient_agent_id,
            source_operator_agent_id=source_operator_agent_id,
            delivery_status=delivery_status,
            unacknowledged_only=unacknowledged_only,
            limit=limit,
        )

    def list_handoff_completion_deliveries_for_operator(
        self,
        *,
        operator_agent_id: str,
        delivery_status: str | None = None,
        unacknowledged_only: bool = True,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """List only receipts visible to the requesting root or exact fork."""

        operator = self._require_operator(operator_agent_id)
        logical_operator_id = self._logical_operator_agent_id(operator)
        if operator_agent_id == logical_operator_id:
            return self.store.list_operator_handoff_completion_deliveries(
                source_operator_agent_id=logical_operator_id,
                delivery_status=delivery_status,
                unacknowledged_only=unacknowledged_only,
                limit=limit,
            )
        return self.store.list_operator_handoff_completion_deliveries(
            recipient_agent_id=operator_agent_id,
            delivery_status=delivery_status,
            unacknowledged_only=unacknowledged_only,
            limit=limit,
        )

    def acknowledge_handoff_completion(
        self,
        *,
        operator_agent_id: str,
        completion_delivery_id: str,
    ) -> dict[str, Any]:
        self._require_operator(operator_agent_id)
        delivery = self.store.get_operator_handoff_completion_delivery(
            completion_delivery_id
        )
        if delivery is None:
            raise ValueError("handoff completion delivery not found")
        if str(delivery.get("recipient_agent_id") or "") != operator_agent_id:
            raise ValueError("handoff completion delivery belongs to another operator")
        acknowledged = self.store.acknowledge_operator_handoff_completion_delivery(
            completion_delivery_id,
            acknowledged_by=operator_agent_id,
        )
        if acknowledged is None:
            raise RuntimeError("handoff completion acknowledgement failed")
        self._record_completion_delivery_event(
            "operator_handoff_completion_acknowledged",
            acknowledged,
        )
        return acknowledged

    def retry_handoff_completion_delivery(
        self,
        *,
        operator_agent_id: str,
        completion_delivery_id: str,
    ) -> dict[str, Any]:
        delivery = self.store.get_operator_handoff_completion_delivery(
            completion_delivery_id
        )
        if delivery is None:
            raise ValueError("handoff completion delivery not found")
        allowed = {
            str(delivery.get("recipient_agent_id") or ""),
            str(delivery.get("source_operator_agent_id") or ""),
            str(delivery.get("target_operator_agent_id") or ""),
        }
        operator = self._require_operator(operator_agent_id)
        logical_operator_id = self._logical_operator_agent_id(operator)
        if operator_agent_id not in allowed and logical_operator_id not in allowed:
            raise ValueError("handoff completion delivery belongs to other operators")
        return self._attempt_handoff_completion_delivery(delivery)

    def _deliver_terminal_completion_if_needed(
        self,
        handoff: dict[str, Any],
    ) -> dict[str, Any]:
        if str(handoff.get("status") or "").lower() not in HANDOFF_TERMINAL_STATUSES:
            return handoff
        delivery = handoff.get("completion_delivery")
        if not isinstance(delivery, dict):
            return handoff
        if (
            int(delivery.get("attempt_count") or 0) == 0
            and delivery.get("last_attempt_at") is None
        ):
            self._record_completion_delivery_event(
                "operator_handoff_completion_created",
                delivery,
            )
        handoff["completion_delivery"] = self._attempt_handoff_completion_delivery(
            delivery
        )
        return handoff

    def _attempt_handoff_completion_delivery(
        self,
        delivery: dict[str, Any],
    ) -> dict[str, Any]:
        current_status = str(delivery.get("delivery_status") or "pending").lower()
        if current_status in {"sent", "acknowledged"}:
            return delivery
        completion_delivery_id = str(delivery["completion_delivery_id"])
        recipient_agent_id = str(delivery.get("recipient_agent_id") or "")
        try:
            recipient = self._require_agent(recipient_agent_id)
        except ValueError as exc:
            pending = self.store.update_operator_handoff_completion_delivery(
                completion_delivery_id,
                delivery_status="pending",
                last_error=str(exc),
                attempted=True,
            )
            assert pending is not None
            self._record_completion_delivery_event(
                "operator_handoff_completion_pending",
                pending,
            )
            return pending

        mode = str((recipient.get("metadata") or {}).get("pbx_mode") or "report").lower()
        resolved = "queue" if mode == NOHUP_MODE else "tmux"
        if resolved == "tmux":
            metadata = (
                recipient.get("metadata")
                if isinstance(recipient.get("metadata"), dict)
                else {}
            )
            has_exact_target = bool(
                self.store.get_tmux_runtime_mapping(recipient_agent_id)
                or str(metadata.get("tmux_pane_id") or "").strip()
            )
            if not has_exact_target:
                pending = self.store.update_operator_handoff_completion_delivery(
                    completion_delivery_id,
                    delivery_mode="tmux",
                    delivery_status="pending",
                    last_error=(
                        "completion recipient has no exact managed tmux mapping or "
                        "recorded pane; review the durable receipt in Agent PBX"
                    ),
                    attempted=True,
                )
                assert pending is not None
                self._record_completion_delivery_event(
                    "operator_handoff_completion_pending",
                    pending,
                )
                return pending
        message = self._handoff_completion_message(delivery)
        payload = {
            "message": message,
            "source": "operator_handoff_completion",
            "completion_delivery_id": completion_delivery_id,
            "handoff_id": delivery.get("handoff_id"),
            "handoff_version": delivery.get("handoff_version"),
            "source_operator_agent_id": delivery.get("source_operator_agent_id"),
            "source_operator_fork_id": delivery.get("source_operator_fork_id"),
            "target_operator_agent_id": delivery.get("target_operator_agent_id"),
            "terminal_status": delivery.get("terminal_status"),
            "requested_delivery": "auto",
            "resolved_delivery": resolved,
            "delivery_mode": resolved,
        }
        try:
            if resolved == "queue":
                command = self.store.create_command(
                    CommandCreateRequest(
                        agent_id=recipient_agent_id,
                        type="send_input",
                        payload=payload,
                    )
                )
            else:
                delivery_target = self._send_tmux_text(recipient, message)
                pane = delivery_target.pane
                payload.update(
                    {
                        "tmux_pane_id": pane.pane_id,
                        "tmux_target": pane.target_label,
                        "tmux_target_command": pane.current_command,
                        "tmux_target_title": pane.title,
                        "tmux_target_cwd": pane.cwd,
                        "tmux_target_window": pane.window_name,
                        "tmux_target_codex_like": delivery_target.codex_like_target,
                        "tmux_target_codex_detection": delivery_target.codex_detection,
                        "tmux_target_mode_cleared": delivery_target.pane_mode_cleared,
                    }
                )
                command = self.store.create_command(
                    CommandCreateRequest(
                        agent_id=recipient_agent_id,
                        type="send_input",
                        payload=payload,
                    ),
                    status="sent",
                )
        except Exception as exc:  # noqa: BLE001 - preserve completed handoff state.
            failed = self.store.update_operator_handoff_completion_delivery(
                completion_delivery_id,
                delivery_mode=resolved,
                delivery_status="failed",
                last_error=str(exc),
                attempted=True,
            )
            assert failed is not None
            self._record_completion_delivery_event(
                "operator_handoff_completion_failed",
                failed,
            )
            return failed

        sent = self.store.update_operator_handoff_completion_delivery(
            completion_delivery_id,
            delivery_mode=resolved,
            delivery_status="sent",
            command_id=str(command.get("command_id") or "") or None,
            last_error=None,
            attempted=True,
            metadata={
                "command_status": command.get("status"),
                "tmux_pane_id": payload.get("tmux_pane_id"),
                "tmux_target": payload.get("tmux_target"),
            },
        )
        assert sent is not None
        self._record_completion_delivery_event(
            "operator_handoff_completion_sent",
            sent,
        )
        return sent

    @staticmethod
    def _handoff_completion_message(delivery: Mapping[str, Any]) -> str:
        artifacts = [
            str(item)[:80]
            for item in delivery.get("artifact_kinds") or []
            if str(item).strip()
        ][:20]
        return "\n".join(
            [
                "Operator handoff completed",
                "",
                f"Completion receipt: {delivery.get('completion_delivery_id')}",
                f"Handoff: {delivery.get('handoff_id')}",
                f"Target: {delivery.get('target_operator_agent_id')}",
                f"Status: {delivery.get('terminal_status')}",
                f"Summary: {str(delivery.get('summary') or '')[:1000]}",
                "Artifacts: " + (", ".join(artifacts) if artifacts else "none"),
                f"Artifact digest: {delivery.get('artifact_bundle_digest')}",
                "",
                "Retrieve the authoritative record with pbx_operator_get_handoff.",
                "Acknowledge this receipt with pbx_operator_ack_handoff_completion after review.",
            ]
        )

    def _record_completion_delivery_event(
        self,
        event_type: str,
        delivery: Mapping[str, Any],
    ) -> None:
        payload = {
            "agent_id": delivery.get("recipient_agent_id"),
            "completion_delivery_id": delivery.get("completion_delivery_id"),
            "handoff_id": delivery.get("handoff_id"),
            "handoff_version": delivery.get("handoff_version"),
            "source_operator_agent_id": delivery.get("source_operator_agent_id"),
            "source_operator_fork_id": delivery.get("source_operator_fork_id"),
            "recipient_agent_id": delivery.get("recipient_agent_id"),
            "target_operator_agent_id": delivery.get("target_operator_agent_id"),
            "terminal_status": delivery.get("terminal_status"),
            "delivery_status": delivery.get("delivery_status"),
            "command_id": delivery.get("command_id"),
        }
        self.store.append_event(
            event_type,
            payload,
            str(delivery.get("completion_delivery_id") or ""),
        )

    def cancel_handoff(
        self,
        *,
        operator_agent_id: str,
        handoff_id: str,
        reason: str,
        detail: str | None = None,
        superseded_by_handoff_ids: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Withdraw one source-owned handoff with no proven terminal input."""

        handoff = self._require_handoff_for_source_operator(
            operator_agent_id=operator_agent_id,
            handoff_id=handoff_id,
        )
        normalized_reason = str(reason or "").strip().lower()
        if normalized_reason not in HANDOFF_CANCEL_REASONS:
            raise ValueError("handoff cancellation reason is invalid")
        normalized_detail = str(detail or "").strip()
        if normalized_reason == "other" and not normalized_detail:
            raise ValueError("handoff cancellation detail is required for reason other")
        replacement_ids = list(
            dict.fromkeys(
                str(value or "").strip()
                for value in superseded_by_handoff_ids or []
                if str(value or "").strip()
            )
        )
        if len(replacement_ids) > 20:
            raise ValueError("handoff cancellation accepts at most 20 replacement IDs")
        if handoff_id in replacement_ids:
            raise ValueError("handoff cannot supersede itself")
        if normalized_reason == "superseded" and not replacement_ids:
            raise ValueError("superseded handoff cancellation requires replacement IDs")

        current_status = str(handoff.get("status") or "").strip().lower()
        if current_status in {"canceled", "cancelled"}:
            handoff_metadata = handoff.get("metadata")
            cancellation = (
                handoff_metadata.get("cancellation", {})
                if isinstance(handoff_metadata, dict)
                else {}
            )
            previous_status = (
                str(cancellation.get("previous_status") or "unknown")
                if isinstance(cancellation, dict)
                else "unknown"
            )
            return {
                "handoff": handoff,
                "previous_status": previous_status,
                "idempotent": True,
            }
        handoff = self._expire_handoff_if_due(handoff)
        current_status = str(handoff.get("status") or "").strip().lower()
        if current_status not in HANDOFF_CANCELABLE_STATUSES:
            raise ValueError(
                "handoff cannot be canceled after delivery or execution; "
                f"current status is {current_status or 'unknown'}"
            )
        if (
            handoff.get("acknowledged_at") is not None
            or handoff.get("started_at") is not None
        ):
            raise ValueError("handoff delivery has already started and cannot be canceled")

        logical_operator_id = str(handoff.get("logical_operator_agent_id") or "")
        for replacement_id in replacement_ids:
            replacement = self._require_handoff(replacement_id)
            if str(replacement.get("logical_operator_agent_id") or "") != logical_operator_id:
                raise ValueError(
                    f"replacement handoff {replacement_id} belongs to a different operator"
                )
            replacement_status = str(replacement.get("status") or "").strip().lower()
            if replacement_status in HANDOFF_INVALID_REPLACEMENT_STATUSES:
                raise ValueError(
                    f"replacement handoff {replacement_id} is not active or successful"
                )

        canceled_at = now_ts()
        cancellation = {
            "reason": normalized_reason,
            "detail": normalized_detail,
            "canceled_by": operator_agent_id,
            "source_operator_agent_id": logical_operator_id,
            "previous_status": current_status,
            "superseded_by_handoff_ids": replacement_ids,
            "source": "operator-handoff-cancel",
            "canceled_at": canceled_at,
        }
        summary = f"Canceled before delivery: {normalized_reason.replace('_', ' ')}."
        updated = self.store.cancel_operator_handoff(
            handoff_id,
            logical_operator_agent_id=logical_operator_id,
            expected_status=current_status,
            summary=summary,
            cancellation=cancellation,
            metadata=metadata or {},
        )
        if updated is None:
            latest = self._require_handoff(handoff_id)
            latest_status = str(latest.get("status") or "unknown")
            if latest_status in {"canceled", "cancelled"}:
                latest_metadata = latest.get("metadata")
                latest_cancellation = (
                    latest_metadata.get("cancellation", {})
                    if isinstance(latest_metadata, dict)
                    else {}
                )
                return {
                    "handoff": latest,
                    "previous_status": str(
                        latest_cancellation.get("previous_status") or "unknown"
                    ),
                    "idempotent": True,
                }
            raise ValueError(
                "handoff delivery state changed before cancellation; "
                f"current status is {latest_status}"
            )
        self._record_handoff_event(
            "operator_handoff_canceled",
            updated,
            summary=updated["summary"],
            extra={
                "previous_status": current_status,
                "reason": normalized_reason,
                "canceled_by": operator_agent_id,
                "superseded_by_handoff_ids": replacement_ids,
            },
        )
        return {
            "handoff": updated,
            "previous_status": current_status,
            "idempotent": False,
        }

    def start_campaign(
        self,
        *,
        operator_agent_id: str,
        title: str,
        objective: str,
        criteria: list[str],
        assignments: list[OperatorAssignmentCreate | dict[str, Any]],
        delivery: str = "auto",
        campaign_id: str | None = None,
        origin: dict[str, Any] | None = None,
        expected_caller_sessions: Mapping[str, str] | None = None,
        before_send: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        operator = self._require_operator(operator_agent_id)
        logical_operator_id = self._logical_operator_agent_id(operator)
        assignment_payloads = [
            self._assignment_payload(assignment) for assignment in assignments
        ]
        if not assignment_payloads:
            raise ValueError("campaign requires at least one assignment")
        for assignment in assignment_payloads:
            self._require_caller(str(assignment["target_agent_id"]))
        if any(
            assignment["delivery_topology"] == "direct_caller"
            for assignment in assignment_payloads
        ):
            self._require_root_operator(operator_agent_id)

        campaign = self.store.create_operator_campaign(
            operator_agent_id=logical_operator_id,
            title=title,
            objective=objective,
            criteria=criteria,
            assignments=assignment_payloads,
            campaign_id=campaign_id,
            origin=origin,
        )
        for assignment in campaign["assignments"]:
            message = self._initial_assignment_message(
                campaign=campaign,
                assignment=assignment,
            )
            topology = str(
                assignment.get("delivery_topology") or "operator_fork"
            )
            direct_delivery: dict[str, Any] | None = None
            try:
                if topology == "direct_caller":
                    direct_delivery = self.deliver_direct_caller_message(
                        operator_agent_id=operator_agent_id,
                        target_caller_agent_id=assignment["target_agent_id"],
                        message=message,
                        purpose=f"Campaign assignment: {campaign['title']}",
                        delivery=delivery,
                        expected_codex_session_id=(expected_caller_sessions or {}).get(
                            assignment["target_agent_id"]
                        ),
                        before_send=before_send,
                        metadata={
                            "campaign_id": campaign["campaign_id"],
                            "assignment_id": assignment["assignment_id"],
                            "delivery_topology": topology,
                        },
                    )
                    command = direct_delivery["command"]
                else:
                    command = self._deliver(
                        operator_agent_id=operator_agent_id,
                        campaign_id=campaign["campaign_id"],
                        target_agent_id=assignment["target_agent_id"],
                        message=message,
                        assignment_id=assignment["assignment_id"],
                        delivery=delivery,
                        source=START_SOURCE,
                        operator_fork_id=assignment.get("operator_fork_id"),
                        fork_track_id=assignment.get("fork_track_id"),
                    )
            except IdleTargetDeliveryError as exc:
                result = exc.result.public_dict()
                command = self.store.get_command(exc.result.command_id)
                payload = command["payload"] if command else {}
                retryable = (
                    topology == "operator_fork"
                    and payload.get("source") == START_SOURCE
                    and payload.get("operator_fork_id")
                    and proved_pre_paste(result)
                )
                self.store.update_operator_assignment(
                    assignment["assignment_id"],
                    state="waiting" if retryable else "blocked",
                    last_command_id=exc.result.command_id,
                    operator_fork_id=payload.get("operator_fork_id"),
                    fork_track_id=payload.get("fork_track_id"),
                    complete=not retryable,
                )
                self.store.add_operator_campaign_event(
                    campaign_id=campaign["campaign_id"],
                    assignment_id=assignment["assignment_id"],
                    operator_agent_id=operator_agent_id,
                    target_agent_id=assignment["target_agent_id"],
                    event_type="dispatch_failed",
                    summary=f"Dispatch failed for {assignment['target_agent_id']}",
                    detail={
                        "error": str(exc),
                        "delivery": delivery,
                        "delivery_error": result,
                        "pre_paste_retry_candidate": bool(retryable),
                        "payload_sha256": payload.get("message_sha256"),
                        "operator_fork_id": payload.get("operator_fork_id"),
                        "fork_agent_id": payload.get("fork_agent_id"),
                    },
                    command_id=exc.result.command_id,
                )
                continue
            except Exception as exc:  # noqa: BLE001 - delivery failure becomes state.
                self.store.update_operator_assignment(
                    assignment["assignment_id"],
                    state="blocked",
                    complete=True,
                )
                self.store.add_operator_campaign_event(
                    campaign_id=campaign["campaign_id"],
                    assignment_id=assignment["assignment_id"],
                    operator_agent_id=operator_agent_id,
                    target_agent_id=assignment["target_agent_id"],
                    event_type="dispatch_failed",
                    summary=f"Dispatch failed for {assignment['target_agent_id']}",
                    detail={"error": str(exc), "delivery": delivery},
                )
                continue
            state = "sent" if command["status"] == "sent" else "waiting"
            self._append_command_delivery_event(
                command,
                campaign_id=campaign["campaign_id"],
                assignment_id=assignment["assignment_id"],
            )
            self.store.update_operator_assignment(
                assignment["assignment_id"],
                state=state,
                last_command_id=command["command_id"],
                operator_fork_id=command["payload"].get("operator_fork_id"),
                fork_track_id=command["payload"].get("fork_track_id"),
            )
            fork_agent_id = command["payload"].get("fork_agent_id")
            dispatch_target = (
                f"{assignment['target_agent_id']} via {fork_agent_id}"
                if fork_agent_id
                else str(assignment["target_agent_id"])
            )
            self.store.add_operator_campaign_event(
                campaign_id=campaign["campaign_id"],
                assignment_id=assignment["assignment_id"],
                operator_agent_id=operator_agent_id,
                target_agent_id=assignment["target_agent_id"],
                event_type="assignment_dispatched",
                summary=f"Assignment dispatched to {dispatch_target}",
                detail={
                    "delivery_status": command["status"],
                    "payload_sha256": command["payload"].get("message_sha256"),
                    "delivery": delivery,
                    "delivery_topology": topology,
                    "direct_delivery_id": (
                        direct_delivery["delivery"]["delivery_id"]
                        if direct_delivery is not None
                        else None
                    ),
                    "operator_fork_id": command["payload"].get("operator_fork_id"),
                    "fork_agent_id": fork_agent_id,
                    "fork_track_id": command["payload"].get("fork_track_id"),
                },
                command_id=command["command_id"],
            )
        self.store.reconcile_operator_campaign_terminal_state(
            str(campaign["campaign_id"])
        )
        self.store.append_event(
            "operator_campaign_started",
            {
                "campaign_id": campaign["campaign_id"],
                "operator_agent_id": operator_agent_id,
                "logical_operator_agent_id": logical_operator_id,
                "assignment_count": len(assignment_payloads),
            },
            campaign["campaign_id"],
        )
        return self.campaign_status(campaign_id=campaign["campaign_id"])[0]

    def act_on_assignment_delivery(
        self,
        *,
        campaign_id: str,
        assignment_id: str,
        request: OperatorAssignmentDeliveryRequest,
        authenticated_recipient_session_id: str | None = None,
    ) -> dict[str, Any]:
        if request.action == "human_ack":
            self._require_operator(request.operator_agent_id)
        else:
            self._require_root_operator(request.operator_agent_id)
        campaign = self._require_campaign(campaign_id)
        assignment = self.store.get_operator_campaign_assignment(assignment_id)
        if assignment is None or assignment["campaign_id"] != campaign_id:
            raise ValueError("assignment not found for campaign")
        message = self._initial_assignment_message(campaign=campaign, assignment=assignment)
        if hashlib.sha256(message.encode("utf-8")).hexdigest() != request.payload_sha256:
            raise ValueError("current assignment delivery payload does not match the original")
        if request.action == "retry":
            fork = self.store.get_operator_fork(request.operator_fork_id)
            if fork is None or str(fork.get("status") or "").lower() not in FORK_READY_STATUSES:
                raise ValueError("assignment delivery fork is unavailable")
        claim = self.assignment_delivery_receipts.record_or_reserve(
            campaign_id, assignment_id, request,
            authenticated_recipient_session_id=authenticated_recipient_session_id,
        )
        if request.action != "retry":
            return claim
        result = self.idle_target_delivery.deliver(IdleTargetDeliveryRequest(
            request_id=claim["request_id"],
            entity_id=request.recipient_agent_id,
            message=message,
            requested_delivery="tmux",
            source=RETRY_SOURCE,
            payload={"campaign_id": campaign_id, "assignment_id": assignment_id,
                     "operator_fork_id": request.operator_fork_id,
                     "original_command_id": request.original_command_id},
            expected_target_sha256=claim["automation"]["target_identity_sha256"],
            before_send=lambda: self.assignment_delivery_receipts.retry_is_current(claim),
        ))
        return self.assignment_delivery_receipts.settle_retry(
            claim, request.operator_agent_id, result.public_dict(),
        )

    def send_followup(
        self,
        *,
        operator_agent_id: str,
        campaign_id: str | None,
        target_agent_id: str,
        message: str,
        assignment_id: str | None = None,
        operator_fork_id: str | None = None,
        fork_track_id: str | None = None,
        delivery: str = "auto",
        delivery_request_id: str | None = None,
        delivery_topology: str | None = None,
    ) -> dict[str, Any]:
        operator = self._require_operator(operator_agent_id)
        campaign = self._require_campaign_for_operator(campaign_id, operator)
        assignment = self._resolve_assignment(
            campaign_id,
            target_agent_id=target_agent_id,
            assignment_id=assignment_id,
        )
        initial_message = self._initial_assignment_message(campaign=campaign, assignment=assignment)
        if message.strip() == initial_message.strip() or self.assignment_delivery_receipts.is_original_payload(
            campaign_id, assignment["assignment_id"], hashlib.sha256(message.strip().encode("utf-8")).hexdigest(),
        ):
            raise ValueError("initial assignment delivery requires the guarded retry action")
        if not self.assignment_delivery_receipts.followup_is_available(campaign_id, assignment["assignment_id"]):
            raise ValueError("assignment delivery retry is in flight or unresolved")
        topology = str(assignment.get("delivery_topology") or "operator_fork")
        requested_topology = str(delivery_topology or topology).strip().lower()
        if requested_topology != topology:
            raise ValueError("campaign follow-up cannot change assignment delivery topology")
        direct_delivery: dict[str, Any] | None = None
        if topology == "direct_caller":
            if operator_fork_id or fork_track_id:
                raise ValueError("direct_caller follow-up cannot target an operator fork")
            direct_delivery = self.deliver_direct_caller_message(
                operator_agent_id=operator_agent_id,
                target_caller_agent_id=target_agent_id,
                message=message,
                purpose=f"Campaign follow-up: {campaign['title']}",
                delivery=delivery,
                metadata={
                    "campaign_id": campaign_id,
                    "assignment_id": assignment["assignment_id"],
                    "delivery_topology": topology,
                    "delivery_request_id": delivery_request_id,
                },
            )
            command = direct_delivery["command"]
        else:
            command = self._deliver(
                operator_agent_id=operator_agent_id,
                campaign_id=campaign_id,
                target_agent_id=target_agent_id,
                message=message,
                assignment_id=assignment["assignment_id"],
                delivery=delivery,
                source="operator_campaign_followup",
                operator_fork_id=operator_fork_id or assignment.get("operator_fork_id"),
                fork_track_id=fork_track_id or assignment.get("fork_track_id"),
                delivery_request_id=delivery_request_id,
            )
        self._append_command_delivery_event(
            command,
            campaign_id=campaign_id,
            assignment_id=assignment["assignment_id"],
        )
        self.assignment_delivery_receipts.link_followup(assignment["assignment_id"], command)
        fork_agent_id = command["payload"].get("fork_agent_id")
        dispatch_target = (
            f"{target_agent_id} via {fork_agent_id}" if fork_agent_id else target_agent_id
        )
        self.store.add_operator_campaign_event(
            campaign_id=campaign_id,
            assignment_id=assignment["assignment_id"],
            operator_agent_id=operator_agent_id,
            target_agent_id=target_agent_id,
            event_type="followup_sent",
            summary=f"Follow-up sent to {dispatch_target}",
            detail={
                "delivery_status": command["status"],
                "delivery": delivery,
                "delivery_topology": topology,
                "direct_delivery_id": (
                    direct_delivery["delivery"]["delivery_id"]
                    if direct_delivery is not None
                    else None
                ),
                "operator_fork_id": command["payload"].get("operator_fork_id"),
                "fork_agent_id": fork_agent_id,
                "fork_track_id": command["payload"].get("fork_track_id"),
            },
            command_id=command["command_id"],
        )
        return command

    def route_review_escalation(
        self,
        *,
        operator_agent_id: str,
        review_fork_id: str,
        message: str,
        route: str = "primary_idle_edit_fork",
        campaign_id: str | None = None,
        assignment_id: str | None = None,
        delivery: str = "auto",
    ) -> dict[str, Any]:
        operator = self._require_operator(operator_agent_id)
        logical_operator_id = self._logical_operator_agent_id(operator)
        review_fork = (
            self.store.get_operator_fork(review_fork_id)
            or self.store.get_operator_fork_for_agent(review_fork_id)
        )
        if review_fork is None:
            raise ValueError("review_fork_id not found")
        if str(review_fork.get("logical_operator_agent_id") or "") != logical_operator_id:
            raise ValueError("review_fork_id belongs to a different operator")
        target_agent_id = str(review_fork.get("source_caller_agent_id") or "").strip()
        source_session_id = str(review_fork.get("source_codex_session_id") or "").strip()
        if not target_agent_id or not source_session_id:
            raise ValueError("review fork is missing source caller/session metadata")
        resolved_route = str(route or "primary_idle_edit_fork").strip().lower()
        if resolved_route not in REVIEW_ESCALATION_ROUTES:
            raise ValueError(
                "route must be primary_idle_edit_fork, root_operator, or new_write_operator"
            )
        if campaign_id:
            self._require_campaign_for_operator(campaign_id, operator)
        routed_message = self._review_escalation_message(
            review_fork=review_fork,
            message=message,
            route=resolved_route,
        )
        if resolved_route == "primary_idle_edit_fork":
            edit_fork = self.store.get_operator_fork_for_source(
                logical_operator_agent_id=logical_operator_id,
                source_caller_agent_id=target_agent_id,
                source_codex_session_id=source_session_id,
                fork_track_id=DEFAULT_FORK_TRACK_ID,
            )
            if edit_fork is None:
                raise ValueError("primary edit fork is not available")
            if self._operator_fork_has_active_assignment(edit_fork):
                raise ValueError(
                    "primary edit fork is not idle; route to root_operator or new_write_operator"
                )
            command = self._deliver(
                operator_agent_id=operator_agent_id,
                campaign_id=campaign_id,
                target_agent_id=target_agent_id,
                message=routed_message,
                assignment_id=assignment_id,
                delivery=delivery,
                source="operator_review_escalation",
                operator_fork_id=str(edit_fork["operator_fork_id"]),
                fork_track_id=DEFAULT_FORK_TRACK_ID,
            )
        else:
            root_message = routed_message
            if resolved_route == "new_write_operator":
                root_message = (
                    routed_message
                    + "\n\nRequested route: create a separate write-capable root "
                    "operator/fork for this work if parallel source edits are required."
                )
            command = self._deliver_root_operator_message(
                operator_agent_id=operator_agent_id,
                logical_operator_id=logical_operator_id,
                message=root_message,
                delivery=delivery,
                payload={
                    "source": "operator_review_escalation",
                    "campaign_id": campaign_id,
                    "assignment_id": assignment_id,
                    "operator_agent_id": operator_agent_id,
                    "review_fork_id": review_fork["operator_fork_id"],
                    "review_fork_agent_id": review_fork["fork_agent_id"],
                    "target_agent_id": target_agent_id,
                    "route": resolved_route,
                },
            )
        self._record_review_escalation_event(
            operator_agent_id=operator_agent_id,
            campaign_id=campaign_id,
            assignment_id=assignment_id,
            target_agent_id=target_agent_id,
            review_fork=review_fork,
            route=resolved_route,
            command=command,
        )
        return command

    def request_project_spawn(
        self,
        *,
        operator_agent_id: str,
        review_fork_id: str,
        project_name: str,
        instructions: str,
        mode: str = "empty",
        target_slug: str | None = None,
        campaign_id: str | None = None,
        assignment_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        operator = self._require_operator(operator_agent_id)
        logical_operator_id = self._logical_operator_agent_id(operator)
        review_fork = (
            self.store.get_operator_fork(review_fork_id)
            or self.store.get_operator_fork_for_agent(review_fork_id)
        )
        if review_fork is None:
            raise ValueError("review_fork_id not found")
        if str(review_fork.get("logical_operator_agent_id") or "") != logical_operator_id:
            raise ValueError("review_fork_id belongs to a different operator")
        if str(review_fork.get("fork_purpose") or "").strip().lower() != REVIEW_FORK_PURPOSE:
            raise ValueError("project spawn requests must come from a review fork")
        if str(review_fork.get("access_mode") or "").strip().lower() != REVIEW_FORK_ACCESS_MODE:
            raise ValueError("project spawn requests require review_readonly access")
        source_caller_agent_id = str(review_fork.get("source_caller_agent_id") or "").strip()
        source_cwd = str(
            review_fork.get("source_cwd")
            or (review_fork.get("metadata") or {}).get("source_cwd")
            or ""
        ).strip()
        if not source_caller_agent_id or not source_cwd:
            raise ValueError("review fork is missing source caller/cwd metadata")
        resolved_mode = str(mode or "empty").strip().lower()
        if resolved_mode not in PROJECT_SPAWN_MODES:
            raise ValueError("mode must be empty or clone_source")
        if campaign_id:
            self._require_campaign_for_operator(campaign_id, operator)
        preflight = validate_project_spawn_preflight(
            source_cwd,
            project_name,
            mode=resolved_mode,
            target_slug=target_slug,
            metadata=metadata,
        )
        request = self.store.create_operator_project_spawn_request(
            logical_operator_agent_id=logical_operator_id,
            operator_agent_id=operator_agent_id,
            review_fork_id=str(review_fork["operator_fork_id"]),
            review_fork_agent_id=str(review_fork["fork_agent_id"]),
            source_caller_agent_id=source_caller_agent_id,
            source_cwd=str(preflight.source_path),
            target_parent=str(preflight.target_parent),
            target_slug=preflight.target_slug,
            target_path=str(preflight.target_path),
            project_name=project_name,
            mode=resolved_mode,
            instructions=instructions,
            campaign_id=campaign_id,
            assignment_id=assignment_id,
            metadata={
                **(metadata or {}),
                "preflight": preflight.public_dict(),
                "requested_by": str(review_fork["fork_agent_id"]),
                "review_fork_id": str(review_fork["operator_fork_id"]),
            },
        )
        self._record_project_spawn_event(
            "operator_project_spawn_requested",
            request,
            summary=(
                f"Review fork requested {resolved_mode} project "
                f"{preflight.target_slug}."
            ),
        )
        return request

    def get_project_spawn_request(
        self,
        *,
        spawn_request_id: str,
        operator_agent_id: str | None = None,
    ) -> dict[str, Any]:
        request = self.store.get_operator_project_spawn_request(spawn_request_id)
        if request is None:
            raise ValueError("project spawn request not found")
        if operator_agent_id:
            logical_operator_id = self._logical_operator_agent_id(
                self._require_operator(operator_agent_id)
            )
            if str(request.get("logical_operator_agent_id") or "") != logical_operator_id:
                raise ValueError("project spawn request belongs to a different operator")
        return request

    def cancel_project_spawn_request(
        self,
        *,
        spawn_request_id: str,
        operator_agent_id: str,
        reason: str | None = None,
    ) -> dict[str, Any]:
        request = self.get_project_spawn_request(
            spawn_request_id=spawn_request_id,
            operator_agent_id=operator_agent_id,
        )
        status = str(request.get("status") or "").strip().lower()
        if status in {"canceled", "cancelled"}:
            return request
        if status not in {"pending", "failed"}:
            raise ValueError(
                "only pending or failed project spawn requests can be canceled"
            )
        return self.update_project_spawn_request(
            spawn_request_id=spawn_request_id,
            status="canceled",
            metadata={
                "canceled_by_operator_agent_id": operator_agent_id,
                "cancel_reason": str(reason or "").strip() or None,
            },
        )

    def list_project_spawn_requests(
        self,
        *,
        operator_agent_id: str | None = None,
        review_fork_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        logical_operator_id = None
        if operator_agent_id:
            logical_operator_id = self._logical_operator_agent_id(
                self._require_operator(operator_agent_id)
            )
        return self.store.list_operator_project_spawn_requests(
            logical_operator_agent_id=logical_operator_id,
            review_fork_id=review_fork_id,
            status=str(status).strip().lower() if status else None,
            limit=limit,
        )

    def update_project_spawn_request(
        self,
        *,
        spawn_request_id: str,
        status: str,
        launched_agent_id: str | None = None,
        tmux_pane_id: str | None = None,
        error: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        normalized_status = str(status or "").strip().lower()
        if normalized_status == "cancelled":
            normalized_status = "canceled"
        if normalized_status not in {
            "pending",
            "launching",
            "launched",
            "failed",
            "canceled",
            "cancelled",
        }:
            raise ValueError("status must be pending, launching, launched, failed, or canceled")
        current = self.store.get_operator_project_spawn_request(spawn_request_id)
        if current is None:
            raise ValueError("project spawn request not found")
        current_status = str(current.get("status") or "pending").strip().lower()
        if current_status == "cancelled":
            current_status = "canceled"
        allowed_transitions = {
            "pending": {"pending", "launching", "failed", "canceled"},
            "launching": {"launching", "launched", "failed"},
            "failed": {"failed", "pending", "canceled"},
            "launched": {"launched"},
            "canceled": {"canceled"},
        }
        if normalized_status not in allowed_transitions.get(current_status, set()):
            raise ValueError(
                "invalid project spawn status transition: "
                f"{current_status} -> {normalized_status}"
            )
        request = self.store.update_operator_project_spawn_request(
            spawn_request_id,
            status=normalized_status,
            launched_agent_id=launched_agent_id,
            tmux_pane_id=tmux_pane_id,
            error=error,
            metadata=metadata,
        )
        if request is None:
            raise RuntimeError("project spawn request update failed")
        self._record_project_spawn_event(
            f"operator_project_spawn_{normalized_status}",
            request,
            summary=f"Project spawn request {normalized_status}.",
        )
        return request

    def report_assignment(
        self,
        *,
        operator_agent_id: str,
        campaign_id: str,
        assignment_id: str,
        state: str,
        summary: str,
        detail: str,
    ) -> dict[str, Any]:
        operator = self._require_operator(operator_agent_id)
        campaign = self._require_campaign_for_operator(campaign_id, operator)
        assignment = self.store.get_operator_campaign_assignment(assignment_id)
        if assignment is None or assignment["campaign_id"] != campaign_id:
            raise ValueError("assignment not found for campaign")
        normalized_state = str(state or "").strip().lower()
        if not normalized_state:
            raise ValueError("assignment state is required")
        prior_state = str(assignment.get("state") or "").strip().lower()
        if normalized_state == "sent" and prior_state != "sent":
            raise ValueError("assignment delivery cannot be established by a work report")
        if assignment.get("completed_at") is not None and normalized_state != prior_state:
            raise ValueError("terminal assignment cannot transition to another state")
        target = self.store.get_agent(str(assignment.get("target_agent_id") or ""))
        if (
            isinstance(target, dict)
            and target.get("dismissed_at") is not None
            and not operator_state_is_terminal(normalized_state)
        ):
            raise ValueError("archived assignment target accepts terminal reports only")
        if campaign.get("completed_at") is not None:
            raise ValueError("campaign is already terminal")
        complete = operator_state_is_terminal(normalized_state)
        if complete:
            blockers = self.store.operator_campaign_completion_blockers(
                campaign_id,
                assignment_id=assignment_id,
            )
            if blockers:
                summary_text = ", ".join(
                    f"{item['kind']}:{item['id']}[{item['state']}]"
                    for item in blockers
                )
                raise ValueError(
                    "assignment has outstanding durable workflow records: "
                    + summary_text
                )
        report = self.store.create_report(
            operator_agent_id,
            ReportCreateRequest(
                project=str(operator["project"]),
                status=normalized_state,
                summary=summary,
                detail=detail,
                metadata={
                    "source": "operator_campaign",
                    "campaign_id": campaign_id,
                    "assignment_id": assignment_id,
                    "operator_agent_id": operator_agent_id,
                    "target_agent_id": assignment["target_agent_id"],
                    "completion_state": normalized_state,
                },
            ),
            campaign_completion=(campaign_id, assignment_id) if complete else None,
        )
        if complete:
            updated = self.store.get_operator_campaign_assignment(assignment_id)
        else:
            updated = self.store.update_operator_assignment(
                assignment_id, state=normalized_state, last_report_id=report["report_id"], complete=False,
            )
        self.store.add_operator_campaign_event(
            campaign_id=campaign_id,
            assignment_id=assignment_id,
            operator_agent_id=operator_agent_id,
            target_agent_id=assignment["target_agent_id"],
            event_type="assignment_reported",
            summary=summary,
            detail={"state": normalized_state},
            report_id=report["report_id"],
        )
        return updated or assignment

    def finish_campaign(
        self,
        *,
        operator_agent_id: str,
        campaign_id: str,
        status: str,
        summary: str,
        detail: str,
    ) -> dict[str, Any]:
        operator = self._require_operator(operator_agent_id)
        campaign = self._require_campaign_for_operator(campaign_id, operator)
        normalized_status = str(status or "").strip().lower()
        if not operator_state_is_terminal(normalized_status):
            raise ValueError("finish status must be terminal")
        if campaign.get("completed_at") is not None:
            raise ValueError("campaign is already terminal")
        blockers = self.store.operator_campaign_completion_blockers(campaign_id)
        if blockers:
            summary_text = ", ".join(
                f"{item['kind']}:{item['id']}[{item['state']}]"
                for item in blockers
            )
            raise ValueError(
                "campaign has outstanding durable workflow records: " + summary_text
            )
        assignments = self.store.list_operator_campaign_assignments(
            campaign_id=campaign_id,
            limit=500,
        )
        unfinished = [
            str(item.get("assignment_id") or "")
            for item in assignments
            if not operator_state_is_terminal(str(item.get("state") or ""))
            and item.get("completed_at") is None
        ]
        if unfinished:
            raise ValueError(
                "campaign has nonterminal assignments: " + ", ".join(unfinished)
            )
        report = self.store.create_report(
            operator_agent_id,
            ReportCreateRequest(
                project=str(operator["project"]),
                status=normalized_status,
                summary=summary,
                detail=detail,
                metadata={
                    "source": "operator_campaign",
                    "campaign_id": campaign_id,
                    "operator_agent_id": operator_agent_id,
                    "completion_state": normalized_status,
                },
            ),
            campaign_completion=(campaign_id, None),
        )
        self.store.add_operator_campaign_event(
            campaign_id=campaign_id,
            operator_agent_id=operator_agent_id,
            event_type="campaign_finished",
            summary=summary,
            detail={"status": normalized_status},
            report_id=report["report_id"],
        )
        return self._require_campaign(campaign_id)

    def create_campaign_successor(
        self,
        *,
        operator_agent_id: str,
        predecessor_campaign_id: str,
    ) -> dict[str, Any]:
        """Create one idempotent recovery campaign while preserving history."""

        operator = self._require_operator(operator_agent_id)
        self._require_campaign_for_operator(predecessor_campaign_id, operator)
        campaign, created = self.store.create_operator_campaign_successor(
            operator_agent_id=operator_agent_id,
            predecessor_campaign_id=predecessor_campaign_id,
        )
        return {
            "campaign": campaign,
            "created": created,
            "predecessor_campaign_id": predecessor_campaign_id,
        }

    def campaign_status(
        self,
        *,
        operator_agent_id: str | None = None,
        campaign_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
        include_events: bool = True,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        operator_family_ids: list[str] | None = None
        if operator_agent_id:
            operator = self._require_operator(operator_agent_id)
            operator_family_ids = self._operator_family_agent_ids(
                self._logical_operator_agent_id(operator)
            )
        replay_limit = 200 if status else limit
        replay_offset = 0 if status else offset
        replay_candidates = self.store.list_operator_campaigns(
            operator_agent_ids=operator_family_ids,
            campaign_id=campaign_id,
            status=None,
            limit=replay_limit,
            include_events=False,
            offset=replay_offset,
        )
        for campaign in replay_candidates:
            self.store.reconcile_operator_campaign_reports(
                str(campaign["campaign_id"])
            )
        campaigns = self.store.list_operator_campaigns(
            operator_agent_ids=operator_family_ids,
            campaign_id=campaign_id,
            status=status,
            limit=limit,
            include_events=include_events,
            offset=offset,
        )
        return self.assignment_delivery_receipts.project_active_retries(campaigns)

    def _assignment_payload(
        self, assignment: OperatorAssignmentCreate | dict[str, Any]
    ) -> dict[str, Any]:
        if isinstance(assignment, OperatorAssignmentCreate):
            data = assignment.model_dump()
        else:
            data = dict(assignment)
        target_agent_id = str(data.get("target_agent_id") or "").strip()
        prompt = str(data.get("prompt") or "").strip()
        if not target_agent_id:
            raise ValueError("assignment target_agent_id is required")
        if not prompt:
            raise ValueError("assignment prompt is required")
        criteria = data.get("criteria") or []
        if not isinstance(criteria, list):
            raise ValueError("assignment criteria must be a list")
        operator_fork_id = str(data.get("operator_fork_id") or "").strip() or None
        fork_track_id = str(data.get("fork_track_id") or "").strip() or None
        delivery_topology = str(
            data.get("delivery_topology") or "operator_fork"
        ).strip().lower()
        if delivery_topology not in CAMPAIGN_DELIVERY_TOPOLOGIES:
            raise ValueError(
                "assignment delivery_topology must be operator_fork or direct_caller"
            )
        if delivery_topology == "direct_caller" and (
            operator_fork_id or fork_track_id
        ):
            raise ValueError(
                "direct_caller assignments cannot specify operator fork identifiers"
            )
        return {
            "target_agent_id": target_agent_id,
            "operator_fork_id": operator_fork_id,
            "fork_track_id": (
                self.normalize_fork_track_id(fork_track_id)
                if fork_track_id is not None
                else None
            ),
            "title": str(data.get("title") or f"Assignment for {target_agent_id}"),
            "prompt": prompt,
            "criteria": [str(item) for item in criteria],
            "delivery_topology": delivery_topology,
        }

    def _deliver(
        self,
        *,
        operator_agent_id: str,
        campaign_id: str,
        target_agent_id: str,
        message: str,
        assignment_id: str | None,
        delivery: str,
        source: str,
        operator_fork_id: str | None = None,
        fork_track_id: str | None = None,
        delivery_request_id: str | None = None,
    ) -> dict[str, Any]:
        fork = self._resolve_delivery_fork(
            operator_agent_id=operator_agent_id,
            target_agent_id=target_agent_id,
            campaign_id=campaign_id,
            operator_fork_id=operator_fork_id,
            fork_track_id=fork_track_id,
        )
        if str(fork.get("status") or "").lower() not in FORK_READY_STATUSES:
            raise ValueError(f"operator fork unavailable: {fork.get('summary') or fork.get('status')}")
        target = self._agent_with_fork_delivery_metadata(
            self._require_agent(str(fork["fork_agent_id"])),
            fork,
        )
        mode = str((target.get("metadata") or {}).get("pbx_mode") or "report").lower()
        resolved = str(delivery or "auto").strip().lower()
        if resolved == "auto":
            resolved = "queue" if mode == NOHUP_MODE else "tmux"
        payload = {
            "source": source,
            "requested_delivery": delivery,
            "resolved_delivery": resolved,
            "delivery_mode": resolved,
            "campaign_id": campaign_id,
            "assignment_id": assignment_id,
            "operator_agent_id": operator_agent_id,
            "target_agent_id": target_agent_id,
            "operator_fork_id": fork["operator_fork_id"],
            "fork_agent_id": fork["fork_agent_id"],
            "fork_track_id": fork.get("fork_track_id") or DEFAULT_FORK_TRACK_ID,
            "fork_purpose": fork.get("fork_purpose") or DEFAULT_FORK_PURPOSE,
            "access_mode": fork.get("access_mode") or DEFAULT_FORK_ACCESS_MODE,
            "source_cwd": fork.get("source_cwd"),
            "work_root": fork.get("work_root"),
        }
        request_id = str(delivery_request_id or "").strip() or (
            self._idle_delivery_request_id(
                source=source,
                target_agent_id=str(fork["fork_agent_id"]),
                message=message,
                stable_parts=(campaign_id, assignment_id, fork.get("operator_fork_id")),
                deduplicate=source == "operator_campaign_start",
            )
        )
        before_send = None
        if source == START_SOURCE and assignment_id is not None:
            def assignment_is_current() -> bool:
                return self.assignment_delivery_receipts.initial_send_is_current(campaign_id, assignment_id)

            before_send = assignment_is_current
        elif source == "operator_campaign_followup" and assignment_id is not None:
            def followup_is_current() -> bool:
                return self.assignment_delivery_receipts.followup_is_available(campaign_id, assignment_id)

            before_send = followup_is_current
        return self._deliver_idle_target_command(
            target=target,
            message=message,
            requested_delivery=resolved,
            request_id=request_id,
            source=source,
            payload=payload,
            before_send=before_send,
        )

    def _deliver_root_operator_message(
        self,
        *,
        operator_agent_id: str,
        logical_operator_id: str,
        message: str,
        delivery: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        target = self._require_agent(logical_operator_id)
        if target.get("agent_type") != OPERATOR_AGENT_TYPE:
            raise ValueError("logical root operator is not registered")
        mode = str((target.get("metadata") or {}).get("pbx_mode") or "report").lower()
        resolved = str(delivery or "auto").strip().lower()
        if resolved == "auto":
            resolved = "queue" if mode == NOHUP_MODE else "tmux"
        command_payload = {
            **payload,
            "logical_operator_id": logical_operator_id,
            "requested_delivery": delivery,
            "resolved_delivery": resolved,
            "delivery_mode": resolved,
        }
        stable_parts = (
            command_payload.get("handoff_id"),
            command_payload.get("campaign_id"),
            command_payload.get("assignment_id"),
            command_payload.get("completion_delivery_id"),
            command_payload.get("review_fork_id"),
        )
        request_id = self._idle_delivery_request_id(
            source=str(command_payload.get("source") or "operator_root_message"),
            target_agent_id=logical_operator_id,
            message=message,
            stable_parts=stable_parts,
            deduplicate=any(str(value or "").strip() for value in stable_parts),
        )
        return self._deliver_idle_target_command(
            target=target,
            message=message,
            requested_delivery=resolved,
            request_id=request_id,
            source=str(command_payload.get("source") or "operator_root_message"),
            payload=command_payload,
        )

    def _deliver_idle_target_command(
        self,
        *,
        target: Mapping[str, Any],
        message: str,
        requested_delivery: str,
        request_id: str,
        source: str,
        payload: Mapping[str, Any],
        before_send: Callable[[], bool] | None = None,
        expected_codex_session_id: str | None = None,
    ) -> dict[str, Any]:
        entity_id = str(target.get("agent_id") or "").strip()
        result = self.idle_target_delivery.deliver(
            IdleTargetDeliveryRequest(
                request_id=request_id,
                entity_id=entity_id,
                message=message,
                requested_delivery=requested_delivery,
                source=source,
                payload=payload,
                expected_codex_session_id=expected_codex_session_id,
                before_send=before_send,
            )
        )
        if result.outcome not in {
            IdleTargetDeliveryOutcome.DELIVERED,
            IdleTargetDeliveryOutcome.QUEUED,
        }:
            raise IdleTargetDeliveryError(result)
        return self.idle_target_delivery.command_for_result(result)

    @staticmethod
    def _idle_delivery_request_id(
        *,
        source: str,
        target_agent_id: str,
        message: str,
        stable_parts: tuple[object, ...],
        deduplicate: bool,
    ) -> str:
        if not deduplicate:
            return "idle-delivery-" + uuid.uuid4().hex
        material = json.dumps(
            {
                "source": str(source),
                "target_agent_id": str(target_agent_id),
                "stable_parts": [str(value or "") for value in stable_parts],
                "message_sha256": hashlib.sha256(message.encode("utf-8")).hexdigest(),
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return "idle-delivery-" + hashlib.sha256(material).hexdigest()

    def _deliver_operator_seed_run(
        self,
        *,
        seed_run: dict[str, Any],
        delivery: str,
    ) -> dict[str, Any]:
        source_operator_agent_id = str(
            seed_run.get("source_operator_agent_id") or ""
        ).strip()
        target = self._require_agent(source_operator_agent_id)
        if target.get("agent_type") != OPERATOR_AGENT_TYPE:
            raise ValueError("KB seed target is not an operator")
        resolved = str(delivery or "auto").strip().lower()
        mode = str((target.get("metadata") or {}).get("pbx_mode") or "report").lower()
        if resolved == "auto":
            resolved = "queue" if mode == NOHUP_MODE else "tmux"
        payload = {
            "message": seed_run["prompt"],
            "source": "operator_kb_seed_run",
            "requested_delivery": delivery,
            "resolved_delivery": resolved,
            "delivery_mode": resolved,
            "seed_run_id": seed_run["seed_run_id"],
            "operator_agent_id": source_operator_agent_id,
            "logical_operator_id": seed_run["logical_operator_agent_id"],
            "seed_type": seed_run["seed_type"],
            "scope": seed_run["scope"],
            "project": seed_run.get("project"),
            "repo_root": seed_run.get("repo_root"),
            "git_remote": seed_run.get("git_remote"),
            "branch": seed_run.get("branch"),
        }
        if resolved == "queue":
            return self.store.create_command(
                CommandCreateRequest(
                    agent_id=source_operator_agent_id,
                    type="send_input",
                    payload=payload,
                )
            )
        if resolved != "tmux":
            raise ValueError("delivery must be auto, queue, or tmux")
        delivery_target = self._send_tmux_text(target, seed_run["prompt"])
        pane = delivery_target.pane
        payload["tmux_pane_id"] = pane.pane_id
        payload["tmux_target"] = pane.target_label
        payload["tmux_target_command"] = pane.current_command
        payload["tmux_target_title"] = pane.title
        payload["tmux_target_cwd"] = pane.cwd
        payload["tmux_target_window"] = pane.window_name
        payload["tmux_target_codex_like"] = delivery_target.codex_like_target
        payload["tmux_target_codex_detection"] = delivery_target.codex_detection
        payload["tmux_target_mode_cleared"] = delivery_target.pane_mode_cleared
        return self.store.create_command(
            CommandCreateRequest(
                agent_id=source_operator_agent_id,
                type="send_input",
                payload=payload,
            ),
            status="sent",
        )

    def _deliver_knowledge_turn(
        self,
        turn: dict[str, Any],
        *,
        operator_agent_id: str,
        link: dict[str, Any],
        delivery: str,
        metadata: dict[str, Any],
    ) -> dict[str, Any]:
        recipient_agent_id = str(turn.get("recipient_agent_id") or "").strip()
        target = self._require_agent(recipient_agent_id)
        resolved = str(delivery or "auto").strip().lower()
        command: dict[str, Any] | None = None
        tmux_pane_id: str | None = None
        if resolved == "record_only":
            updated_turn = self.store.update_operator_knowledge_turn_delivery(
                str(turn["turn_id"]),
                delivery_status="recorded",
                metadata=metadata,
            ) or turn
            self._record_knowledge_turn_event(
                link=link,
                turn=updated_turn,
                operator_agent_id=operator_agent_id,
                command=None,
            )
            return {"turn": updated_turn, "command": None}
        mode = str((target.get("metadata") or {}).get("pbx_mode") or "report").lower()
        if resolved == "auto":
            resolved = "queue" if mode == NOHUP_MODE else "tmux"
        payload = {
            "message": turn["message"],
            "source": "operator_knowledge_turn",
            "requested_delivery": delivery,
            "resolved_delivery": resolved,
            "delivery_mode": resolved,
            "knowledge_link_id": link["link_id"],
            "knowledge_turn_id": turn["turn_id"],
            "operator_agent_id": operator_agent_id,
            "logical_operator_agent_id": link["logical_operator_agent_id"],
            "sender_agent_id": turn["sender_agent_id"],
            "recipient_agent_id": recipient_agent_id,
            "turn_type": turn["turn_type"],
            "link_type": link["link_type"],
        }
        if resolved == "queue":
            command = self.store.create_command(
                CommandCreateRequest(
                    agent_id=recipient_agent_id,
                    type="send_input",
                    payload=payload,
                )
            )
            delivery_status = "queued"
        elif resolved == "tmux":
            delivery_target = self._send_tmux_text(target, turn["message"])
            pane = delivery_target.pane
            tmux_pane_id = pane.pane_id
            payload["tmux_pane_id"] = pane.pane_id
            payload["tmux_target"] = pane.target_label
            payload["tmux_target_command"] = pane.current_command
            payload["tmux_target_title"] = pane.title
            payload["tmux_target_cwd"] = pane.cwd
            payload["tmux_target_window"] = pane.window_name
            payload["tmux_target_codex_like"] = (
                delivery_target.codex_like_target
            )
            payload["tmux_target_codex_detection"] = (
                delivery_target.codex_detection
            )
            payload["tmux_target_mode_cleared"] = (
                delivery_target.pane_mode_cleared
            )
            command = self.store.create_command(
                CommandCreateRequest(
                    agent_id=recipient_agent_id,
                    type="send_input",
                    payload=payload,
                ),
                status="sent",
            )
            delivery_status = "sent"
        else:
            raise ValueError("delivery must be auto, queue, tmux, or record_only")
        updated_turn = self.store.update_operator_knowledge_turn_delivery(
            str(turn["turn_id"]),
            delivery_status=delivery_status,
            command_id=str(command.get("command_id") or "") if command else None,
            tmux_pane_id=tmux_pane_id,
            metadata=metadata,
        ) or turn
        self._record_knowledge_turn_event(
            link=link,
            turn=updated_turn,
            operator_agent_id=operator_agent_id,
            command=command,
        )
        return {"turn": updated_turn, "command": command}

    def _resolve_delivery_fork(
        self,
        *,
        operator_agent_id: str,
        target_agent_id: str,
        campaign_id: str | None,
        operator_fork_id: str | None,
        fork_track_id: str | None,
    ) -> dict[str, Any]:
        operator = self._require_operator(operator_agent_id)
        logical_operator_id = self._logical_operator_agent_id(operator)
        resolved_operator_fork_id = str(operator_fork_id or "").strip()
        if resolved_operator_fork_id:
            fork = self.store.get_operator_fork(resolved_operator_fork_id)
            if fork is None:
                fork = self.store.get_operator_fork_for_agent(resolved_operator_fork_id)
            if fork is None:
                raise ValueError("operator_fork_id not found")
            if str(fork.get("logical_operator_agent_id") or "") != logical_operator_id:
                raise ValueError("operator_fork_id belongs to a different operator")
            if str(fork.get("source_caller_agent_id") or "") != target_agent_id:
                raise ValueError("operator_fork_id source caller does not match target_agent_id")
            return self.store.update_operator_fork(
                str(fork["operator_fork_id"]),
                campaign_id=campaign_id,
                touch=True,
            ) or fork
        return self.ensure_fork(
            operator_agent_id=operator_agent_id,
            source_caller_agent_id=target_agent_id,
            campaign_id=campaign_id,
            fork_track_id=fork_track_id,
        )

    def _operator_fork_has_active_assignment(self, fork: dict[str, Any]) -> bool:
        operator_fork_id = str(fork.get("operator_fork_id") or "").strip()
        target_agent_id = str(fork.get("source_caller_agent_id") or "").strip()
        if not operator_fork_id or not target_agent_id:
            return False
        assignments = self.store.list_operator_campaign_assignments(
            target_agent_id=target_agent_id,
            limit=500,
        )
        for assignment in assignments:
            if str(assignment.get("operator_fork_id") or "") != operator_fork_id:
                continue
            if assignment.get("completed_at") is not None:
                continue
            if operator_state_is_terminal(str(assignment.get("state") or "")):
                continue
            return True
        return False

    def _review_escalation_message(
        self,
        *,
        review_fork: dict[str, Any],
        message: str,
        route: str,
    ) -> str:
        return "\n".join(
            [
                "Operator review escalation",
                "",
                f"Review fork: {review_fork.get('fork_agent_id')}",
                f"Review fork ID: {review_fork.get('operator_fork_id')}",
                f"Source caller: {review_fork.get('source_caller_agent_id')}",
                f"Source session: {review_fork.get('source_codex_session_id')}",
                f"Requested route: {route}",
                "",
                message,
                "",
                "Keep campaign state and final git state visible through Agent PBX.",
            ]
        )

    def _record_review_escalation_event(
        self,
        *,
        operator_agent_id: str,
        campaign_id: str | None,
        assignment_id: str | None,
        target_agent_id: str,
        review_fork: dict[str, Any],
        route: str,
        command: dict[str, Any],
    ) -> None:
        payload = {
            "operator_agent_id": operator_agent_id,
            "target_agent_id": target_agent_id,
            "review_fork_id": review_fork.get("operator_fork_id"),
            "review_fork_agent_id": review_fork.get("fork_agent_id"),
            "route": route,
            "command_id": command.get("command_id"),
            "command_agent_id": command.get("agent_id"),
            "command_status": command.get("status"),
            "campaign_id": campaign_id,
            "assignment_id": assignment_id,
        }
        self.store.append_event(
            "operator_review_escalation",
            payload,
            str(review_fork.get("operator_fork_id") or ""),
        )
        if campaign_id:
            self.store.add_operator_campaign_event(
                campaign_id=campaign_id,
                assignment_id=assignment_id,
                operator_agent_id=operator_agent_id,
                target_agent_id=target_agent_id,
                event_type="review_escalation_routed",
                summary=f"Review escalation routed via {route}",
                detail=payload,
                command_id=str(command.get("command_id") or "") or None,
            )

    def _record_project_spawn_event(
        self,
        event_type: str,
        request: dict[str, Any],
        *,
        summary: str,
    ) -> None:
        payload = {
            "spawn_request_id": request.get("spawn_request_id"),
            "operator_agent_id": request.get("operator_agent_id"),
            "logical_operator_agent_id": request.get("logical_operator_agent_id"),
            "review_fork_id": request.get("review_fork_id"),
            "review_fork_agent_id": request.get("review_fork_agent_id"),
            "source_caller_agent_id": request.get("source_caller_agent_id"),
            "source_cwd": request.get("source_cwd"),
            "target_path": request.get("target_path"),
            "target_slug": request.get("target_slug"),
            "project_name": request.get("project_name"),
            "mode": request.get("mode"),
            "status": request.get("status"),
            "launched_agent_id": request.get("launched_agent_id"),
            "tmux_pane_id": request.get("tmux_pane_id"),
            "error": request.get("error"),
            "campaign_id": request.get("campaign_id"),
            "assignment_id": request.get("assignment_id"),
        }
        self.store.append_event(
            event_type,
            payload,
            str(request.get("spawn_request_id") or ""),
        )
        campaign_id = str(request.get("campaign_id") or "").strip()
        if campaign_id:
            self.store.add_operator_campaign_event(
                campaign_id=campaign_id,
                assignment_id=str(request.get("assignment_id") or "").strip() or None,
                operator_agent_id=str(request.get("operator_agent_id") or ""),
                target_agent_id=str(request.get("source_caller_agent_id") or "") or None,
                event_type=event_type,
                summary=summary,
                detail=payload,
            )

    def _require_handoff(self, handoff_id: str) -> dict[str, Any]:
        handoff = self.store.get_operator_handoff(handoff_id)
        if handoff is None:
            raise ValueError("handoff not found")
        return handoff

    def _require_handoff_for_source_operator(
        self,
        *,
        operator_agent_id: str,
        handoff_id: str,
    ) -> dict[str, Any]:
        operator = self._require_operator(operator_agent_id)
        logical_operator_id = self._logical_operator_agent_id(operator)
        handoff = self._require_handoff(handoff_id)
        if str(handoff.get("logical_operator_agent_id") or "") != logical_operator_id:
            raise ValueError("handoff belongs to a different operator")
        return handoff

    def _require_handoff_for_participant(
        self,
        *,
        operator_agent_id: str,
        handoff_id: str,
    ) -> dict[str, Any]:
        operator = self._require_operator(operator_agent_id)
        logical_operator_id = self._logical_operator_agent_id(operator)
        handoff = self._require_handoff(handoff_id)
        allowed = {
            str(handoff.get("logical_operator_agent_id") or ""),
            str(handoff.get("target_operator_agent_id") or ""),
        }
        if logical_operator_id not in allowed:
            raise ValueError("handoff belongs to different operators")
        return handoff

    def _expire_handoff_if_due(self, handoff: dict[str, Any]) -> dict[str, Any]:
        if not bool(handoff.get("expired")):
            return handoff
        if str(handoff.get("status") or "") not in HANDOFF_PRESTART_STATUSES:
            return handoff
        updated = self.store.update_operator_handoff(
            str(handoff["handoff_id"]),
            status="expired",
            summary="Handoff expired before the receiving operator started.",
            error="expired before start",
            complete=True,
            expected_updated_at=handoff["updated_at"],
        )
        if updated is None:
            return handoff
        self._record_handoff_event(
            "operator_handoff_expired",
            updated,
            summary="Handoff expired before the receiving operator started.",
        )
        return updated

    def _handoff_required_target_fork(
        self,
        handoff: dict[str, Any],
    ) -> dict[str, Any] | None:
        target_caller_agent_id = str(handoff.get("target_caller_agent_id") or "").strip()
        target_operator_fork_id = str(
            handoff.get("target_operator_fork_id") or ""
        ).strip()
        if not target_caller_agent_id and not target_operator_fork_id:
            return None
        if target_operator_fork_id:
            fork = (
                self.store.get_operator_fork(target_operator_fork_id)
                or self.store.get_operator_fork_for_agent(target_operator_fork_id)
            )
            if fork is None:
                raise ValueError("target operator fork not found")
            return fork
        target_operator_agent_id = str(
            handoff.get("target_operator_agent_id") or ""
        ).strip()
        if not target_operator_agent_id:
            return None
        return self.ensure_fork(
            operator_agent_id=target_operator_agent_id,
            source_caller_agent_id=target_caller_agent_id,
            fork_track_id=DEFAULT_FORK_TRACK_ID,
            metadata={
                "created_for_handoff_id": handoff.get("handoff_id"),
                "handoff_requires_launch": True,
            },
        )

    def _existing_handoff_target_fork(
        self,
        handoff: dict[str, Any],
    ) -> dict[str, Any] | None:
        target_operator_fork_id = str(
            handoff.get("target_operator_fork_id") or ""
        ).strip()
        if target_operator_fork_id:
            return (
                self.store.get_operator_fork(target_operator_fork_id)
                or self.store.get_operator_fork_for_agent(target_operator_fork_id)
            )
        target_caller_agent_id = str(handoff.get("target_caller_agent_id") or "").strip()
        target_operator_agent_id = str(
            handoff.get("target_operator_agent_id") or ""
        ).strip()
        if not target_caller_agent_id or not target_operator_agent_id:
            return None
        forks = self.store.list_operator_forks(
            logical_operator_agent_id=target_operator_agent_id,
            source_caller_agent_id=target_caller_agent_id,
            fork_track_id=DEFAULT_FORK_TRACK_ID,
            limit=1,
        )
        return forks[0] if forks else None

    @staticmethod
    def _handoff_target_fork_ready(fork: dict[str, Any]) -> bool:
        status = str(fork.get("status") or "").strip().lower()
        pane_id = str(fork.get("tmux_pane_id") or "").strip()
        metadata = fork.get("metadata") if isinstance(fork.get("metadata"), dict) else {}
        pending = bool(metadata.get("operator_fork_pending"))
        return status in FORK_READY_STATUSES and bool(pane_id) and not pending

    def _deliver_handoff(
        self,
        *,
        handoff: dict[str, Any],
        target_fork: dict[str, Any] | None,
        delivery: str,
        retry_command_id: str | None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        target_operator_agent_id = str(
            handoff.get("target_operator_agent_id") or ""
        ).strip()
        message = self._handoff_message(handoff=handoff, target_fork=target_fork)
        target = self._require_agent(target_operator_agent_id)
        if target.get("agent_type") != OPERATOR_AGENT_TYPE:
            raise ValueError("logical root operator is not registered")
        mode = delivery
        if mode == "auto":
            nohup = (target.get("metadata") or {}).get("pbx_mode") == NOHUP_MODE
            mode = "queue" if nohup else "tmux"
        if mode not in {"queue", "tmux"}:
            raise ValueError("handoff delivery must be auto, queue, tmux, or record_only")
        request_id = "operator-handoff-" + uuid.uuid4().hex
        target_fork_id = target_fork.get("operator_fork_id") if target_fork else None
        attempt = self.handoff_delivery_attempts.reserve(
            handoff,
            request_id=request_id,
            entity_id=target_operator_agent_id,
            target_fork_id=target_fork_id,
            mode=mode,
            message_sha256=hashlib.sha256(message.encode("utf-8")).hexdigest(),
            retry_command_id=retry_command_id,
        )
        result = self.idle_target_delivery.deliver(IdleTargetDeliveryRequest(
            request_id=request_id,
            entity_id=target_operator_agent_id,
            message=message,
            requested_delivery=mode,
            source="operator_handoff",
            expected_target_sha256=attempt["expected_target_sha256"],
            before_send=lambda: self.handoff_delivery_attempts.can_dispatch(attempt),
            payload={
                "source": "operator_handoff",
                "logical_operator_id": target_operator_agent_id,
                "handoff_attempt": attempt["attempt"],
                "handoff_id": handoff.get("handoff_id"),
                "source_operator_agent_id": handoff.get("source_operator_agent_id"),
                "target_operator_agent_id": target_operator_agent_id,
                "source_agent_id": handoff.get("source_agent_id"),
                "source_operator_fork_id": handoff.get("source_operator_fork_id"),
                "target_caller_agent_id": handoff.get("target_caller_agent_id"),
                "target_operator_fork_id": target_fork_id,
                "knowledge_link_id": handoff.get("knowledge_link_id"),
                "knowledge_turn_id": handoff.get("knowledge_turn_id"),
            },
        ))
        return attempt, self.idle_target_delivery.command_for_result(result)

    def _handoff_message(
        self,
        *,
        handoff: dict[str, Any],
        target_fork: dict[str, Any] | None,
    ) -> str:
        artifact_lines = self._handoff_artifact_lines(
            "Required artifacts",
            handoff.get("required_artifacts") or [],
        )
        bundle_lines = self._handoff_artifact_lines(
            "Artifact bundle",
            handoff.get("artifact_bundle") or [],
        )
        kb_context_lines = self._handoff_kb_context_lines(handoff)
        expires_at = handoff.get("expires_at")
        expiry_line = "Expires: -"
        if expires_at is not None:
            expiry_line = f"Expires: {expires_at}"
        target_fork_lines = ["Target fork: -"]
        if target_fork is not None:
            target_fork_lines = [
                f"Target fork: {target_fork.get('fork_agent_id')}",
                f"Target fork ID: {target_fork.get('operator_fork_id')}",
                f"Target fork status: {target_fork.get('status')}",
                f"Target fork pane: {target_fork.get('tmux_pane_id') or '-'}",
            ]
        return "\n".join(
            [
                "Operator handoff",
                "",
                f"Handoff ID: {handoff.get('handoff_id')}",
                f"Source operator: {handoff.get('logical_operator_agent_id')}",
                f"Source agent: {handoff.get('source_agent_id')}",
                f"Target operator: {handoff.get('target_operator_agent_id')}",
                f"Target caller: {handoff.get('target_caller_agent_id') or '-'}",
                *target_fork_lines,
                f"Knowledge link: {handoff.get('knowledge_link_id') or '-'}",
                f"Knowledge turn: {handoff.get('knowledge_turn_id') or '-'}",
                expiry_line,
                f"Allowed mutation scope: {handoff.get('allowed_mutation_scope') or '-'}",
                "",
                "Objective:",
                str(handoff.get("objective") or ""),
                "",
                "Message:",
                str(handoff.get("message") or ""),
                "",
                *artifact_lines,
                "",
                *bundle_lines,
                "",
                *kb_context_lines,
                "",
                "Receiver actions:",
                "- Reply with pbx_operator_ack_handoff after reading the handoff.",
                "- Use status='acknowledged' when context is understood.",
                "- Use status='running' only after the target workflow actually starts.",
                "- Use pbx_operator_update_handoff for blocked, failed, or complete terminal states.",
                "- Do not change fork ownership or source-session associations for this handoff.",
            ]
        )

    @staticmethod
    def _handoff_artifact_lines(title: str, artifacts: list[Any]) -> list[str]:
        lines = [f"{title}:"]
        if not artifacts:
            lines.append("- none")
            return lines
        for item in artifacts:
            if isinstance(item, dict):
                visible = {
                    key: value
                    for key, value in item.items()
                    if "secret" not in str(key).lower()
                    and "token" not in str(key).lower()
                    and "password" not in str(key).lower()
                }
                lines.append(f"- {visible}")
            else:
                lines.append(f"- {item}")
        return lines

    @staticmethod
    def _handoff_delivery_evidence(command: dict[str, Any]) -> dict[str, Any]:
        payload = command.get("payload") if isinstance(command.get("payload"), dict) else {}
        result = command.get("result") if isinstance(command.get("result"), dict) else {}
        target_identity = (
            result.get("target_identity")
            if isinstance(result.get("target_identity"), dict)
            else {}
        )
        tmux_pane_id = payload.get("tmux_pane_id") or target_identity.get("pane_id")
        phase = delivery_phase(command)
        delivered_to_pane = None if phase == "ambiguous" else phase == "submitted"
        codex_like_target = bool(delivered_to_pane and tmux_pane_id)
        return {
            "command_id": command.get("command_id"),
            "command_status": command.get("status"),
            "delivery_status": command.get("status"),
            "delivery_mode": payload.get("delivery_mode")
            or ("tmux" if delivered_to_pane else "queue"),
            "requested_delivery": payload.get("requested_delivery"),
            "resolved_delivery": payload.get("resolved_delivery")
            or ("tmux" if delivered_to_pane else "queue"),
            "pane_resolved": bool(tmux_pane_id),
            "delivered_to_pane": delivered_to_pane,
            "text_pasted": delivered_to_pane,
            "pasted_to_input": delivered_to_pane,
            "enter_sent": delivered_to_pane,
            "submitted_to_codex": delivered_to_pane,
            "target_command": payload.get("tmux_target_command"),
            "target_title": payload.get("tmux_target_title"),
            "target_cwd": payload.get("tmux_target_cwd")
            or target_identity.get("workspace_path"),
            "target_window": payload.get("tmux_target_window")
            or target_identity.get("window_id"),
            "codex_like_target": codex_like_target,
            "agent_acknowledged": False,
            "agent_started": False,
            "tmux_pane_id": tmux_pane_id,
            "tmux_target": payload.get("tmux_target")
            or target_identity.get("pane_id"),
            "idle_delivery_outcome": result.get("outcome"),
            "idle_delivery_request_id": result.get("request_id")
            or payload.get("delivery_request_id"),
            "target_identity_sha256": result.get("target_identity_sha256"),
        }

    @staticmethod
    def _seed_delivery_evidence(command: dict[str, Any]) -> dict[str, Any]:
        payload = command.get("payload") if isinstance(command.get("payload"), dict) else {}
        delivered_to_pane = bool(payload.get("tmux_pane_id"))
        codex_like_target = bool(payload.get("tmux_target_codex_like"))
        return {
            "command_id": command.get("command_id"),
            "command_status": command.get("status"),
            "delivery_status": command.get("status"),
            "pane_resolved": delivered_to_pane,
            "delivered_to_pane": delivered_to_pane,
            "text_pasted": delivered_to_pane,
            "enter_sent": delivered_to_pane,
            "submitted_to_codex": delivered_to_pane and codex_like_target,
            "target_command": payload.get("tmux_target_command"),
            "codex_like_target": codex_like_target,
            "tmux_pane_id": payload.get("tmux_pane_id"),
            "tmux_target": payload.get("tmux_target"),
        }

    def _mark_handoff_knowledge_turn_delivered(
        self,
        handoff: dict[str, Any],
        *,
        delivery_status: str,
        command: dict[str, Any] | None,
    ) -> None:
        link_id = str(handoff.get("knowledge_link_id") or "").strip()
        turn_id = str(handoff.get("knowledge_turn_id") or "").strip()
        if link_id:
            self.store.update_operator_knowledge_link(link_id, status="active")
        if not turn_id:
            return
        command_payload = (
            command.get("payload")
            if command is not None and isinstance(command.get("payload"), dict)
            else {}
        )
        tmux_pane_id = str(command_payload.get("tmux_pane_id") or "").strip() or None
        self.store.update_operator_knowledge_turn_delivery(
            turn_id,
            delivery_status=delivery_status,
            command_id=str(command.get("command_id") or "") if command else None,
            tmux_pane_id=tmux_pane_id,
            metadata={
                "delivered_by_handoff_id": handoff.get("handoff_id"),
                "handoff_delivery_status": delivery_status,
            },
        )

    def _record_handoff_event(
        self,
        event_type: str,
        handoff: dict[str, Any],
        *,
        summary: str,
        command: dict[str, Any] | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> None:
        payload = {
            "handoff_id": handoff.get("handoff_id"),
            "logical_operator_agent_id": handoff.get("logical_operator_agent_id"),
            "source_operator_agent_id": handoff.get("source_operator_agent_id"),
            "target_operator_agent_id": handoff.get("target_operator_agent_id"),
            "source_agent_id": handoff.get("source_agent_id"),
            "source_operator_fork_id": handoff.get("source_operator_fork_id"),
            "target_caller_agent_id": handoff.get("target_caller_agent_id"),
            "target_operator_fork_id": handoff.get("target_operator_fork_id"),
            "knowledge_link_id": handoff.get("knowledge_link_id"),
            "knowledge_turn_id": handoff.get("knowledge_turn_id"),
            "status": handoff.get("status"),
            "expires_at": handoff.get("expires_at"),
            "command_id": command.get("command_id") if command else handoff.get("command_id"),
        }
        if extra:
            payload.update(extra)
        self.store.append_event(
            event_type,
            payload,
            str(handoff.get("handoff_id") or ""),
        )

    def _record_kb_event(
        self,
        event_type: str,
        entry: dict[str, Any],
        *,
        operator_agent_id: str,
        summary: str,
    ) -> None:
        self.store.append_event(
            event_type,
            {
                "kb_id": entry.get("kb_id"),
                "operator_agent_id": operator_agent_id,
                "created_by_operator_agent_id": entry.get(
                    "created_by_operator_agent_id"
                ),
                "created_by_agent_id": entry.get("created_by_agent_id"),
                "scope": entry.get("scope"),
                "project": entry.get("project"),
                "repo_root": entry.get("repo_root"),
                "status": entry.get("status"),
                "redaction_status": entry.get("redaction_status"),
                "summary": summary,
                "source_knowledge_link_id": entry.get("source_knowledge_link_id"),
                "source_handoff_id": entry.get("source_handoff_id"),
            },
            str(entry.get("kb_id") or ""),
        )

    def _record_kb_seed_event(
        self,
        event_type: str,
        seed_run: dict[str, Any],
        *,
        summary: str,
    ) -> None:
        self.store.append_event(
            event_type,
            {
                "seed_run_id": seed_run.get("seed_run_id"),
                "operator_agent_id": seed_run.get("source_operator_agent_id"),
                "logical_operator_agent_id": seed_run.get(
                    "logical_operator_agent_id"
                ),
                "source_operator_agent_id": seed_run.get(
                    "source_operator_agent_id"
                ),
                "seed_type": seed_run.get("seed_type"),
                "scope": seed_run.get("scope"),
                "project": seed_run.get("project"),
                "repo_root": seed_run.get("repo_root"),
                "status": seed_run.get("status"),
                "delivery_status": seed_run.get("delivery_status"),
                "command_id": seed_run.get("command_id"),
                "summary": summary,
            },
            str(seed_run.get("seed_run_id") or ""),
        )

    def _agent_with_fork_delivery_metadata(
        self,
        agent: dict[str, Any],
        fork: dict[str, Any],
    ) -> dict[str, Any]:
        metadata = agent.get("metadata") if isinstance(agent.get("metadata"), dict) else {}
        fork_metadata = fork.get("metadata") if isinstance(fork.get("metadata"), dict) else {}
        merged_metadata = dict(metadata)
        merged_metadata.update(
            {
                "agent_type": OPERATOR_AGENT_TYPE,
                "operator_role": "fork",
                "operator_fork_id": str(fork.get("operator_fork_id") or ""),
                "logical_operator_id": str(
                    fork.get("logical_operator_agent_id") or ""
                ),
                "source_caller_agent_id": str(
                    fork.get("source_caller_agent_id") or ""
                ),
                "source_codex_session_id": str(
                    fork.get("source_codex_session_id") or ""
                ),
                "fork_track_id": str(
                    fork.get("fork_track_id") or DEFAULT_FORK_TRACK_ID
                ),
                "fork_purpose": str(
                    fork.get("fork_purpose") or DEFAULT_FORK_PURPOSE
                ),
                "access_mode": str(
                    fork.get("access_mode") or DEFAULT_FORK_ACCESS_MODE
                ),
            }
        )
        for key in (
            "source_caller_agent_id",
            "source_codex_session_id",
            "fork_track_id",
            "fork_purpose",
            "access_mode",
            "source_cwd",
            "work_root",
            "fork_codex_session_id",
            "cwd",
            "codex_home",
            "codex_host_id",
            "tmux_pane_id",
        ):
            value = fork_metadata.get(key)
            if isinstance(value, str) and value.strip():
                merged_metadata[key] = value.strip()
        for key in (
            "source_caller_agent_id",
            "source_codex_session_id",
            "fork_track_id",
            "fork_purpose",
            "access_mode",
            "source_cwd",
            "work_root",
            "fork_codex_session_id",
            "cwd",
            "codex_home",
            "codex_host_id",
            "tmux_pane_id",
        ):
            value = fork.get(key)
            if isinstance(value, str) and value.strip():
                merged_metadata[key] = value.strip()
        return {**agent, "metadata": merged_metadata}

    def _append_command_delivery_event(
        self,
        command: dict[str, Any],
        *,
        campaign_id: str,
        assignment_id: str | None,
    ) -> None:
        event_type = "command_sent" if command["status"] == "sent" else "command_queued"
        self.store.append_event(
            event_type,
            {
                "command_id": command["command_id"],
                "agent_id": command["agent_id"],
                "type": command["type"],
                "campaign_id": campaign_id,
                "assignment_id": assignment_id,
            },
            command["command_id"],
        )

    def _resolve_tmux_target(self, agent: dict[str, Any]) -> _TmuxDeliveryTarget:
        agent_id = str(agent.get("agent_id") or "").strip()
        mapping = self.store.get_tmux_runtime_mapping(agent_id) if agent_id else None
        if mapping is not None:
            tmux_bin = runtime_mapping_tmux_binary(mapping)
            socket_path = str(mapping.get("socket_path") or "").strip()
            pane_id = str(mapping.get("pane_id") or "").strip()
            session_name = str(mapping.get("session_name") or "").strip()
            window_id = str(mapping.get("window_id") or "").strip()
            if not socket_path or not pane_id or not session_name:
                raise ValueError(
                    f"managed tmux runtime mapping for {agent_id} is incomplete"
                )
            try:
                panes = tmux_support.list_panes(
                    tmux_bin,
                    socket_path=socket_path,
                )
            except Exception as exc:  # noqa: BLE001 - preserve mapped runtime context.
                raise ValueError(
                    f"managed tmux runtime for {agent_id} is unavailable: {exc}"
                ) from exc
            matches = [
                pane
                for pane in panes
                if pane.pane_id == pane_id
                and pane.session_name == session_name
                and (not window_id or pane.window_id == window_id)
            ]
            if len(matches) != 1:
                raise ValueError(
                    f"managed tmux runtime for {agent_id} did not expose exact pane "
                    f"{pane_id} in session {session_name}"
                )
            pane = matches[0]
            mapped_cwd = str(mapping.get("cwd") or "").strip()
            if mapped_cwd and pane.cwd != mapped_cwd:
                raise ValueError(
                    f"managed tmux runtime pane {pane_id} for {agent_id} changed "
                    "workspace"
                )
            codex_detection = self._managed_runtime_codex_detection(
                pane,
                mapping=mapping,
                tmux_bin=tmux_bin,
                socket_path=socket_path,
            )
            if codex_detection is None:
                raise ValueError(
                    f"managed tmux runtime pane {pane_id} for {agent_id} is not "
                    "running Codex (no Codex foreground command or mapped-pane "
                    "descendant was found)"
                )
            return _TmuxDeliveryTarget(
                pane=pane,
                tmux_bin=tmux_bin,
                socket_path=socket_path,
                runtime_mapped=True,
                codex_like_target=True,
                codex_detection=codex_detection,
            )

        try:
            panes = tmux_support.list_panes(self.tmux_bin)
        except Exception as exc:  # noqa: BLE001 - surface actionable delivery error.
            raise ValueError(f"tmux is unavailable: {exc}") from exc
        metadata = agent.get("metadata") if isinstance(agent.get("metadata"), dict) else {}
        tmux_pane_id = str(metadata.get("tmux_pane_id") or "").strip()
        if tmux_pane_id:
            matches = [
                pane
                for pane in panes
                if pane.pane_id == tmux_pane_id or pane.target_label == tmux_pane_id
            ]
            if len(matches) == 1:
                pane = matches[0]
                if self._explicit_tmux_pane_matches_agent(pane, agent):
                    codex_like = self._codex_like_command(pane.current_command)
                    return _TmuxDeliveryTarget(
                        pane=pane,
                        tmux_bin=self.tmux_bin,
                        codex_like_target=codex_like,
                        codex_detection=(
                            "pane_current_command" if codex_like else None
                        ),
                    )
        if self._is_operator_fork_agent(agent):
            fork_panes = [
                pane
                for pane in panes
                if self._pane_matches_operator_fork_agent(pane, agent)
            ]
            if len(fork_panes) == 1:
                codex_like = self._codex_like_command(
                    fork_panes[0].current_command
                )
                return _TmuxDeliveryTarget(
                    pane=fork_panes[0],
                    tmux_bin=self.tmux_bin,
                    codex_like_target=codex_like,
                    codex_detection=(
                        "pane_current_command" if codex_like else None
                    ),
                )
            if not fork_panes:
                raise ValueError(
                    f"no local tmux pane/window matched operator fork {agent['agent_id']}; "
                    "use the TUI to view or relaunch the fork before dispatch"
                )
            raise ValueError(
                f"multiple local tmux panes matched operator fork {agent['agent_id']}; "
                "select the intended fork pane in the TUI before dispatch"
            )
        pane = tmux_support.choose_pane_for_agent(panes, agent)
        if pane is None:
            raise ValueError(
                f"no unique local tmux pane matched {agent['agent_id']}; "
                "enable tmux direct mode or use delivery='queue' with nohup polling"
            )
        codex_like = self._codex_like_command(pane.current_command)
        return _TmuxDeliveryTarget(
            pane=pane,
            tmux_bin=self.tmux_bin,
            codex_like_target=codex_like,
            codex_detection="pane_current_command" if codex_like else None,
        )

    def _managed_runtime_codex_detection(
        self,
        pane: tmux_support.TmuxPane,
        *,
        mapping: dict[str, Any],
        tmux_bin: str,
        socket_path: str,
    ) -> str | None:
        expected_pid = self._positive_int(mapping.get("pane_pid"))
        expected_ticks = self._positive_int(mapping.get("process_start_ticks"))
        if (
            expected_pid is None
            and expected_ticks is None
            and self._codex_like_command(pane.current_command)
        ):
            return "pane_current_command"
        observed_pid = tmux_support.pane_root_pid(
            pane.pane_id,
            tmux_bin=tmux_bin,
            socket_path=socket_path,
        )
        if expected_pid is not None:
            if observed_pid is None:
                raise ValueError(
                    f"managed tmux runtime pane {pane.pane_id} process identity "
                    "is unavailable"
                )
            if observed_pid != expected_pid:
                raise ValueError(
                    f"managed tmux runtime pane {pane.pane_id} process identity "
                    "changed"
                )
        if expected_ticks is not None:
            observed_ticks = runtime_process_start_ticks(observed_pid)
            if observed_ticks is None:
                raise ValueError(
                    f"managed tmux runtime pane {pane.pane_id} process start "
                    "evidence is unavailable"
                )
            if observed_ticks != expected_ticks:
                raise ValueError(
                    f"managed tmux runtime pane {pane.pane_id} process start "
                    "evidence changed"
                )
        if self._codex_like_command(pane.current_command):
            return "pane_current_command"
        if observed_pid is not None and tmux_support.process_tree_has_codex(
            observed_pid
        ):
            return "pane_process_tree"
        return None

    @staticmethod
    def _positive_int(value: Any) -> int | None:
        try:
            resolved = int(value)
        except (TypeError, ValueError):
            return None
        return resolved if resolved > 0 else None

    def _resolve_tmux_pane(self, agent: dict[str, Any]) -> tmux_support.TmuxPane:
        return self._resolve_tmux_target(agent).pane

    def _send_tmux_text(
        self,
        agent: dict[str, Any],
        message: str,
    ) -> _TmuxDeliveryTarget:
        target = self._resolve_tmux_target(agent)
        try:
            mode_cleared = tmux_support.send_text(
                target.pane.pane_id,
                message,
                tmux_bin=target.tmux_bin,
                socket_path=target.socket_path,
            )
        except Exception as exc:  # noqa: BLE001 - preserve exact target context.
            source = "managed runtime" if target.runtime_mapped else "local tmux"
            raise ValueError(
                f"{source} delivery to {target.pane.pane_id} failed: {exc}"
            ) from exc
        return _TmuxDeliveryTarget(
            pane=target.pane,
            tmux_bin=target.tmux_bin,
            socket_path=target.socket_path,
            runtime_mapped=target.runtime_mapped,
            codex_like_target=target.codex_like_target,
            codex_detection=target.codex_detection,
            pane_mode_cleared=bool(mode_cleared),
        )

    def _preflight_tmux_target(self, agent: dict[str, Any]) -> dict[str, Any]:
        agent_id = str(agent.get("agent_id") or "").strip()
        if agent_id and self.store.get_tmux_runtime_mapping(agent_id) is not None:
            try:
                target = self._resolve_tmux_target(agent)
            except Exception as exc:  # noqa: BLE001 - preserve operator-facing reason.
                return {
                    "ok": False,
                    "reason": str(exc),
                    "retryable": True,
                    "pane": None,
                    "warnings": [],
                    "metadata": {"runtime_mapped": True},
                }
            pane = target.pane
            return {
                "ok": True,
                "reason": None,
                "retryable": False,
                "pane": self._tmux_pane_payload(
                    pane,
                    codex_like_target=target.codex_like_target,
                    codex_detection=target.codex_detection,
                ),
                "warnings": self._tmux_binding_warnings(
                    pane,
                    agent,
                    codex_like_target=target.codex_like_target,
                ),
                "metadata": {
                    "runtime_mapped": True,
                    "codex_detection": target.codex_detection,
                },
            }
        try:
            panes = tmux_support.list_panes(self.tmux_bin)
        except Exception as exc:  # noqa: BLE001 - preflight should explain tmux failures.
            return {
                "ok": False,
                "reason": f"tmux is unavailable: {exc}",
                "retryable": True,
                "pane": None,
                "warnings": [],
                "metadata": {},
            }
        metadata = agent.get("metadata") if isinstance(agent.get("metadata"), dict) else {}
        tmux_pane_id = str(metadata.get("tmux_pane_id") or "").strip()
        if tmux_pane_id:
            matches = [
                pane
                for pane in panes
                if pane.pane_id == tmux_pane_id or pane.target_label == tmux_pane_id
            ]
            if len(matches) == 1:
                pane = matches[0]
                explicit_match = self._explicit_tmux_pane_matches_agent(pane, agent)
                warnings = self._tmux_binding_warnings(pane, agent)
                return {
                    "ok": explicit_match,
                    "reason": None
                    if explicit_match
                    else "explicit tmux pane matched but cwd/project context did not match",
                    "retryable": not explicit_match,
                    "pane": self._tmux_pane_payload(pane),
                    "warnings": warnings,
                    "metadata": {
                        "explicit_tmux_pane_id": tmux_pane_id,
                        "explicit_pane_match": explicit_match,
                    },
                }
            if len(matches) > 1:
                return {
                    "ok": False,
                    "reason": "multiple local tmux panes matched explicit tmux_pane_id",
                    "retryable": True,
                    "pane": None,
                    "warnings": [],
                    "metadata": {"explicit_tmux_pane_id": tmux_pane_id},
                }
            return {
                "ok": False,
                "reason": "explicit tmux_pane_id was not found locally",
                "retryable": True,
                "pane": None,
                "warnings": [],
                "metadata": {"explicit_tmux_pane_id": tmux_pane_id},
            }
        try:
            pane = self._resolve_tmux_pane(agent)
        except Exception as exc:  # noqa: BLE001 - preserve operator-facing reason.
            return {
                "ok": False,
                "reason": str(exc),
                "retryable": True,
                "pane": None,
                "warnings": [],
                "metadata": {},
            }
        return {
            "ok": True,
            "reason": None,
            "retryable": False,
            "pane": self._tmux_pane_payload(pane),
            "warnings": self._tmux_binding_warnings(pane, agent),
            "metadata": {},
        }

    def _explicit_tmux_pane_matches_agent(
        self,
        pane: tmux_support.TmuxPane,
        agent: dict[str, Any],
    ) -> bool:
        if self._is_operator_fork_agent(agent):
            return self._pane_matches_operator_fork_agent(pane, agent)
        metadata = agent.get("metadata") if isinstance(agent.get("metadata"), dict) else {}
        has_match_hint = bool(
            str(metadata.get("cwd") or "").strip()
            or str(agent.get("project") or "").strip()
        )
        if not has_match_hint:
            return True
        return tmux_support.pane_matches_agent(pane, agent)

    @staticmethod
    def _codex_like_command(command: Any) -> bool:
        text = str(command or "").strip().lower()
        return bool(text and ("codex" in text or text in {"node"}))

    def _tmux_pane_payload(
        self,
        pane: tmux_support.TmuxPane,
        *,
        codex_like_target: bool | None = None,
        codex_detection: str | None = None,
    ) -> dict[str, Any]:
        resolved_codex_like = (
            self._codex_like_command(pane.current_command)
            if codex_like_target is None
            else codex_like_target
        )
        return {
            "session_name": pane.session_name,
            "window_index": pane.window_index,
            "pane_index": pane.pane_index,
            "pane_id": pane.pane_id,
            "target_label": pane.target_label,
            "active": pane.active,
            "current_command": pane.current_command,
            "title": pane.title,
            "cwd": pane.cwd,
            "window_name": pane.window_name,
            "codex_like_target": resolved_codex_like,
            "codex_detection": codex_detection,
        }

    def _tmux_binding_warnings(
        self,
        pane: tmux_support.TmuxPane,
        agent: dict[str, Any],
        *,
        codex_like_target: bool | None = None,
    ) -> list[str]:
        warnings: list[str] = []
        metadata = agent.get("metadata") if isinstance(agent.get("metadata"), dict) else {}
        agent_cwd = str(metadata.get("cwd") or "").strip()
        if agent_cwd and pane.cwd != agent_cwd:
            warnings.append("tmux pane cwd differs from agent metadata cwd")
        resolved_codex_like = (
            self._codex_like_command(pane.current_command)
            if codex_like_target is None
            else codex_like_target
        )
        if not resolved_codex_like:
            warnings.append("tmux target command does not look like Codex")
        return warnings

    @staticmethod
    def _delivery_target_payload(agent: dict[str, Any]) -> dict[str, Any]:
        metadata = agent.get("metadata") if isinstance(agent.get("metadata"), dict) else {}
        return {
            "agent_id": agent.get("agent_id"),
            "agent_type": agent.get("agent_type"),
            "project": agent.get("project"),
            "status": agent.get("status"),
            "pbx_mode": metadata.get("pbx_mode"),
            "cwd": metadata.get("cwd"),
            "tmux_pane_id": metadata.get("tmux_pane_id"),
        }

    @staticmethod
    def _delivery_fork_payload(fork: dict[str, Any] | None) -> dict[str, Any] | None:
        if fork is None:
            return None
        metadata = fork.get("metadata") if isinstance(fork.get("metadata"), dict) else {}
        return {
            "operator_fork_id": fork.get("operator_fork_id"),
            "fork_agent_id": fork.get("fork_agent_id"),
            "source_caller_agent_id": fork.get("source_caller_agent_id"),
            "status": fork.get("status"),
            "summary": fork.get("summary"),
            "tmux_pane_id": fork.get("tmux_pane_id"),
            "operator_fork_pending": bool(metadata.get("operator_fork_pending")),
        }

    def _is_operator_fork_agent(self, agent: dict[str, Any]) -> bool:
        metadata = agent.get("metadata") if isinstance(agent.get("metadata"), dict) else {}
        if str(metadata.get("operator_role") or "").strip().lower() == "fork":
            return True
        agent_id = str(agent.get("agent_id") or "").strip()
        return bool(agent_id and self.store.get_operator_fork_for_agent(agent_id))

    def _pane_matches_operator_fork_agent(
        self,
        pane: tmux_support.TmuxPane,
        agent: dict[str, Any],
    ) -> bool:
        agent_id = str(agent.get("agent_id") or "").strip()
        if not agent_id:
            return False
        if pane.session_name != self.operator_tmux_session_name():
            return False
        return pane.window_name == agent_id or pane.title == agent_id

    def _initial_assignment_message(
        self,
        *,
        campaign: dict[str, Any],
        assignment: dict[str, Any],
    ) -> str:
        criteria = assignment.get("criteria") or campaign.get("criteria") or []
        criteria_text = "\n".join(f"- {item}" for item in criteria) or "- Report clear completion evidence."
        return "\n".join(
            [
                f"Operator campaign: {campaign['title']}",
                "",
                f"Objective: {campaign['objective']}",
                "",
                f"Assignment: {assignment['title']}",
                "",
                assignment["prompt"],
                "",
                "Completion criteria:",
                criteria_text,
                "",
                "Use Agent PBX for this work. Report progress, blockers, validation, "
                "and final git state through PBX so the operator can review completion.",
            ]
        )

    def _resolve_assignment(
        self,
        campaign_id: str,
        *,
        target_agent_id: str,
        assignment_id: str | None,
    ) -> dict[str, Any]:
        if assignment_id:
            assignment = self.store.get_operator_campaign_assignment(assignment_id)
            if assignment is None or assignment["campaign_id"] != campaign_id:
                raise ValueError("assignment not found for campaign")
            if assignment["target_agent_id"] != target_agent_id:
                raise ValueError("assignment target does not match target_agent_id")
            return assignment
        matches = [
            assignment
            for assignment in self.store.list_operator_campaign_assignments(
                campaign_id=campaign_id,
                target_agent_id=target_agent_id,
            )
        ]
        if len(matches) != 1:
            raise ValueError("assignment_id is required when target has multiple assignments")
        return matches[0]

    def _require_campaign(self, campaign_id: str) -> dict[str, Any]:
        campaign = self.store.get_operator_campaign(campaign_id)
        if campaign is None:
            raise ValueError("campaign not found")
        return campaign

    def _require_campaign_for_operator(
        self,
        campaign_id: str,
        operator: dict[str, Any],
    ) -> dict[str, Any]:
        campaign = self._require_campaign(campaign_id)
        owner = self._require_operator(str(campaign.get("operator_agent_id") or ""))
        if self._logical_operator_agent_id(owner) != self._logical_operator_agent_id(operator):
            raise ValueError("campaign belongs to a different operator")
        return campaign

    def _operator_family_agent_ids(self, logical_operator_id: str) -> list[str]:
        family = {logical_operator_id}
        for agent in self.store.list_agents(include_hidden=True):
            if agent.get("agent_type") != OPERATOR_AGENT_TYPE:
                continue
            if self._logical_operator_agent_id(agent) == logical_operator_id:
                family.add(str(agent["agent_id"]))
        return sorted(family)

    def _require_knowledge_link(self, link_id: str) -> dict[str, Any]:
        link = self.store.get_operator_knowledge_link(link_id)
        if link is None:
            raise ValueError("knowledge link not found")
        return link

    def _require_knowledge_link_for_operator(
        self,
        link_id: str,
        logical_operator_id: str,
    ) -> dict[str, Any]:
        link = self._require_knowledge_link(link_id)
        if str(link.get("logical_operator_agent_id") or "") != logical_operator_id:
            raise ValueError("knowledge link belongs to a different operator")
        return link

    def _require_knowledge_link_visible_to_operator(
        self,
        link_id: str,
        logical_operator_id: str,
    ) -> dict[str, Any]:
        link = self._require_knowledge_link(link_id)
        if not self._knowledge_link_visible_to_operator(link, logical_operator_id):
            raise ValueError("knowledge link belongs to a different operator")
        return link

    def _knowledge_link_visible_to_operator(
        self,
        link: dict[str, Any],
        logical_operator_id: str,
    ) -> bool:
        if str(link.get("logical_operator_agent_id") or "") == logical_operator_id:
            return True
        return any(
            self._agent_resolves_to_logical_operator(
                str(link.get(field) or ""),
                logical_operator_id,
            )
            for field in ("source_agent_id", "target_agent_id", "operator_agent_id")
        )

    def _require_handoff_visible_to_operator(
        self,
        handoff_id: str,
        logical_operator_id: str,
    ) -> dict[str, Any]:
        handoff = self._require_handoff(handoff_id)
        allowed = {
            str(handoff.get("logical_operator_agent_id") or ""),
            str(handoff.get("target_operator_agent_id") or ""),
        }
        if logical_operator_id not in allowed:
            raise ValueError("handoff belongs to different operators")
        return handoff

    def _require_operator_kb_source_context(
        self,
        *,
        logical_operator_id: str,
        source_knowledge_link_id: str | None,
        source_handoff_id: str | None,
        source_turn_ids: list[str],
    ) -> list[str]:
        link_id = str(source_knowledge_link_id or "").strip()
        handoff_id = str(source_handoff_id or "").strip()
        if link_id:
            self._require_knowledge_link_visible_to_operator(
                link_id,
                logical_operator_id,
            )
        if handoff_id:
            self._require_handoff_visible_to_operator(
                handoff_id,
                logical_operator_id,
            )
        normalized_turn_ids: list[str] = []
        seen_turn_ids: set[str] = set()
        for turn_id_value in source_turn_ids:
            turn_id = str(turn_id_value or "").strip()
            if not turn_id or turn_id in seen_turn_ids:
                continue
            turn = self.store.get_operator_knowledge_turn(turn_id)
            if turn is None:
                raise ValueError("knowledge turn not found")
            turn_link_id = str(turn.get("link_id") or "").strip()
            if link_id and turn_link_id != link_id:
                raise ValueError("knowledge turn belongs to a different link")
            self._require_knowledge_link_visible_to_operator(
                turn_link_id,
                logical_operator_id,
            )
            seen_turn_ids.add(turn_id)
            normalized_turn_ids.append(turn_id)
        return normalized_turn_ids

    def _operator_kb_seed_defaults(self, operator: dict[str, Any]) -> dict[str, Any]:
        metadata = (
            operator.get("metadata")
            if isinstance(operator.get("metadata"), dict)
            else {}
        )
        source_caller_id = str(metadata.get("source_caller_agent_id") or "").strip()
        source_agent = self.store.get_agent(source_caller_id) if source_caller_id else None
        source_metadata = (
            source_agent.get("metadata")
            if isinstance(source_agent, dict)
            and isinstance(source_agent.get("metadata"), dict)
            else {}
        )
        project = (
            str(source_agent.get("project") or "").strip()
            if isinstance(source_agent, dict)
            else ""
        ) or str(operator.get("project") or "").strip()
        repo_root = (
            str(metadata.get("source_cwd") or "").strip()
            or str(source_metadata.get("cwd") or "").strip()
            or str(metadata.get("cwd") or "").strip()
        )
        return {
            "project": project or None,
            "repo_root": repo_root or None,
            "git_remote": str(metadata.get("git_remote") or "").strip() or None,
            "branch": str(metadata.get("branch") or "").strip() or None,
            "source_caller_agent_id": source_caller_id or None,
            "source_codex_session_id": (
                str(metadata.get("source_codex_session_id") or "").strip() or None
            ),
            "source_operator_codex_session_id": (
                str(
                    metadata.get("fork_codex_session_id")
                    or metadata.get("codex_session_id")
                    or metadata.get("codex_thread_id")
                    or ""
                ).strip()
                or None
            ),
        }

    @staticmethod
    def _operator_kb_seed_sync_key(
        *,
        logical_operator_id: str,
        seed_type: str,
        scope: str,
        project: str | None,
        repo_root: str | None,
        git_remote: str | None,
        branch: str | None,
    ) -> str:
        text = "\0".join(
            [
                str(logical_operator_id or ""),
                str(seed_type or ""),
                str(scope or ""),
                str(project or ""),
                str(repo_root or ""),
                str(git_remote or ""),
                str(branch or ""),
            ]
        )
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    @staticmethod
    def render_kb_seed_prompt(
        *,
        operator_agent_id: str,
        logical_operator_id: str,
        seed_run_id: str,
        seed_type: str,
        scope: str,
        project: str | None,
        repo_root: str | None,
        git_remote: str | None,
        branch: str | None,
        seed_sync_key: str,
    ) -> str:
        return "\n".join(
            [
                "Seed the Agent PBX operator KB with durable domain knowledge.",
                "",
                f"Seed run: {seed_run_id}",
                f"Operator agent: {operator_agent_id}",
                f"Logical operator: {logical_operator_id}",
                f"Seed type: {seed_type}",
                f"Scope: {scope}",
                f"Project: {project or '-'}",
                f"Repo root: {repo_root or '-'}",
                f"Git remote: {git_remote or '-'}",
                f"Branch: {branch or '-'}",
                f"Sync key: {seed_sync_key}",
                "",
                "Task:",
                "- Review your current durable domain knowledge for this operator context.",
                "- Search existing active and proposed KB entries before proposing new ones.",
                "- Propose small atomic KB entries only for reusable operating guidance.",
                "- Exclude secrets, credentials, personal data, proprietary raw dumps, transient status, and speculation.",
                "- Prefer stable procedures, constraints, architecture notes, validation rules, and known pitfalls.",
                "- If nothing durable should be saved, do not create KB entries.",
                "",
                "For each durable item, call pbx_operator_kb_propose with:",
                f"- operator_agent_id={operator_agent_id!r}",
                f"- scope={scope!r}",
                f"- project={project!r}",
                f"- repo_root={repo_root!r}",
                f"- git_remote={git_remote!r}",
                f"- branch={branch!r}",
                "- concise title, summary, body, and tags",
                "- metadata containing:",
                f"  seed_run_id={seed_run_id!r}",
                f"  seed_type={seed_type!r}",
                f"  seed_sync_key={seed_sync_key!r}",
                "  extraction_version='operator_kb_seed_v1'",
                f"  source_operator_agent_id={operator_agent_id!r}",
                f"  logical_operator_id={logical_operator_id!r}",
                "",
                "When finished, call pbx_operator_kb_update_seed_run with:",
                f"- operator_agent_id={operator_agent_id!r}",
                f"- seed_run_id={seed_run_id!r}",
                "- status='complete' if done, or status='failed' with error if blocked",
                "- summary describing how many KB proposals were created or why none were created",
                "",
                "Do not promote KB entries. Promotion stays with root-operator review.",
            ]
        )

    def _require_operator_kb_seed_run_visible(
        self,
        seed_run_id: str,
        logical_operator_id: str,
    ) -> dict[str, Any]:
        seed_run = self.store.get_operator_kb_seed_run(seed_run_id)
        if seed_run is None:
            raise ValueError("KB seed run not found")
        if str(seed_run.get("logical_operator_agent_id") or "") != logical_operator_id:
            raise ValueError("KB seed run belongs to a different operator")
        return seed_run

    def _require_operator_kb_seed_run_usable(
        self,
        seed_run_id: str,
        logical_operator_id: str,
        operator_agent_id: str,
    ) -> dict[str, Any]:
        seed_run = self._require_operator_kb_seed_run_visible(
            seed_run_id,
            logical_operator_id,
        )
        source_operator_id = str(seed_run.get("source_operator_agent_id") or "").strip()
        if operator_agent_id not in {logical_operator_id, source_operator_id}:
            raise ValueError("KB seed run belongs to a different source operator")
        return seed_run

    def _require_operator_kb_entry(self, kb_id: str) -> dict[str, Any]:
        entry = self.store.get_operator_kb_entry(kb_id)
        if entry is None:
            raise ValueError("KB entry not found")
        return entry

    @staticmethod
    def _operator_can_read_kb_entry(
        entry: dict[str, Any],
        logical_operator_id: str,
    ) -> bool:
        if str(entry.get("status") or "") == "active":
            return True
        return str(entry.get("created_by_operator_agent_id") or "") == logical_operator_id

    @staticmethod
    def _require_operator_kb_owner(
        entry: dict[str, Any],
        logical_operator_id: str,
    ) -> None:
        if str(entry.get("created_by_operator_agent_id") or "") != logical_operator_id:
            raise ValueError("KB entry belongs to a different operator")

    def _require_agent(self, agent_id: str) -> dict[str, Any]:
        agent = self.store.get_agent(agent_id)
        if agent is None:
            raise ValueError("agent not registered")
        return agent

    def _require_operator(self, agent_id: str) -> dict[str, Any]:
        agent = self._require_agent(agent_id)
        if agent.get("agent_type") != OPERATOR_AGENT_TYPE:
            raise ValueError("agent is not an operator")
        return agent

    def _require_root_operator(self, agent_id: str) -> dict[str, Any]:
        operator = self._require_operator(agent_id)
        logical_operator_id = self._logical_operator_agent_id(operator)
        if logical_operator_id != agent_id or self._is_operator_fork_agent(operator):
            raise ValueError("operation requires the root operator session")
        return operator

    def _require_caller(self, agent_id: str) -> dict[str, Any]:
        agent = self._require_agent(agent_id)
        if agent.get("agent_type") == OPERATOR_AGENT_TYPE:
            raise ValueError("target agent must be a caller")
        return agent

    def _logical_operator_agent_id(self, operator: dict[str, Any]) -> str:
        metadata = operator.get("metadata") if isinstance(operator.get("metadata"), dict) else {}
        if str(metadata.get("operator_role") or "").strip().lower() == "fork":
            logical = str(metadata.get("logical_operator_id") or "").strip()
            if logical:
                return logical
        fork = self.store.get_operator_fork_for_agent(str(operator.get("agent_id") or ""))
        if fork is not None:
            logical = str(fork.get("logical_operator_agent_id") or "").strip()
            if logical:
                return logical
        return str(operator["agent_id"])

    def _agent_resolves_to_logical_operator(
        self,
        agent_id: str,
        logical_operator_id: str,
    ) -> bool:
        normalized_agent_id = str(agent_id or "").strip()
        if not normalized_agent_id:
            return False
        if normalized_agent_id == logical_operator_id:
            return True
        agent = self.store.get_agent(normalized_agent_id)
        if agent is None or agent.get("agent_type") != OPERATOR_AGENT_TYPE:
            return False
        return self._logical_operator_agent_id(agent) == logical_operator_id

    def local_codex_host_id(self) -> str:
        return os.getenv("AGENT_PBX_CODEX_HOST_ID", "").strip() or socket.gethostname()

    def operator_tmux_session_name(self) -> str:
        return (
            os.getenv(OPERATOR_TMUX_SESSION_ENV, DEFAULT_OPERATOR_TMUX_SESSION).strip()
            or DEFAULT_OPERATOR_TMUX_SESSION
        )

    def _validated_knowledge_source_fork_id(
        self,
        *,
        logical_operator_id: str,
        source_agent_id: str,
        source_operator_fork_id: str | None,
    ) -> str | None:
        fork_id = str(source_operator_fork_id or "").strip()
        if not fork_id:
            return None
        fork = self.store.get_operator_fork(fork_id) or self.store.get_operator_fork_for_agent(fork_id)
        if fork is None:
            raise ValueError("source_operator_fork_id not found")
        if str(fork.get("logical_operator_agent_id") or "") != logical_operator_id:
            raise ValueError("source_operator_fork_id belongs to a different operator")
        if str(fork.get("fork_agent_id") or "") != source_agent_id:
            raise ValueError("source_operator_fork_id does not match source_agent_id")
        return str(fork["operator_fork_id"])

    def _validated_handoff_target_fork_id(
        self,
        *,
        target_logical_operator_id: str,
        target_caller_agent_id: str | None,
        target_operator_fork_id: str | None,
    ) -> str | None:
        fork_id = str(target_operator_fork_id or "").strip()
        if not fork_id:
            return None
        fork = self.store.get_operator_fork(fork_id) or self.store.get_operator_fork_for_agent(fork_id)
        if fork is None:
            raise ValueError("target_operator_fork_id not found")
        if str(fork.get("logical_operator_agent_id") or "") != target_logical_operator_id:
            raise ValueError("target_operator_fork_id belongs to a different operator")
        if target_caller_agent_id and str(fork.get("source_caller_agent_id") or "") != target_caller_agent_id:
            raise ValueError("target_operator_fork_id source caller does not match target_caller_agent_id")
        return str(fork["operator_fork_id"])

    def _validate_knowledge_participant(
        self,
        link: dict[str, Any],
        agent_id: str,
    ) -> None:
        participants = {
            str(link.get("source_agent_id") or ""),
            str(link.get("target_agent_id") or ""),
            str(link.get("logical_operator_agent_id") or ""),
            str(link.get("operator_agent_id") or ""),
        }
        if agent_id not in participants:
            raise ValueError("knowledge turn participant is not part of the link")

    @staticmethod
    def _normalize_knowledge_link_type(link_type: str) -> str:
        normalized = str(link_type or "domain_context").strip().lower()
        if normalized not in KNOWLEDGE_LINK_TYPES:
            raise ValueError("link_type must be handoff, consult, domain_context, or review_context")
        return normalized

    @staticmethod
    def _normalize_knowledge_link_status(status: str) -> str:
        normalized = str(status or "active").strip().lower()
        if normalized not in KNOWLEDGE_LINK_STATUSES:
            raise ValueError("status must be proposed, active, closed, canceled, or cancelled")
        return normalized

    @staticmethod
    def _normalize_knowledge_turn_type(turn_type: str) -> str:
        normalized = str(turn_type or "note").strip().lower()
        if normalized not in KNOWLEDGE_TURN_TYPES:
            raise ValueError("turn_type must be handoff, question, answer, or note")
        return normalized

    @staticmethod
    def _normalize_handoff_status(status: str) -> str:
        normalized = str(status or "").strip().lower()
        if normalized not in HANDOFF_STATUSES:
            raise ValueError("handoff status is invalid")
        return normalized

    @staticmethod
    def _normalize_operator_kb_status(status: str | None) -> str:
        normalized = str(status or "proposed").strip().lower()
        if normalized not in OPERATOR_KB_STATUSES:
            raise ValueError("KB status is invalid")
        return normalized

    @staticmethod
    def _normalize_operator_kb_scope(scope: str | None) -> str:
        normalized = str(scope or "project").strip().lower()
        if normalized not in OPERATOR_KB_SCOPES:
            raise ValueError("KB scope is invalid")
        return normalized

    @staticmethod
    def _normalize_operator_kb_redaction_status(status: str | None) -> str:
        normalized = str(status or "unreviewed").strip().lower()
        if normalized not in OPERATOR_KB_REDACTION_STATUSES:
            raise ValueError("KB redaction status is invalid")
        return normalized

    @staticmethod
    def _normalize_operator_kb_seed_run_status(status: str | None) -> str:
        normalized = str(status or "requested").strip().lower()
        if normalized not in OPERATOR_KB_SEED_RUN_STATUSES:
            raise ValueError("KB seed run status is invalid")
        return normalized

    @staticmethod
    def _operator_kb_content_hash(
        *,
        logical_operator_id: str,
        title: str,
        summary: str,
        body: str,
    ) -> str:
        text = "\0".join(
            [
                str(logical_operator_id or ""),
                str(title or "").strip().lower(),
                str(summary or "").strip().lower(),
                str(body or "").strip(),
            ]
        )
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    @staticmethod
    def _operator_kb_candidates_from_report(report: dict[str, Any]) -> list[Any]:
        metadata = report.get("metadata") if isinstance(report.get("metadata"), dict) else {}
        candidates: list[Any] = []
        for key in OPERATOR_KB_REPORT_CANDIDATE_KEYS:
            value = metadata.get(key)
            if isinstance(value, list):
                candidates.extend(value)
            elif isinstance(value, dict):
                candidates.append(value)
        return candidates

    @staticmethod
    def _truthy_metadata_flag(value: Any) -> bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return bool(value)
        return str(value or "").strip().lower() in {"1", "true", "yes", "on"}

    def _metadata_with_requested_kb_context(
        self,
        metadata: dict[str, Any],
        *,
        operator_agent_id: str,
        target_operator_agent_id: str | None,
        default_query: str,
    ) -> dict[str, Any]:
        payload = dict(metadata)
        if isinstance(payload.get("kb_context"), dict):
            return payload
        include_context = self._truthy_metadata_flag(payload.get("include_kb_context"))
        query = str(
            payload.get("kb_query")
            or payload.get("knowledge_query")
            or (default_query if include_context else "")
        ).strip()
        if not query:
            return payload
        try:
            context = self.kb_context_for_request(
                operator_agent_id=operator_agent_id,
                target_operator_agent_id=target_operator_agent_id,
                query=query,
                scope=(
                    str(payload.get("kb_scope") or "").strip()
                    or str(payload.get("scope") or "").strip()
                    or None
                ),
                project=(
                    str(payload.get("kb_project") or "").strip()
                    or str(payload.get("project") or "").strip()
                    or None
                ),
                repo_root=(
                    str(payload.get("kb_repo_root") or "").strip()
                    or str(payload.get("repo_root") or "").strip()
                    or None
                ),
                tags=(
                    payload.get("kb_tags")
                    if isinstance(payload.get("kb_tags"), list)
                    else []
                ),
                include_expired=self._truthy_metadata_flag(
                    payload.get("kb_include_expired")
                ),
                include_proposed=self._truthy_metadata_flag(
                    payload.get("kb_include_proposed")
                ),
                semantic=not (
                    "kb_semantic" in payload
                    and not self._truthy_metadata_flag(payload.get("kb_semantic"))
                ),
                limit=int(payload.get("kb_limit") or 5),
            )
        except Exception as exc:  # noqa: BLE001 - handoff should still be creatable.
            payload["kb_context_error"] = str(exc)
            return payload
        payload["kb_context"] = context
        payload["kb_context_satisfied"] = bool(context.get("satisfied_by_kb"))
        return payload

    @staticmethod
    def _handoff_kb_context_lines(handoff: dict[str, Any]) -> list[str]:
        metadata = handoff.get("metadata") if isinstance(handoff.get("metadata"), dict) else {}
        context = metadata.get("kb_context") if isinstance(metadata.get("kb_context"), dict) else None
        if context is None:
            return ["KB context:", "- none requested"]
        entries = (
            context.get("kb_entries")
            if isinstance(context.get("kb_entries"), list)
            else []
        )
        lines = [
            "KB context:",
            f"- query: {context.get('query') or '-'}",
            f"- satisfied: {'yes' if context.get('satisfied_by_kb') else 'no'}",
        ]
        if not entries:
            lines.append("- matches: none")
            return lines
        lines.append("Matches:")
        for entry in entries[:5]:
            if not isinstance(entry, dict):
                continue
            body = str(entry.get("body") or "").strip()
            excerpt = body[:800] + ("..." if len(body) > 800 else "")
            tags = entry.get("tags") if isinstance(entry.get("tags"), list) else []
            lines.extend(
                [
                    f"- {entry.get('kb_id')}: {entry.get('title') or '-'}",
                    f"  summary: {entry.get('summary') or '-'}",
                    f"  tags: {', '.join(str(tag) for tag in tags) or '-'}",
                    "  body:",
                    *[f"    {line}" for line in excerpt.splitlines() or ["-"]],
                ]
            )
        return lines

    @staticmethod
    def _operator_kb_redaction_status(
        *,
        title: str,
        summary: str,
        body: str,
        metadata: dict[str, Any],
    ) -> str:
        text = "\n".join(
            [
                str(title or ""),
                str(summary or ""),
                str(body or ""),
                str(metadata or {}),
            ]
        )
        for pattern in OPERATOR_KB_SECRET_PATTERNS:
            if pattern.search(text):
                return "needs_review"
        return "clean"

    @staticmethod
    def _operator_kb_body_from_link(
        link: dict[str, Any],
        turns: list[dict[str, Any]],
    ) -> str:
        lines = [
            "# Operator Knowledge Link Snapshot",
            "",
            f"Knowledge link: {link.get('link_id')}",
            f"Link type: {link.get('link_type')}",
            f"Source agent: {link.get('source_agent_id')}",
            f"Target agent: {link.get('target_agent_id')}",
            f"Status: {link.get('status')}",
            "",
            "## Summary",
            "",
            str(link.get("summary") or "No summary recorded."),
            "",
            "## Turns",
            "",
        ]
        if not turns:
            lines.append("No turns selected.")
            return "\n".join(lines)
        sorted_turns = sorted(
            turns,
            key=lambda turn: (
                float(turn.get("created_at") or 0.0),
                str(turn.get("turn_id") or ""),
            ),
        )
        for turn in sorted_turns:
            lines.extend(
                [
                    f"### {turn.get('turn_type') or 'turn'} {turn.get('turn_id')}",
                    "",
                    f"Sender: {turn.get('sender_agent_id')}",
                    f"Recipient: {turn.get('recipient_agent_id')}",
                    f"Delivery: {turn.get('delivery_status')}",
                    "",
                    str(turn.get("message") or ""),
                    "",
                ]
            )
        return "\n".join(lines).strip()

    @staticmethod
    def _float_or_none(value: Any) -> float | None:
        if value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _knowledge_turn_message(
        *,
        link: dict[str, Any],
        message: str,
        turn_type: str,
    ) -> str:
        return "\n".join(
            [
                "Operator knowledge transfer",
                "",
                f"Knowledge link: {link.get('link_id')}",
                f"Link type: {link.get('link_type')}",
                f"Turn type: {turn_type}",
                f"Source agent: {link.get('source_agent_id')}",
                f"Target agent: {link.get('target_agent_id')}",
                "",
                message,
                "",
                "Use Agent PBX reports for questions, answers, and completion evidence. "
                "This knowledge link does not change operator fork ownership or source permissions.",
            ]
        )

    def _record_knowledge_turn_event(
        self,
        *,
        link: dict[str, Any],
        turn: dict[str, Any],
        operator_agent_id: str,
        command: dict[str, Any] | None,
    ) -> None:
        payload = {
            "link_id": link.get("link_id"),
            "turn_id": turn.get("turn_id"),
            "operator_agent_id": operator_agent_id,
            "logical_operator_agent_id": link.get("logical_operator_agent_id"),
            "source_agent_id": link.get("source_agent_id"),
            "target_agent_id": link.get("target_agent_id"),
            "sender_agent_id": turn.get("sender_agent_id"),
            "recipient_agent_id": turn.get("recipient_agent_id"),
            "turn_type": turn.get("turn_type"),
            "delivery_status": turn.get("delivery_status"),
            "command_id": command.get("command_id") if command else None,
            "command_status": command.get("status") if command else None,
        }
        self.store.append_event(
            "operator_knowledge_turn_delivered",
            payload,
            str(link.get("link_id") or ""),
        )

    def _fork_blocked_reason(
        self,
        *,
        source_session_id: str,
        source_cwd: str,
        source_host_id: str | None,
        local_host_id: str,
    ) -> str | None:
        if not source_session_id:
            return "caller metadata.codex_session_id is required before creating an operator fork"
        if not source_cwd:
            return "caller metadata.cwd is required before creating an operator fork"
        if source_host_id and source_host_id not in {local_host_id, "local", "localhost"}:
            return (
                "caller Codex session is not on the TUI/server host; "
                f"caller host={source_host_id}, local host={local_host_id}"
            )
        return None

    @staticmethod
    def normalize_fork_track_id(fork_track_id: str | None) -> str:
        normalized = ID_SAFE.sub("-", str(fork_track_id or DEFAULT_FORK_TRACK_ID))
        normalized = normalized.strip("-._").lower()
        return normalized[:80] or DEFAULT_FORK_TRACK_ID

    @staticmethod
    def normalize_fork_label(value: str | None, *, default: str) -> str:
        normalized = ID_SAFE.sub("-", str(value or default))
        normalized = normalized.strip("-._").lower()
        return normalized[:80] or default

    @staticmethod
    def default_fork_agent_id(
        logical_operator_agent_id: str,
        source_caller_agent_id: str,
        source_codex_session_id: str,
        *,
        fork_track_id: str | None = None,
    ) -> str:
        resolved_track_id = OperatorService.normalize_fork_track_id(fork_track_id)
        track_suffix = (
            ""
            if resolved_track_id == DEFAULT_FORK_TRACK_ID
            else f"-{resolved_track_id}"
        )
        base = ID_SAFE.sub(
            "-",
            f"{logical_operator_agent_id}-fork-{source_caller_agent_id}{track_suffix}",
        )
        base = base.strip("-") or "operator-fork"
        digest_key = (
            f"{logical_operator_agent_id}:{source_caller_agent_id}:"
            f"{source_codex_session_id}"
        )
        if resolved_track_id != DEFAULT_FORK_TRACK_ID:
            digest_key = f"{digest_key}:{resolved_track_id}"
        digest = hashlib.sha256(
            digest_key.encode("utf-8")
        ).hexdigest()[:8]
        return f"{base[:96]}-{digest}"
