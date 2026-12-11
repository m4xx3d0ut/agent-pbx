from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum
import hashlib
import json
import re
from typing import Any, Callable, Mapping

from . import tmux as tmux_support
from .runtime_tmux import process_start_ticks, runtime_mapping_tmux_binary
from .schemas import CommandCreateRequest
from .security import now_ts
from .store import Store
from .terminal_delivery_repository import TerminalDeliveryRepository
from .tmux_binary import configured_tmux_binary


TERMINAL_DELIVERY_API_VERSION = "agent-pbx.idle-target-delivery/v1"
NOHUP_MODE = "nohup"
DIRECT_DELIVERY_MODES = frozenset({"auto", "tmux"})
RUNTIME_READY_STATES = frozenset({"ready", "complete", "waiting_user"})
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
ANSI_CSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
ANSI_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
CODEX_INPUT_PROMPT_RE = re.compile(r"^\s*›\s*(?P<body>.*?)\s*$")
CODEX_INPUT_PLACEHOLDERS = ("ask codex to do anything", "write a task")
CODEX_FOOTER_RE = re.compile(
    r"^(?:\? for shortcuts|← for agents|(?:gpt-[\w.\-]+|o[134][\w.\-]*|codex[\w.\-]*)\b.* · )",
    re.IGNORECASE,
)
CODEX_STYLED_HINT_RE = re.compile(
    r"^(?P<styles>(?:\s|\x1b\[[0-9;]*m)*)(?P<text>[^\x1b]+?)(?:\x1b\[0?m)?\s*$"
)

SECURITY_PROMPT_MARKERS = (
    "approval required",
    "do you want to allow",
    "enter your password",
    "credential required",
    "confirm destructive",
    "press enter to confirm",
)

STARTUP_OVERLAY_MARKERS = (
    "starting codex",
    "initializing codex",
    "connecting to codex",
    "loading codex session",
)

MODEL_OVERLAY_MARKERS = (
    "select a model",
    "choose a model",
    "model selection",
    "model announcement",
)

UPDATE_OVERLAY_MARKERS = (
    "checking for updates",
    "update available",
    "installing update",
    "upgrade codex",
)

THINKING_OVERLAY_MARKERS = (
    "response taking extra thought",
    "retry with a faster model",
)


class IdleTargetDeliveryOutcome(str, Enum):
    DELIVERED = "delivered"
    QUEUED = "queued"
    TARGET_NOT_READY = "target_not_ready"
    OVERLAY_ACTIVE = "overlay_active"
    AMBIGUOUS = "ambiguous"
    BLOCKED = "blocked"
    STALE_MAPPING = "stale_mapping"


@dataclass(frozen=True, slots=True)
class TerminalReadiness:
    ready: bool
    outcome: IdleTargetDeliveryOutcome
    reason_code: str
    overlay: str | None = None


@dataclass(frozen=True, slots=True)
class RuntimeReadinessProvenance:
    """Bounded evidence explaining the runtime gate for one delivery decision."""

    source: str
    state: str
    observed_at: float | None
    projection_only: bool
    reason_code: str

    def public_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "state": self.state,
            "observed_at": self.observed_at,
            "projection_only": self.projection_only,
            "reason_code": self.reason_code,
        }


@dataclass(frozen=True, slots=True)
class IdleTargetDeliveryRequest:
    request_id: str
    entity_id: str
    message: str
    requested_delivery: str
    source: str
    payload: Mapping[str, Any]
    expected_codex_session_id: str | None = None
    expected_target_sha256: str | None = None
    before_send: Callable[[], bool] | None = None


@dataclass(frozen=True, slots=True)
class ManagedTerminalIdentity:
    entity_id: str
    codex_session_id: str
    server_mode: str
    server_id: str
    socket_path: str
    session_name: str
    window_id: str
    pane_id: str
    pane_pid: int
    process_start_ticks: int
    runtime_generation: str
    workspace_path: str
    workspace_set_digest: str
    authority_profile: str

    def public_dict(self) -> dict[str, Any]:
        return {
            "entity_id": self.entity_id,
            "codex_session_id": self.codex_session_id,
            "server_mode": self.server_mode,
            "server_id": self.server_id,
            "socket_path": self.socket_path,
            "session_name": self.session_name,
            "window_id": self.window_id,
            "pane_id": self.pane_id,
            "pane_pid": self.pane_pid,
            "process_start_ticks": self.process_start_ticks,
            "runtime_generation": self.runtime_generation,
            "workspace_path": self.workspace_path,
            "workspace_set_digest": self.workspace_set_digest,
            "authority_profile": self.authority_profile,
        }

    def digest(self) -> str:
        encoded = json.dumps(
            self.public_dict(),
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True, slots=True)
class IdleTargetDeliveryResult:
    request_id: str
    command_id: str
    entity_id: str
    outcome: IdleTargetDeliveryOutcome
    reason_code: str
    reason: str
    target_identity_sha256: str | None
    target_identity: Mapping[str, Any] | None
    replayed: bool
    writer_client_id: str | None
    readiness_provenance: Mapping[str, Any] | None = None
    tmux_progress: Mapping[str, Any] | None = None
    input_phase: str | None = None

    def public_dict(self) -> dict[str, Any]:
        result = {
            "api_version": TERMINAL_DELIVERY_API_VERSION,
            "request_id": self.request_id,
            "command_id": self.command_id,
            "entity_id": self.entity_id,
            "outcome": self.outcome.value,
            "reason_code": self.reason_code,
            "reason": self.reason[:400],
            "target_identity_sha256": self.target_identity_sha256,
            "target_identity": dict(self.target_identity or {}),
            "replayed": self.replayed,
            "writer_client_id": self.writer_client_id,
            "readiness_provenance": dict(self.readiness_provenance or {}),
        }
        if self.tmux_progress:
            result["tmux_progress"] = dict(self.tmux_progress)
        if self.input_phase:
            result["input_phase"] = self.input_phase
        return result


