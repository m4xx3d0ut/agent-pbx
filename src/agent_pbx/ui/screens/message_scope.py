"""Review directed DM requests without leaving the controller TUI."""
from __future__ import annotations

from typing import Any, Protocol
from uuid import uuid4

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Checkbox, DataTable, Input, Select, Static


class MessageScopeScreenApp(Protocol):
    async def message_scope_payload(
        self, method: str, path: str, payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]: ...


class MessageScopeScreen(ModalScreen[None]):
    DEFAULT_CSS = """
    MessageScopeScreen { align: center middle; }
    #dm-scope-panel { width: 86%; height: 90%; max-width: 120; border: heavy $accent; }
    #dm-scope-rows { height: 1fr; }
    #dm-scope-detail { max-height: 8; overflow-y: auto; }
    #dm-scope-roster Select { width: 1fr; }
    #dm-scope-review, #dm-scope-actions, #dm-scope-roster { height: auto; }
    """
    BINDINGS = [("escape", "dismiss", "Close")]

    def __init__(
        self,
        controller: MessageScopeScreenApp,
        initial: dict[str, Any],
        sender: str | None,
        *,
        selected_id: str | None = None,
    ) -> None:
        super().__init__()
        self.controller = controller
        self.initial = initial
        self.sender = sender
        self.rows: dict[str, dict[str, Any]] = {}
        self.selected_id = selected_id

    def compose(self) -> ComposeResult:
        options = [(f"{row['id']} ({row['type']})", row["id"]) for row in self.initial["roster"]]
        eligible_senders = {value for _, value in options}
        sender = self.sender if self.sender in eligible_senders else Select.BLANK
        with Vertical(id="dm-scope-panel"):
            yield Static("DM SCOPE · Owner review")
            yield DataTable(id="dm-scope-rows", cursor_type="row")
            yield Static("", id="dm-scope-detail", markup=False)
            yield Checkbox("Allow one reply per delivered message", id="dm-allow-reply")
            with Horizontal(id="dm-scope-review"):
                yield Button("Once", id="once")
                yield Button("Until campaign end", id="until_campaign_end")
                yield Button("Until revoked", id="until_revoked")
                yield Button("Deny", id="deny", variant="error")
                yield Button("Revoke", id="revoke", variant="error")
                yield Button("Prompt sender", id="prompt-sender")
            with Horizontal(id="dm-scope-roster"):
                yield Select(options, prompt="Sender", value=sender, id="dm-sender")
                yield Select(options, prompt="Recipient", id="dm-recipient")
            yield Input(placeholder="Reason for contact", max_length=600, id="dm-reason")
            yield Input(placeholder="Campaign ID (optional)", max_length=36, id="dm-campaign")
            with Horizontal(id="dm-scope-actions"):
                yield Button("Create request", id="create-request", variant="primary")
                yield Button("Refresh", id="refresh-requests")
                yield Button("Close", id="close-dm-scope")

    def on_mount(self) -> None:
        self.query_one(DataTable).add_columns("Sender", "Recipient", "State")
        self.render_requests(self.initial["requests"])

    def render_requests(self, requests: list[dict[str, Any]]) -> None:
        table = self.query_one(DataTable)
        previous = self.selected_id
        self.rows = {row["request_id"]: row for row in requests}
        table.clear()
        for request_id, row in self.rows.items():
            table.add_row(
                Text(row["sender"]), Text(row["recipient"]),
                Text(f"{row['state']} · {row['policy']}" if row["policy"] else row["state"]), key=request_id,
            )
        self.selected_id = previous if previous in self.rows else next(iter(self.rows), None)
        if self.selected_id != previous:
            self.query_one("#dm-allow-reply", Checkbox).value = False
        if self.selected_id is not None:
            table.move_cursor(row=list(self.rows).index(self.selected_id))
        self.render_selected()

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if self.selected_id != event.row_key.value:
            self.query_one("#dm-allow-reply", Checkbox).value = False
        self.selected_id = event.row_key.value
        self.render_selected()

    def render_selected(self) -> None:
        row = self.rows.get(self.selected_id or "", {})
        pending = row.get("state") == "pending"
        reply_option = self.query_one("#dm-allow-reply", Checkbox)
        reply_option.disabled = not pending
        if not pending:
            reply_option.value = bool(row.get("allow_reply"))
        approved = row.get("state") == "approved"
        for action in ("once", "until_campaign_end", "until_revoked", "deny"):
            self.query_one(f"#{action}", Button).disabled = not pending or (
                action == "until_campaign_end" and not row.get("campaign_id")
            )
        self.query_one("#revoke", Button).disabled = row.get("state") not in {"approved", "inactive"}
        self.query_one("#prompt-sender", Button).disabled = not approved
        detail = "No requests to review."
        if row:
            detail = (
                f"{row['sender']} → {row['recipient']} · {row['state']}\n"
                f"Threads {row['sender_session']} → {row['recipient_session']}\n"
                f"Campaign {row['campaign_id'] or 'none'} · Once ID {row['message_id']}\n"
                f"{row['reason']}"
            )
        self.query_one("#dm-scope-detail", Static).update(detail)

    async def refresh_requests(self) -> None:
        try:
            reply = await self.controller.message_scope_payload("GET", "/v2/messages/scopes")
        except RuntimeError:
            return
        if list(self.rows.values()) != reply["requests"]:
            self.render_requests(reply["requests"])

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        action = event.button.id
        if action == "close-dm-scope":
            self.dismiss()
            return
        try:
            if action == "create-request":
                sender = self.query_one("#dm-sender", Select).value
                recipient = self.query_one("#dm-recipient", Select).value
                reason = self.query_one("#dm-reason", Input).value
                if sender is Select.BLANK or recipient is Select.BLANK or not reason.strip():
                    raise RuntimeError("Select both participants and enter a reason.")
                reply = await self.controller.message_scope_payload("POST", "/v2/messages/scopes", {
                    "request_id": str(uuid4()), "sender_id": sender, "recipient_id": recipient,
                    "reason": reason, "campaign_id": self.query_one("#dm-campaign", Input).value.strip() or None,
                })
                self.selected_id = reply["request_id"]
                self.query_one("#dm-allow-reply", Checkbox).value = False
                self.query_one("#dm-reason", Input).value = ""
            elif action != "refresh-requests":
                if self.selected_id is None:
                    return
                path = f"/v2/messages/scopes/{self.selected_id}"
                if action == "prompt-sender":
                    reply = await self.controller.message_scope_payload("POST", f"{path}/prompt-sender")
                    self.notify(f"Sender prompt {reply['outcome']} · {reply['reason_code']}")
                else:
                    payload: dict[str, Any] = {"decision": action}
                    if action in ("once", "until_campaign_end", "until_revoked"):
                        payload["allow_reply"] = self.query_one("#dm-allow-reply", Checkbox).value
                    await self.controller.message_scope_payload("POST", f"{path}/decision", payload)
            await self.refresh_requests()
        except RuntimeError as error:
            self.notify(str(error), severity="warning")
