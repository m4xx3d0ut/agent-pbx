from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import stat
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, DataTable, Input, Select, Static

from ...client import ScopeReviewError, request_scope_review
from ._shared import format_timestamp

@dataclass
class ScopeReviewSession:
    key: str = field(default="", repr=False)
    mode: str = "session"
    key_file: str = ""

    @classmethod
    def configured(cls) -> ScopeReviewSession:
        return cls(
            mode=os.getenv("AGENT_PBX_SCOPE_REVIEW_PERSISTENCE", "session").strip().lower(),
            key_file=os.getenv("AGENT_PBX_SCOPE_REVIEW_KEY_FILE", "").strip(),
        )

    def initial_key(self) -> str:
        if self.mode == "off":
            return ""
        if self.mode not in {"session", "file"}:
            raise ValueError("Scope review persistence must be off, session, or file.")
        if self.key or self.mode == "session":
            return self.key
        if not Path(self.key_file).is_absolute():
            raise ValueError("Scope review requires an absolute owner key file path.")
        fd = os.open(self.key_file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise ValueError("Scope review requires an owner-only regular key file.")
            key = handle.read(1025).decode("ascii")
        if not key or len(key) > 1024 or not key.isprintable():
            raise ValueError("Scope review key file must contain only the key.")
        return key


class ScopePermissionsScreen(ModalScreen[None]):
    """Owner review, revisions, and audit for the typed host operation."""

    AUTO_FOCUS = "#scope-review-key"
    BINDINGS = [Binding("escape", "dismiss", "Close", priority=True)]
    DEFAULT_CSS = """
    ScopePermissionsScreen { align: center middle; }
    ScopePermissionsScreen #scope-panel {
        width: 104;
        max-width: 100%;
        height: 90%;
        max-height: 42;
        padding: 1 2;
        border: round $accent;
        background: $surface;
    }
    ScopePermissionsScreen Horizontal { height: 3; }
    ScopePermissionsScreen #scope-review-key { width: 1fr; }
    ScopePermissionsScreen #scope-rows { height: 9; }
    ScopePermissionsScreen #scope-detail-scroll { height: 1fr; margin: 1 0; }
    ScopePermissionsScreen #scope-operation { width: 1fr; }
    """

    def __init__(
        self,
        review_session: ScopeReviewSession | None = None,
        *,
        selected_request_id: str | None = None,
    ) -> None:
        super().__init__()
        self.snapshot: dict[str, Any] = {"requests": [], "rules": [], "events": []}
        self.audit = False
        self.review_session = review_session if review_session is not None else ScopeReviewSession()
        self.review_key = ""
        self._focus_request_id = selected_request_id

    def compose(self) -> ComposeResult:
        with Vertical(id="scope-panel"):
            yield Static("Scope permissions", id="operator-completion-title")
            with Horizontal():
                yield Input(
                    password=True,
                    placeholder="Owner review key (Enter to unlock)",
                    id="scope-review-key",
                )
                yield Button("Unlock review", id="scope-unlock")
            yield DataTable(id="scope-rows", cursor_type="row", show_row_labels=False)
            with VerticalScroll(id="scope-detail-scroll"):
                yield Static(
                    "Unlock owner review to see requests and rules.", id="scope-detail"
                )
            with Horizontal():
                yield Button(
                    "Approve (until revoked)", id="scope-durable", variant="success"
                )
                yield Button("Approve once", id="scope-once")
                yield Button("Approve for campaign", id="scope-campaign")
                yield Button("Deny", id="scope-deny", variant="error")
            with Horizontal():
                yield Select(
                    [],
                    prompt="Revised operation",
                    id="scope-operation",
                )
                yield Button("Propose revision", id="scope-revise")
                yield Button("Revoke", id="scope-revoke", variant="error")
                yield Button("Audit", id="scope-audit")
                yield Button("Refresh", id="scope-refresh")

    def on_mount(self) -> None:
        self.query_one(DataTable).add_columns(
            "Kind", "Requester", "Operation", "Status"
        )
        self._render_rows()
        self.set_interval(2, self._refresh_unlocked)
        try:
            self.review_key = self.review_session.initial_key()
        except (OSError, ValueError) as exc:
            message = str(exc) if isinstance(exc, ValueError) and not isinstance(exc, UnicodeError) else (
                "Unable to read the configured owner review key file."
            )
            self.notify(message, severity="warning")
        if self.review_key:
            self.call_after_refresh(self._refresh_unlocked)

    async def _refresh_unlocked(self) -> None:
        if not self.review_key or self.app.screen is not self:
            return
        try:
            await self._refresh_snapshot()
        except ValueError:
            # An explicit decision or refresh reuses the authenticated path
            # and reports a failure. Avoid repeated toasts from the timer.
            return

    async def _refresh_snapshot(self) -> None:
        kind, selected = self._selected()
        snapshot = await self._call()
        if snapshot == self.snapshot and self._focus_request_id is None:
            return
        operations = snapshot.get("operations", [])
        if operations != self.snapshot.get("operations", []):
            self.query_one(Select).set_options((name, name) for name in operations)
        self.snapshot = snapshot
        self._render_rows()
        if self._focus_request_id is not None:
            self.focus_request(self._focus_request_id)
        elif selected:
            for index, (row_kind, row) in enumerate(self._rows()):
                if row_kind == kind and row["id"] == selected["id"]:
                    self.query_one(DataTable).move_cursor(row=index)
                    self._detail()
                    break

    def focus_request(self, request_id: str) -> None:
        self._focus_request_id = request_id
        if self.audit:
            self.audit = False
            self._render_rows()
        for index, (kind, row) in enumerate(self._rows()):
            if kind == "requests" and row["id"] == request_id:
                table = self.query_one(DataTable)
                table.move_cursor(row=index)
                table.focus()
                self._detail()
                self._focus_request_id = None
                return

    async def _call(self, suffix: str = "", payload: dict[str, str] | None = None):
        if not self.review_key:
            raise ValueError("unlock owner review first")
        try:
            return await request_scope_review(
                self.app.api_client(), self.app.token, self.review_key, suffix, payload
            )
        except ScopeReviewError as exc:
            if exc.status in {401, 403}:
                self.lock_review()
            raise

    def lock_review(self) -> None:
        self.review_key = self.review_session.key = ""
        self.snapshot = {"requests": [], "rules": [], "events": []}
        self.query_one(Select).set_options([])
        self._render_rows()
        self.query_one("#scope-review-key", Input).focus()

    def _rows(self):
        if self.audit:
            return [
                ("event", dict(row, id=str(row["sequence"])))
                for row in self.snapshot["events"]
            ]
        return [
            (kind, row) for kind in ("requests", "rules") for row in self.snapshot[kind]
        ]

    def _selected(self):
        table = self.query_one(DataTable)
        rows = self._rows()
        if self._focus_request_id is not None:
            return next(
                (
                    (kind, row)
                    for kind, row in rows
                    if kind == "requests" and row["id"] == self._focus_request_id
                ),
                ("", None),
            )
        return (
            rows[table.cursor_row]
            if rows and 0 <= table.cursor_row < len(rows)
            else ("", None)
        )

    def _render_rows(self) -> None:
        table = self.query_one(DataTable)
        table.clear()
        for kind, row in self._rows():
            scope = row.get("scope", {})
            status = row.get("state") or ("active" if row.get("active") else "revoked")
            table.add_row(
                kind,
                Text(scope.get("agent", row.get("actor", ""))),
                Text(scope.get("operation", row.get("type", ""))),
                format_timestamp(row["occurred"]) if kind == "event" else status,
            )
        self._detail()

    def _detail(self) -> None:
        kind, row = self._selected()
        detail = self.query_one("#scope-detail", Static)
        if row is None and self._focus_request_id is not None and self.review_key:
            detail.update("The selected scope request is no longer pending. Press F8 to continue.")
        elif row is None:
            detail.update(
                "No scope records in this view."
                if self.review_key
                else "Unlock owner review to see requests and rules."
            )
        else:
            data = row
            if kind == "requests" and row.get("replaces"):
                previous = next(
                    (
                        rule["scope"]
                        for rule in self.snapshot["rules"]
                        if rule["id"] == row["replaces"]
                    ),
                    None,
                )
                data = {
                    "before": previous,
                    "after": row["scope"],
                    "request": row["id"],
                    "digest": row["digest"],
                    "reason": row["reason"],
                }
            detail.update(
                Text(json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2))
            )
        for action in ("durable", "once", "campaign", "deny"):
            self.query_one(f"#scope-{action}", Button).disabled = not (
                kind == "requests"
                and row
                and (action == "deny" or row["scope"].get("provider") != "unconfigured")
                and (
                    action in {"durable", "deny"}
                    or not row.get("replaces")
                    and (action != "campaign" or row.get("campaign"))
                )
            )
        active_rule = kind == "rules" and row is not None and bool(row.get("active"))
        self.query_one("#scope-revoke", Button).disabled = not active_rule
        self.query_one("#scope-revise", Button).disabled = not (
            active_rule and not row.get("campaign")
        )

    def on_data_table_row_highlighted(self, _event: DataTable.RowHighlighted) -> None:
        self._detail()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "scope-review-key":
            event.stop()
            self.query_one("#scope-unlock", Button).press()

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        action = (event.button.id or "").removeprefix("scope-")
        kind, row = self._selected()
        try:
            if action == "unlock":
                entry = self.query_one(Input)
                if entry.value:
                    self.review_key, entry.value = entry.value, ""
            elif action == "audit":
                self.audit = not self.audit
                event.button.label = "Requests and rules" if self.audit else "Audit"
                self._render_rows()
            elif (
                kind == "requests"
                and row
                and action in {"durable", "once", "campaign", "deny"}
            ):
                await self._call(
                    f"/requests/{row['id']}/decision",
                    {"mode": action, "digest": row["digest"]},
                )
            elif kind == "rules" and row and action == "revoke":
                await self._call(f"/rules/{row['id']}/revoke", {})
            elif kind == "rules" and row and action == "revise":
                operation = self.query_one(Select).value
                if operation not in self.snapshot.get("operations", []):
                    raise ValueError(
                        "choose a revised operation before requesting review"
                    )
                await self._call(
                    f"/rules/{row['id']}/revision", {"operation": str(operation)}
                )
            await self._refresh_snapshot()
            if action == "unlock":
                if self.review_session.mode in {"session", "file"}:
                    self.review_session.key = self.review_key
                self._detail()
                self.query_one(DataTable).focus()
        except ValueError as exc:
            if action == "unlock" and self.review_key:
                self.lock_review()
            self.notify(str(exc), severity="error")

    def on_unmount(self) -> None:
        self.review_key = ""