class IdleTargetDeliveryError(ValueError):
    def __init__(self, result: IdleTargetDeliveryResult) -> None:
        self.result = result
        super().__init__(f"{result.outcome.value}: {result.reason}")


class _ClassifiedDeliveryError(RuntimeError):
    def __init__(
        self,
        outcome: IdleTargetDeliveryOutcome,
        reason_code: str,
        reason: str,
        *,
        readiness_provenance: Mapping[str, Any] | None = None,
    ) -> None:
        self.outcome = outcome
        self.reason_code = reason_code
        self.reason = reason
        self.readiness_provenance = dict(readiness_provenance or {})
        super().__init__(reason)


def _has_codex_divider_footer(lines: list[str]) -> bool:
    return bool(
        len(lines) == 3
        and re.fullmatch("─+", lines[0])
        and CODEX_FOOTER_RE.match(lines[1])
        and lines[2].casefold().startswith(("← for agents", "? for shortcuts"))
    )


def classify_codex_terminal_capture(captured: str) -> TerminalReadiness:
    """Classify a bounded terminal tail without retaining terminal content."""

    cleaned = ANSI_OSC_RE.sub("", ANSI_CSI_RE.sub("", str(captured or "")))
    cleaned = "".join(
        character
        for character in cleaned
        if character in {"\n", "\t"} or ord(character) >= 32
    )
    lines = [line.strip() for line in cleaned.splitlines() if line.strip()]
    tail = lines[-12:]
    normalized = "\n".join(tail).casefold()
    if any(marker in normalized for marker in SECURITY_PROMPT_MARKERS):
        return TerminalReadiness(
            ready=False,
            outcome=IdleTargetDeliveryOutcome.BLOCKED,
            reason_code="security_prompt_active",
        )
    for overlay, markers in (
        ("startup", STARTUP_OVERLAY_MARKERS),
        ("model", MODEL_OVERLAY_MARKERS),
        ("update", UPDATE_OVERLAY_MARKERS),
        ("thinking", THINKING_OVERLAY_MARKERS),
    ):
        if any(marker in normalized for marker in markers):
            return TerminalReadiness(
                ready=False,
                outcome=IdleTargetDeliveryOutcome.OVERLAY_ACTIVE,
                reason_code=f"{overlay}_overlay_active",
                overlay=overlay,
            )
    bottom_band = tail[-4:]
    for index, line in enumerate(bottom_band):
        prompt = CODEX_INPUT_PROMPT_RE.fullmatch(line)
        if prompt is None:
            continue
        prompt_body = prompt.group("body").strip().casefold()
        known_body = not prompt_body or prompt_body in CODEX_INPUT_PLACEHOLDERS
        if not known_body:
            continue
        footer = bottom_band[index + 1 :]
        if _has_codex_divider_footer(footer):
            footer = footer[1:]
        footer_is_composer_status = all(
            " · " in item
            or item.casefold().startswith(("← for agents", "? for shortcuts"))
            for item in footer
        )
        if footer_is_composer_status:
            return TerminalReadiness(
                ready=True,
                outcome=IdleTargetDeliveryOutcome.DELIVERED,
                reason_code="input_prompt_ready",
            )
    return TerminalReadiness(
        ready=False,
        outcome=IdleTargetDeliveryOutcome.TARGET_NOT_READY,
        reason_code="input_prompt_not_ready",
    )


def codex_composer_is_empty(frame: tmux_support.TmuxPaneFrame) -> bool:
    """Require the live cursor at an empty composer, away from transcript history."""

    if not 0 <= frame.cursor_y < len(frame.lines):
        return False
    raw_prompt = frame.lines[frame.cursor_y]
    prompt = ANSI_CSI_RE.sub("", raw_prompt)
    marker = len(prompt) - len(prompt.lstrip(" "))
    if frame.cursor_x not in range(marker + 1, marker + 4):
        return False
    matched = CODEX_INPUT_PROMPT_RE.fullmatch(prompt)
    if matched is None or prompt[: frame.cursor_x].strip() != "›":
        return False
    body = matched.group("body").strip().casefold()
    if body:
        hint = CODEX_STYLED_HINT_RE.fullmatch(raw_prompt.partition("›")[2])
        styles = re.findall(r"\x1b\[([0-9;]*)m", hint["styles"]) if hint else []
        if (
            body not in CODEX_INPUT_PLACEHOLDERS
            or not styles
            or styles[-1] not in {"2", "90", "38;5;8", "0;2", "0;90", "0;38;5;8"}
        ):
            return False
    tail = [
        ANSI_CSI_RE.sub("", line).strip()
        for line in frame.lines[frame.cursor_y + 1 :]
    ]
    while tail and not tail[-1]:
        tail.pop()
    if not tail:
        return True
    # A literal rule in a multiline draft does not have Codex's rendered
    # separator style. Keep the new form as strict as the styled prompt hint.
    if _has_codex_divider_footer(tail):
        return bool(
            re.match(
                r"^\s*\x1b\[38;2;128;128;128m─",
                frame.lines[frame.cursor_y + 1],
            )
        )
    # A multiline draft may itself contain footer-looking text. Accept only
    # the consecutive status rows directly after the composer's blank separator.
    if tail[0] or not 2 <= len(tail) <= 3:
        return False
    return all(CODEX_FOOTER_RE.match(line) for line in tail[1:])


