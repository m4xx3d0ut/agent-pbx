"""Review exact coordinator tracks and checkpoint receipts."""

from __future__ import annotations

from urllib.parse import quote

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, DataTable, Input, Static


class CoordinatorScreen(ModalScreen[None]):
    BINDINGS = [("escape", "close", "Close")]
    DEFAULT_CSS = """
    CoordinatorScreen { align: center middle; }
    CoordinatorScreen > Vertical { width: 94%; height: 92%; padding: 0 1; border: solid $primary; }
    CoordinatorScreen DataTable { height: 1fr; min-height: 4; }
    CoordinatorScreen VerticalScroll { height: 2fr; }
    CoordinatorScreen Input { height: 3; }
    CoordinatorScreen Horizontal { height: 3; }
    """

    def __init__(self, namespace, endpoint, tracks, request):
        super().__init__()
        self.namespace, self.endpoint, self.tracks, self.request = namespace, endpoint, tracks, request
        self.rows = []
        self.busy = False
        self.close_after_decision = False

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static(f"{self.namespace} · Work sets", markup=False)
            yield DataTable(id="coordinator-tracks", cursor_type="row", show_row_labels=False)
            with VerticalScroll():
                yield Static("", id="coordinator-preview", markup=False)
            yield Input(placeholder="Optional approval note", id="coordinator-note", max_length=400)
            yield Static("", id="coordinator-status", markup=False)
            with Horizontal():
                yield Button("Approve", id="coordinator-decision", variant="primary", disabled=True)
                yield Button("Refresh", id="coordinator-refresh")
                yield Button("Close", id="coordinator-close")

    def on_mount(self) -> None:
        self.query_one(DataTable).add_columns("Work set", "Item", "Assignee", "State")
        self._render_tracks()

    def on_unmount(self) -> None:
        if self.app.is_running:
            self.app.call_later(self._resume_saved_wakes)

    def _render_tracks(self) -> None:
        table = self.query_one(DataTable)
        table.clear()
        self.rows = []
        for track in self.tracks:
            self.rows.append((track, None))
            table.add_row(*(Text(str(track[key])) for key in ("workset_title", "title", "owner", "state")))
            for cp in track["checkpoints"]:
                self.rows.append((track, cp))
                table.add_row(Text(track["workset_title"]), Text(cp["title"]), Text(cp["assignee"]), Text(cp["state"]))
        self._preview()

    def _selected(self):
        index = self.query_one(DataTable).cursor_row
        return self.rows[index] if 0 <= index < len(self.rows) else (None, None)

    def _preview(self) -> None:
        track, cp = self._selected()
        accept = cp is not None
        allowed = track and track["mutable"] and (
            (track["state"] == "active" and cp["state"] == "ready") if accept else track["state"] == "proposed"
        )
        button = self.query_one("#coordinator-decision", Button)
        button.label = "Accept checkpoint" if accept else "Approve track"
        button.disabled = not allowed or self.busy
        lines = []
        if track:
            lines = [track["objective"], f"Campaign  {track['campaign_id']}", f"Plan  {track['plan_revision']}"]
            for item in (track["checkpoints"] if cp is None else [cp]):
                lines.extend([item["title"], *item["criteria"], f"Next action  {item['next_action']}"])
                if item.get("receipt_id"):
                    lines.append(f"Revision {item['revision']} · receipt {item['receipt_id']}")
                    lines.append(item["evidence"] or "")
            if wake := track.get("wake"):
                state = wake["state"]
                if state == "awaiting_close":
                    lines.append("Continuation wake  Saved until a Work sets review closes.")
                else:
                    lines.append(f"Continuation wake  {state} · attempts {wake['attempt']}")
                for key, label in (("request_id", "Wake request"), ("target_thread", "Retained thread"),
                                   ("reason", "Reason"), ("command_id", "Command")):
                    if value := wake.get(key):
                        lines.append(f"{label}  {value}")
        self.query_one("#coordinator-preview", Static).update("\n".join(lines) or "No tracked work in this seat.")

    def on_data_table_row_highlighted(self, _event: DataTable.RowHighlighted) -> None:
        self.query_one("#coordinator-note", Input).value = ""
        self._preview()

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        kind = event.button.id
        if kind == "coordinator-close":
            self.action_close()
            return
        if self.busy or kind not in {"coordinator-decision", "coordinator-refresh"}:
            return
        track, cp = self._selected()
        if kind == "coordinator-decision" and track is None:
            return
        note = self.query_one("#coordinator-note", Input).value.strip()
        self.busy = True
        self._preview()
        status = self.query_one("#coordinator-status", Static)
        try:
            if kind == "coordinator-decision":
                body = {"plan_revision": track["plan_revision"]}
                if note:
                    body["reason"] = note
                campaign = quote(track["campaign_id"], safe="")
                path = self.endpoint + f"/{campaign}"
                if cp is None:
                    body["action"] = "approve"
                    result = await self.request("POST", path + "/decision", body)
                    if (result.get("campaign_id"), result.get("plan_revision"), result.get("state")) != (
                        track["campaign_id"], track["plan_revision"], "active",
                    ):
                        raise ValueError("Refresh to verify the exact track decision.")
                else:
                    body["expected_revision"] = cp["revision"]
                    key = quote(cp["key"], safe="")
                    result = await self.request("POST", path + f"/{key}/accept", body)
                    if (result.get("campaign_id"), result.get("checkpoint"), result.get("revision"), result.get("state")) != (
                        track["campaign_id"], cp["key"], cp["revision"] + 1, "accepted",
                    ):
                        raise ValueError("Refresh to verify the exact checkpoint decision.")
                status.update("Owner decision recorded.")
            self.tracks = (await self.request("GET", self.endpoint))["tracks"]
            self._render_tracks()
        except (ValueError, RuntimeError, KeyError) as exc:
            status.update(str(exc))
        finally:
            self.busy = False
            if self.is_mounted:
                if self.close_after_decision and self.is_active:
                    self.dismiss()
                else:
                    self._preview()

    def action_close(self) -> None:
        if self.busy:
            self.close_after_decision = True
            return
        self.dismiss()

    async def _resume_saved_wakes(self) -> None:
        try:
            result = await self.request("POST", self.endpoint + "/wake", {"resume_pending": True})
            outcome = result.get("outcome", "unverified")
            if result.get("retry_pending"):
                outcome = "deferred until the managed composer is ready"
            if outcome != "none_ready":
                self.app.notify(f"Coordinator continuation  {outcome}")
        except (ValueError, RuntimeError):
            self.app.notify("Wake review unavailable. Reopen Work sets and close it to check saved approvals.",
                            severity="warning")