class IdleTargetDeliveryService:
    """Fail-closed exact-target delivery for managed Codex terminals."""

    def __init__(
        self,
        store: Store,
        *,
        runtime_snapshot: Callable[[str], Mapping[str, Any]] | None = None,
        tmux_bin: str = "tmux",
        writer_lease_seconds: float = 15.0,
        repository: TerminalDeliveryRepository | None = None,
    ) -> None:
        self.store = store
        self.repository = repository or TerminalDeliveryRepository(store)
        self.runtime_snapshot = runtime_snapshot
        self.tmux_bin = configured_tmux_binary(tmux_bin)
        self.writer_lease_seconds = max(5.0, min(60.0, writer_lease_seconds))

    def deliver(self, request: IdleTargetDeliveryRequest) -> IdleTargetDeliveryResult:
        request_id = str(request.request_id or "").strip()
        entity_id = str(request.entity_id or "").strip()
        message = str(request.message or "")
        requested = str(request.requested_delivery or "auto").strip().lower()
        source = str(request.source or "").strip()
        if not request_id or len(request_id) > 240:
            raise ValueError("idle delivery request_id must contain 1-240 characters")
        if not entity_id or len(entity_id) > 120:
            raise ValueError("idle delivery entity_id must contain 1-120 characters")
        if not message:
            raise ValueError("idle delivery message is required")
        if requested not in {"auto", "queue", "tmux"}:
            raise ValueError("idle delivery mode must be auto, queue, or tmux")
        if not source or len(source) > 120:
            raise ValueError("idle delivery source must contain 1-120 characters")

        agent = self.store.get_agent(entity_id)
        if agent is None:
            return self._record_without_agent(
                request,
                outcome=IdleTargetDeliveryOutcome.BLOCKED,
                reason_code="entity_not_registered",
                reason="target entity is not registered",
            )
        metadata = agent.get("metadata") if isinstance(agent.get("metadata"), dict) else {}
        expected_session = request.expected_codex_session_id
        if expected_session and expected_session != (
            metadata.get("fork_codex_session_id") or metadata.get("last_resume_codex_session_id")
            or metadata.get("codex_session_id")
        ):
            return self._record_without_agent(
                request,
                outcome=IdleTargetDeliveryOutcome.STALE_MAPPING,
                reason_code="recipient_thread_changed",
                reason="target Codex thread differs from the accepted message",
            )
        pbx_mode = str(metadata.get("pbx_mode") or "report").strip().lower()
        resolved = requested
        if requested == "auto":
            resolved = "queue" if pbx_mode == NOHUP_MODE else "tmux"
        message_sha256 = hashlib.sha256(message.encode("utf-8")).hexdigest()
        request_sha256 = self._request_sha256(
            request=request,
            resolved_delivery=resolved,
            message_sha256=message_sha256,
        )
        audit_payload = {
            **dict(request.payload),
            "source": source,
            "requested_delivery": requested,
            "resolved_delivery": resolved,
            "delivery_mode": resolved,
            "message_sha256": message_sha256,
            "message_bytes": len(message.encode("utf-8")),
        }

        if resolved == "queue":
            if pbx_mode != NOHUP_MODE:
                return self._record_direct_outcome(
                    request=request,
                    request_sha256=request_sha256,
                    audit_payload=audit_payload,
                    outcome=IdleTargetDeliveryOutcome.BLOCKED,
                    reason_code="queue_requires_explicit_nohup",
                    reason="queue delivery is permitted only for an explicit nohup target",
                )
            queued_payload = {**audit_payload, "message": message}
            command, created = self.repository.create_idempotent_command(
                CommandCreateRequest(
                    agent_id=entity_id,
                    type="send_input",
                    payload=queued_payload,
                ),
                delivery_request_id=request_id,
                delivery_request_sha256=request_sha256,
                status="queued",
            )
            result = IdleTargetDeliveryResult(
                request_id=request_id,
                command_id=str(command["command_id"]),
                entity_id=entity_id,
                outcome=IdleTargetDeliveryOutcome.QUEUED,
                reason_code="explicit_nohup_queue",
                reason="delivery was queued for the explicit nohup target",
                target_identity_sha256=None,
                target_identity=None,
                replayed=not created,
                writer_client_id=None,
            )
            if created:
                self._append_audit(result)
            return result

        return self._deliver_managed_terminal(
            request=request,
            request_sha256=request_sha256,
            audit_payload=audit_payload,
            agent=agent,
        )

    def command_for_result(self, result: IdleTargetDeliveryResult) -> dict[str, Any]:
        command = self.store.get_command(result.command_id)
        if command is None:
            raise RuntimeError("idle delivery command is unavailable")
        return command

    def _deliver_managed_terminal(
        self,
        *,
        request: IdleTargetDeliveryRequest,
        request_sha256: str,
        audit_payload: dict[str, Any],
        agent: Mapping[str, Any],
    ) -> IdleTargetDeliveryResult:
        command, created = self.repository.create_idempotent_command(
            CommandCreateRequest(
                agent_id=request.entity_id,
                type="send_input",
                payload=audit_payload,
            ),
            delivery_request_id=request.request_id,
            delivery_request_sha256=request_sha256,
            status="preparing",
        )
        if not created:
            return self._replay_result(request, command)
        command_id = str(command["command_id"])
        writer_client_id = self._writer_client_id(request.request_id)
        identity: ManagedTerminalIdentity | None = None
        readiness_provenance: dict[str, Any] = {}
        lease_acquired = False
        send_attempted = False
        progress: dict[str, Any] = {}
        try:
            identity = self.resolve_managed_identity(agent)
            if (
                request.expected_target_sha256 is not None
                and identity.digest() != request.expected_target_sha256
            ):
                raise _ClassifiedDeliveryError(
                    IdleTargetDeliveryOutcome.STALE_MAPPING,
                    "handoff_retry_target_changed",
                    "managed runtime no longer matches the prior handoff target",
                )
            if request.expected_codex_session_id and (
                identity.codex_session_id != request.expected_codex_session_id
            ):
                raise _ClassifiedDeliveryError(
                    IdleTargetDeliveryOutcome.STALE_MAPPING,
                    "recipient_thread_changed",
                    "managed terminal belongs to a different Codex thread",
                )
            runtime_provenance = self._validate_runtime_snapshot(identity)
            readiness_provenance = {
                "runtime": runtime_provenance.public_dict(),
            }
            terminal_readiness = self._validate_terminal(identity)
            readiness_provenance = self._readiness_provenance(
                runtime_provenance,
                terminal_readiness,
            )
            try:
                leased = self.store.acquire_tmux_writer_lease(
                    identity.entity_id,
                    client_id=writer_client_id,
                    ttl_seconds=self.writer_lease_seconds,
                )
            except ValueError as exc:
                raise _ClassifiedDeliveryError(
                    IdleTargetDeliveryOutcome.BLOCKED,
                    "writer_lease_unavailable",
                    str(exc),
                ) from exc
            lease_acquired = True
            if (
                not leased.get("writer_lease_active")
                or str(leased.get("writer_client_id") or "") != writer_client_id
            ):
                raise _ClassifiedDeliveryError(
                    IdleTargetDeliveryOutcome.BLOCKED,
                    "writer_lease_not_owned",
                    "delivery did not acquire the exact runtime writer lease",
                )
            refreshed_agent = self.store.get_agent(identity.entity_id)
            if refreshed_agent is None:
                raise _ClassifiedDeliveryError(
                    IdleTargetDeliveryOutcome.STALE_MAPPING,
                    "entity_changed_after_writer_lease",
                    "target entity disappeared after writer lease acquisition",
                )
            refreshed = self.resolve_managed_identity(refreshed_agent)
            if refreshed != identity:
                raise _ClassifiedDeliveryError(
                    IdleTargetDeliveryOutcome.STALE_MAPPING,
                    "mapping_changed_after_writer_lease",
                    "managed runtime identity changed after writer lease acquisition",
                )
            runtime_provenance = self._validate_runtime_snapshot(refreshed)
            readiness_provenance = {
                "runtime": runtime_provenance.public_dict(),
            }
            terminal_readiness = self._validate_terminal(refreshed)
            readiness_provenance = self._readiness_provenance(
                runtime_provenance,
                terminal_readiness,
            )
            tmux_bin = runtime_mapping_tmux_binary(
                self.store.get_tmux_runtime_mapping(refreshed.entity_id) or {}
            )
            if request.before_send is not None and not request.before_send():
                raise _ClassifiedDeliveryError(
                    IdleTargetDeliveryOutcome.BLOCKED,
                    "handoff_approval_no_longer_current",
                    "handoff approval is expired or no longer current",
                )

            def record_stage(stage: str) -> None:
                if stage in {"paste_started", "submit_started"}:
                    current = self.store.get_tmux_runtime_mapping(refreshed.entity_id) or {}
                    if (
                        current.get("writer_client_id") != writer_client_id
                        or current.get("writer_lease_active") is not True
                        or runtime_mapping_tmux_binary(current) != tmux_bin
                        or self.resolve_managed_identity(
                            self.store.get_agent(refreshed.entity_id) or {}
                        ) != refreshed
                    ):
                        raise tmux_support.TmuxDeliveryError(stage, "writer_or_runtime_changed")
                    self.validate_managed_pane_identity(refreshed)
                if (
                    stage == "paste_started"
                    and request.before_send is not None
                    and not request.before_send()
                ):
                    raise tmux_support.TmuxDeliveryError(stage, "handoff_approval_no_longer_current")
                progress.update(
                    stage=stage,
                    paste_may_remain=True,
                )
                self.repository.record_progress(command_id, {
                    "target_identity_sha256": refreshed.digest(),
                    "target_identity": refreshed.public_dict(),
                    "tmux_progress": progress,
                })

            send_attempted = True
            tmux_support.send_text(
                refreshed.pane_id,
                request.message,
                tmux_bin=tmux_bin,
                socket_path=refreshed.socket_path,
                on_delivery_stage=record_stage,
            )
            result = self._result(
                request=request,
                command_id=command_id,
                outcome=IdleTargetDeliveryOutcome.DELIVERED,
                reason_code="input_prompt_delivered",
                reason="message was delivered to the exact idle managed terminal",
                identity=refreshed,
                writer_client_id=writer_client_id,
                readiness_provenance=readiness_provenance,
            )
        except _ClassifiedDeliveryError as exc:
            if exc.readiness_provenance:
                readiness_provenance.update(exc.readiness_provenance)
            result = self._result(
                request=request,
                command_id=command_id,
                outcome=IdleTargetDeliveryOutcome.AMBIGUOUS if progress else exc.outcome,
                reason_code="delivery_result_ambiguous" if progress else exc.reason_code,
                reason=exc.reason,
                identity=identity,
                writer_client_id=writer_client_id if lease_acquired else None,
                readiness_provenance=readiness_provenance,
            )
        except Exception as exc:  # noqa: BLE001 - partial tmux delivery is ambiguous.
            if isinstance(exc, tmux_support.TmuxDeliveryError):
                progress.update(
                    failed_step=exc.stage,
                    diagnostic=exc.diagnostic,
                    exit_code=exc.exit_code,
                )
            result = self._result(
                request=request,
                command_id=command_id,
                outcome=(
                    IdleTargetDeliveryOutcome.AMBIGUOUS
                    if send_attempted
                    else IdleTargetDeliveryOutcome.BLOCKED
                ),
                reason_code=(
                    "delivery_result_ambiguous"
                    if send_attempted
                    else "delivery_preflight_failed"
                ),
                reason=str(exc) or "managed terminal delivery failed",
                identity=identity,
                writer_client_id=writer_client_id if lease_acquired else None,
                readiness_provenance=readiness_provenance,
            )
        release_error: Exception | None = None
        if lease_acquired:
            try:
                self.store.release_tmux_writer_lease(
                    request.entity_id,
                    client_id=writer_client_id,
                )
            except Exception as exc:  # noqa: BLE001 - cleanup ambiguity is durable.
                release_error = exc
        if release_error is not None:
            result = self._result(
                request=request,
                command_id=command_id,
                outcome=IdleTargetDeliveryOutcome.AMBIGUOUS,
                reason_code="writer_lease_release_failed",
                reason=f"writer lease cleanup failed: {release_error}",
                identity=identity,
                writer_client_id=writer_client_id,
                readiness_provenance=readiness_provenance,
            )
        if request.before_send is not None:
            if result.outcome == IdleTargetDeliveryOutcome.DELIVERED:
                result = replace(result, input_phase="submitted")
            elif result.outcome == IdleTargetDeliveryOutcome.AMBIGUOUS or send_attempted:
                result = replace(result, input_phase="unknown")
            else:
                result = replace(result, input_phase="pre_paste")
        terminal_status = (
            "sent"
            if result.outcome == IdleTargetDeliveryOutcome.DELIVERED
            else result.outcome.value
        )
        payload = result.public_dict()
        if progress:
            payload["tmux_progress"] = progress
        command = self.repository.finish_command(
            command_id,
            expected_status="preparing",
            status=terminal_status,
            result=payload,
        )
        final_result = IdleTargetDeliveryResult(
            request_id=result.request_id,
            command_id=str(command["command_id"]),
            entity_id=result.entity_id,
            outcome=result.outcome,
            reason_code=result.reason_code,
            reason=result.reason,
            target_identity_sha256=result.target_identity_sha256,
            target_identity=result.target_identity,
            replayed=False,
            writer_client_id=result.writer_client_id,
            readiness_provenance=result.readiness_provenance,
            tmux_progress=progress,
            input_phase=result.input_phase,
        )
        self._append_audit(final_result)
        return final_result

    def latest_message_interruption(self, entity_id: str) -> str | None:
        agent = self.store.get_agent(entity_id)
        if agent is None:
            return None
        try:
            identity = self.resolve_managed_identity(agent)
        except _ClassifiedDeliveryError:
            return None
        return self.repository.latest_message_interruption(entity_id, identity.digest())

    def resolve_managed_identity(self, agent: Mapping[str, Any]) -> ManagedTerminalIdentity:
        entity_id = str(agent.get("agent_id") or "").strip()
        mapping = self.store.get_tmux_runtime_mapping(entity_id)
        if mapping is None:
            raise _ClassifiedDeliveryError(
                IdleTargetDeliveryOutcome.STALE_MAPPING,
                "runtime_mapping_missing",
                "exact managed runtime mapping is unavailable",
            )
        if str(mapping.get("state") or "").strip().lower() != "ready":
            raise _ClassifiedDeliveryError(
                IdleTargetDeliveryOutcome.STALE_MAPPING,
                "runtime_mapping_not_ready",
                "managed runtime mapping is not ready",
            )
        metadata = agent.get("metadata") if isinstance(agent.get("metadata"), Mapping) else {}
        codex_session_id = self._first_text(
            metadata.get("fork_codex_session_id"),
            metadata.get("last_resume_codex_session_id"),
            metadata.get("codex_session_id"),
        )
        mapped_session_id = str(mapping.get("codex_session_id") or "").strip()
        workspace_path = self._first_text(
            metadata.get("work_root"),
            metadata.get("cwd"),
        )
        mapped_workspace = str(mapping.get("cwd") or "").strip()
        agent_type = str(agent.get("agent_type") or "caller").strip().lower()
        if agent_type == "operator":
            workspace_digest = str(
                metadata.get("operator_workspace_set_digest") or ""
            ).strip().lower()
            authority_profile = str(
                metadata.get("operator_authority_profile") or ""
            ).strip()
        else:
            # Caller Agents do not have an Operator authority profile or
            # workspace-set receipt.  Their exact managed runtime is still
            # safely bound by entity, project, cwd, Codex session, pane,
            # process start time, and runtime generation.  Derive the caller
            # workspace identity from that durable scope instead of requiring
            # nonsensical Operator-only metadata.
            authority_profile = "caller-runtime"
            workspace_digest = hashlib.sha256(
                json.dumps(
                    {
                        "entity_id": entity_id,
                        "project": str(agent.get("project") or "").strip(),
                        "workspace_path": workspace_path,
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
        required = {
            "codex_session_id": codex_session_id,
            "mapped_codex_session_id": mapped_session_id,
            "server_mode": str(mapping.get("server_mode") or "").strip(),
            "server_id": str(mapping.get("server_id") or "").strip(),
            "socket_path": str(mapping.get("socket_path") or "").strip(),
            "session_name": str(mapping.get("session_name") or "").strip(),
            "window_id": str(mapping.get("window_id") or "").strip(),
            "pane_id": str(mapping.get("pane_id") or "").strip(),
            "workspace_path": workspace_path,
            "mapped_workspace": mapped_workspace,
            "authority_profile": authority_profile,
        }
        missing = [key for key, value in required.items() if not value]
        if missing:
            raise _ClassifiedDeliveryError(
                IdleTargetDeliveryOutcome.STALE_MAPPING,
                "runtime_identity_incomplete",
                "managed runtime identity is incomplete: " + ", ".join(sorted(missing)),
            )
        if codex_session_id != mapped_session_id:
            raise _ClassifiedDeliveryError(
                IdleTargetDeliveryOutcome.STALE_MAPPING,
                "codex_session_mismatch",
                "managed runtime Codex session does not match durable entity metadata",
            )
        if workspace_path != mapped_workspace:
            raise _ClassifiedDeliveryError(
                IdleTargetDeliveryOutcome.STALE_MAPPING,
                "workspace_mismatch",
                "managed runtime workspace does not match durable entity metadata",
            )
        if SHA256_RE.fullmatch(workspace_digest) is None:
            raise _ClassifiedDeliveryError(
                IdleTargetDeliveryOutcome.BLOCKED,
                "workspace_identity_unavailable",
                "managed workspace identity is unavailable",
            )
        try:
            pane_pid = int(mapping.get("pane_pid") or 0)
            start_ticks = int(mapping.get("process_start_ticks") or 0)
        except (TypeError, ValueError) as exc:
            raise _ClassifiedDeliveryError(
                IdleTargetDeliveryOutcome.STALE_MAPPING,
                "process_identity_invalid",
                "managed runtime process identity is invalid",
            ) from exc
        if pane_pid <= 0 or start_ticks <= 0:
            raise _ClassifiedDeliveryError(
                IdleTargetDeliveryOutcome.STALE_MAPPING,
                "process_identity_incomplete",
                "managed runtime process identity is incomplete",
            )
        mapping_metadata = (
            mapping.get("metadata")
            if isinstance(mapping.get("metadata"), Mapping)
            else {}
        )
        generation_declared = (
            "runtime_generation" in mapping_metadata
            or "generation" in mapping_metadata
        )
        raw_generation = mapping_metadata.get(
            "runtime_generation",
            mapping_metadata.get("generation"),
        )
        if generation_declared and (
            isinstance(raw_generation, bool)
            or not isinstance(raw_generation, (str, int))
        ):
            raise _ClassifiedDeliveryError(
                IdleTargetDeliveryOutcome.STALE_MAPPING,
                "runtime_generation_invalid",
                "managed runtime generation evidence is invalid",
            )
        runtime_generation = str(raw_generation or "").strip()
        if generation_declared and not runtime_generation:
            raise _ClassifiedDeliveryError(
                IdleTargetDeliveryOutcome.STALE_MAPPING,
                "runtime_generation_invalid",
                "managed runtime generation evidence is invalid",
            )
        if not generation_declared:
            try:
                created_at = float(mapping.get("created_at") or 0)
            except (TypeError, ValueError):
                created_at = 0
            if created_at <= 0:
                raise _ClassifiedDeliveryError(
                    IdleTargetDeliveryOutcome.STALE_MAPPING,
                    "runtime_generation_unavailable",
                    "managed runtime generation evidence is unavailable",
                )
            runtime_generation = f"mapping-created:{created_at:.6f}"
        if len(runtime_generation) > 128:
            raise _ClassifiedDeliveryError(
                IdleTargetDeliveryOutcome.STALE_MAPPING,
                "runtime_generation_invalid",
                "managed runtime generation evidence is invalid",
            )
        return ManagedTerminalIdentity(
            entity_id=entity_id,
            codex_session_id=codex_session_id,
            server_mode=required["server_mode"],
            server_id=required["server_id"],
            socket_path=required["socket_path"],
            session_name=required["session_name"],
            window_id=required["window_id"],
            pane_id=required["pane_id"],
            pane_pid=pane_pid,
            process_start_ticks=start_ticks,
            runtime_generation=runtime_generation,
            workspace_path=workspace_path,
            workspace_set_digest=workspace_digest,
            authority_profile=authority_profile,
        )

    def _validate_runtime_snapshot(
        self,
        identity: ManagedTerminalIdentity,
    ) -> RuntimeReadinessProvenance:
        if self.runtime_snapshot is None:
            agent = self.store.get_agent(identity.entity_id) or {}
            state = str(agent.get("status") or "").strip().lower()
            return RuntimeReadinessProvenance(
                source="pbx_report_projection",
                state=state or "unknown",
                observed_at=self._optional_float(agent.get("last_seen_at")),
                projection_only=True,
                reason_code="report_projection_not_runtime_authority",
            )
        try:
            snapshot = self.runtime_snapshot(identity.entity_id)
        except Exception as exc:
            raise _ClassifiedDeliveryError(
                IdleTargetDeliveryOutcome.AMBIGUOUS,
                "runtime_evidence_unavailable",
                "Codex runtime readiness evidence is unavailable",
            ) from exc
        if not isinstance(snapshot, Mapping):
            raise _ClassifiedDeliveryError(
                IdleTargetDeliveryOutcome.AMBIGUOUS,
                "runtime_evidence_malformed",
                "Codex runtime readiness evidence is malformed",
            )
        if str(snapshot.get("session_id") or "").strip() != identity.codex_session_id:
            raise _ClassifiedDeliveryError(
                IdleTargetDeliveryOutcome.STALE_MAPPING,
                "runtime_session_changed",
                "Codex runtime evidence belongs to another session",
            )
        state = str(snapshot.get("state") or "").strip().lower()
        evidence = snapshot.get("evidence")
        if state == "unknown" and "evidence" in snapshot and evidence is None:
            # A freshly hydrated runtime can lack a Codex observation. The
            # exact managed terminal still has to prove readiness, including
            # after the writer lease is acquired.
            return RuntimeReadinessProvenance(
                source="runtime_snapshot",
                state=state,
                observed_at=None,
                projection_only=True,
                reason_code="runtime_observation_absent",
            )
        evidence_mapping = evidence if isinstance(evidence, Mapping) else {}
        source = str(evidence_mapping.get("source") or "runtime_snapshot_legacy").strip()
        projection_only = source == "pbx_report"
        provenance = RuntimeReadinessProvenance(
            source=source,
            state=state or "unknown",
            observed_at=self._optional_float(
                evidence_mapping.get("observed_at", snapshot.get("updated_at"))
            ),
            projection_only=projection_only,
            reason_code=(
                "report_projection_not_runtime_authority"
                if projection_only
                else "runtime_snapshot_current"
            ),
        )
        if not projection_only and state not in RUNTIME_READY_STATES:
            raise _ClassifiedDeliveryError(
                IdleTargetDeliveryOutcome.TARGET_NOT_READY,
                "runtime_state_not_ready",
                f"Codex runtime state is {state or 'unknown'}, not input-ready",
                readiness_provenance={"runtime": provenance.public_dict()},
            )
        return provenance

    def validate_managed_pane_identity(self, identity: ManagedTerminalIdentity) -> str:
        tmux_bin = runtime_mapping_tmux_binary(
            self.store.get_tmux_runtime_mapping(identity.entity_id) or {}
        )
        try:
            panes = tmux_support.list_panes(
                tmux_bin,
                socket_path=identity.socket_path,
            )
        except Exception as exc:
            raise _ClassifiedDeliveryError(
                IdleTargetDeliveryOutcome.AMBIGUOUS,
                "tmux_inventory_unavailable",
                "managed tmux inventory is unavailable",
            ) from exc
        matches = [
            pane
            for pane in panes
            if pane.pane_id == identity.pane_id
            and pane.session_name == identity.session_name
            and pane.window_id == identity.window_id
        ]
        if len(matches) != 1:
            raise _ClassifiedDeliveryError(
                IdleTargetDeliveryOutcome.STALE_MAPPING,
                "tmux_target_mismatch",
                "exact managed tmux pane identity is unavailable",
            )
        pane = matches[0]
        if pane.cwd != identity.workspace_path:
            raise _ClassifiedDeliveryError(
                IdleTargetDeliveryOutcome.STALE_MAPPING,
                "pane_workspace_changed",
                "managed tmux pane workspace changed",
            )
        observed_pid = tmux_support.pane_root_pid(
            identity.pane_id,
            tmux_bin=tmux_bin,
            socket_path=identity.socket_path,
        )
        if observed_pid != identity.pane_pid:
            raise _ClassifiedDeliveryError(
                IdleTargetDeliveryOutcome.STALE_MAPPING,
                "pane_process_changed",
                "managed tmux pane process identity changed",
            )
        observed_ticks = process_start_ticks(observed_pid)
        if observed_ticks is None:
            raise _ClassifiedDeliveryError(
                IdleTargetDeliveryOutcome.AMBIGUOUS,
                "process_start_evidence_unavailable",
                "managed runtime process start evidence is unavailable",
            )
        if observed_ticks != identity.process_start_ticks:
            raise _ClassifiedDeliveryError(
                IdleTargetDeliveryOutcome.STALE_MAPPING,
                "process_start_changed",
                "managed runtime process start identity changed",
            )
        return tmux_bin

    def _validate_terminal(self, identity: ManagedTerminalIdentity) -> TerminalReadiness:
        tmux_bin = self.validate_managed_pane_identity(identity)
        try:
            captured = tmux_support.capture_pane(
                identity.pane_id,
                lines=80,
                tmux_bin=tmux_bin,
                socket_path=identity.socket_path,
            )
        except Exception as exc:
            raise _ClassifiedDeliveryError(
                IdleTargetDeliveryOutcome.AMBIGUOUS,
                "terminal_readiness_unavailable",
                "terminal input readiness could not be captured",
            ) from exc
        readiness = classify_codex_terminal_capture(captured)
        if not readiness.ready:
            raise _ClassifiedDeliveryError(
                readiness.outcome,
                readiness.reason_code,
                "Codex terminal is not at an idle input prompt",
                readiness_provenance={
                    "terminal": self._terminal_provenance(readiness)
                },
            )
        return readiness

    @staticmethod
    def _terminal_provenance(readiness: TerminalReadiness) -> dict[str, Any]:
        return {
            "source": "managed_tmux_capture",
            "ready": readiness.ready,
            "reason_code": readiness.reason_code,
            "overlay": readiness.overlay,
        }

    @classmethod
    def _readiness_provenance(
        cls,
        runtime: RuntimeReadinessProvenance,
        terminal: TerminalReadiness,
    ) -> dict[str, Any]:
        return {
            "runtime": runtime.public_dict(),
            "terminal": cls._terminal_provenance(terminal),
            "decision_source": "exact_managed_terminal",
        }

    @staticmethod
    def _optional_float(value: object) -> float | None:
        if isinstance(value, bool) or value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    def _record_without_agent(
        self,
        request: IdleTargetDeliveryRequest,
        *,
        outcome: IdleTargetDeliveryOutcome,
        reason_code: str,
        reason: str,
    ) -> IdleTargetDeliveryResult:
        message_sha256 = hashlib.sha256(request.message.encode("utf-8")).hexdigest()
        request_sha256 = self._request_sha256(
            request=request,
            resolved_delivery=str(request.requested_delivery or "auto"),
            message_sha256=message_sha256,
        )
        return self._record_direct_outcome(
            request=request,
            request_sha256=request_sha256,
            audit_payload={
                **dict(request.payload),
                "source": request.source,
                "requested_delivery": request.requested_delivery,
                "resolved_delivery": request.requested_delivery,
                "message_sha256": message_sha256,
                "message_bytes": len(request.message.encode("utf-8")),
            },
            outcome=outcome,
            reason_code=reason_code,
            reason=reason,
            registered_agent=False,
        )

    def _record_direct_outcome(
        self,
        *,
        request: IdleTargetDeliveryRequest,
        request_sha256: str,
        audit_payload: dict[str, Any],
        outcome: IdleTargetDeliveryOutcome,
        reason_code: str,
        reason: str,
        registered_agent: bool = True,
    ) -> IdleTargetDeliveryResult:
        command, created = self.repository.create_idempotent_command(
            CommandCreateRequest(
                agent_id=request.entity_id if registered_agent else None,
                type="send_input",
                payload=audit_payload,
            ),
            delivery_request_id=request.request_id,
            delivery_request_sha256=request_sha256,
            status=outcome.value,
        )
        result = IdleTargetDeliveryResult(
            request_id=request.request_id,
            command_id=str(command["command_id"]),
            entity_id=request.entity_id,
            outcome=outcome,
            reason_code=reason_code,
            reason=reason,
            target_identity_sha256=None,
            target_identity=None,
            replayed=not created,
            writer_client_id=None,
        )
        if created:
            self.repository.finish_command(
                str(command["command_id"]),
                expected_status=outcome.value,
                status=outcome.value,
                result=result.public_dict(),
            )
            self._append_audit(result)
        return result

    def _replay_result(
        self,
        request: IdleTargetDeliveryRequest,
        command: Mapping[str, Any],
    ) -> IdleTargetDeliveryResult:
        raw = command.get("result")
        if isinstance(raw, Mapping) and command.get("status") != "preparing":
            outcome_text = str(raw.get("outcome") or "").strip()
            try:
                outcome = IdleTargetDeliveryOutcome(outcome_text)
            except ValueError:
                outcome = IdleTargetDeliveryOutcome.AMBIGUOUS
            return IdleTargetDeliveryResult(
                request_id=request.request_id,
                command_id=str(command.get("command_id") or ""),
                entity_id=request.entity_id,
                outcome=outcome,
                reason_code=str(raw.get("reason_code") or "replayed_delivery"),
                reason=str(raw.get("reason") or "delivery result replayed"),
                target_identity_sha256=(
                    str(raw.get("target_identity_sha256") or "") or None
                ),
                target_identity=(
                    dict(raw["target_identity"])
                    if isinstance(raw.get("target_identity"), Mapping)
                    else None
                ),
                replayed=True,
                writer_client_id=str(raw.get("writer_client_id") or "") or None,
                readiness_provenance=(
                    dict(raw["readiness_provenance"])
                    if isinstance(raw.get("readiness_provenance"), Mapping)
                    else None
                ),
                tmux_progress=raw.get("tmux_progress"),
                input_phase=raw.get("input_phase"),
            )
        if str(command.get("status") or "") == "queued":
            return IdleTargetDeliveryResult(
                request_id=request.request_id,
                command_id=str(command.get("command_id") or ""),
                entity_id=request.entity_id,
                outcome=IdleTargetDeliveryOutcome.QUEUED,
                reason_code="explicit_nohup_queue",
                reason="delivery was already queued for the explicit nohup target",
                target_identity_sha256=None,
                target_identity=None,
                replayed=True,
                writer_client_id=None,
            )
        progress = raw if isinstance(raw, Mapping) else {}
        result = IdleTargetDeliveryResult(
            request_id=request.request_id,
            command_id=str(command.get("command_id") or ""),
            entity_id=request.entity_id,
            outcome=IdleTargetDeliveryOutcome.AMBIGUOUS,
            reason_code="delivery_replay_ambiguous",
            reason="a prior delivery attempt has no terminal result; retry is suppressed",
            target_identity_sha256=progress.get("target_identity_sha256"),
            target_identity=progress.get("target_identity"),
            replayed=True,
            writer_client_id=None,
            tmux_progress=progress.get("tmux_progress"),
        )
        finalized = self.repository.finish_command(
            str(command.get("command_id") or ""),
            expected_status="preparing",
            status=IdleTargetDeliveryOutcome.AMBIGUOUS.value,
            result=result.public_dict(),
        )
        result = IdleTargetDeliveryResult(
            request_id=result.request_id,
            command_id=str(finalized.get("command_id") or result.command_id),
            entity_id=result.entity_id,
            outcome=result.outcome,
            reason_code=result.reason_code,
            reason=result.reason,
            target_identity_sha256=result.target_identity_sha256,
            target_identity=result.target_identity,
            replayed=True,
            writer_client_id=result.writer_client_id,
            tmux_progress=result.tmux_progress,
        )
        self._append_audit(
            result,
            event_type="idle_target_delivery_replay_ambiguous",
            extra={
                "prior_status": str(command.get("status") or ""),
                "repair_required": True,
                "repair_action": "inspect_exact_target_before_manual_resolution",
            },
        )
        return result

    def _result(
        self,
        *,
        request: IdleTargetDeliveryRequest,
        command_id: str,
        outcome: IdleTargetDeliveryOutcome,
        reason_code: str,
        reason: str,
        identity: ManagedTerminalIdentity | None,
        writer_client_id: str | None,
        readiness_provenance: Mapping[str, Any] | None = None,
    ) -> IdleTargetDeliveryResult:
        return IdleTargetDeliveryResult(
            request_id=request.request_id,
            command_id=command_id,
            entity_id=request.entity_id,
            outcome=outcome,
            reason_code=reason_code,
            reason=reason,
            target_identity_sha256=identity.digest() if identity else None,
            target_identity=identity.public_dict() if identity else None,
            replayed=False,
            writer_client_id=writer_client_id,
            readiness_provenance=(
                dict(readiness_provenance or {}) or None
            ),
        )

    def _append_audit(
        self,
        result: IdleTargetDeliveryResult,
        *,
        event_type: str = "idle_target_delivery",
        extra: Mapping[str, Any] | None = None,
    ) -> None:
        self.store.append_event(
            event_type,
            {
                **result.public_dict(),
                **dict(extra or {}),
                "recorded_at": now_ts(),
            },
            result.request_id,
        )

    @staticmethod
    def _request_sha256(
        *,
        request: IdleTargetDeliveryRequest,
        resolved_delivery: str,
        message_sha256: str,
    ) -> str:
        encoded = json.dumps(
            {
                "request_id": request.request_id,
                "entity_id": request.entity_id,
                "source": request.source,
                "requested_delivery": request.requested_delivery,
                "resolved_delivery": resolved_delivery,
                "message_sha256": message_sha256,
                "payload": dict(request.payload),
                **(
                    {"expected_codex_session_id": request.expected_codex_session_id}
                    if request.expected_codex_session_id else {}
                ),
            },
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    @staticmethod
    def _writer_client_id(request_id: str) -> str:
        digest = hashlib.sha256(request_id.encode("utf-8")).hexdigest()
        return f"idle-delivery:{digest[:32]}"

    @staticmethod
    def _first_text(*values: object) -> str:
        for value in values:
            text = str(value or "").strip()
            if text:
                return text
        return ""
