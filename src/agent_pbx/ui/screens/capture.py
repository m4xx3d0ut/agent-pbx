"""Local review of capture targets, requests, and artifact receipts."""

import json

from textual.containers import HorizontalScroll, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, DataTable, Static


class CaptureScreen(ModalScreen[None]):
    BINDINGS = [("escape", "dismiss", "Close")]
    DEFAULT_CSS = """
    CaptureScreen { align: center middle; }
    CaptureScreen > Vertical { width: 92%; height: 88%; border: solid #4aa39f; padding: 1; }
    CaptureScreen DataTable { height: 1fr; }
    CaptureScreen VerticalScroll { height: 1fr; }
    CaptureScreen HorizontalScroll { height: 3; }
    """

    def __init__(self, request, rows, selected=None):
        super().__init__()
        self.request = request
        self.rows = rows
        self.selected = selected

    def compose(self):
        with Vertical():
            yield Static("Demo capture")
            yield DataTable(id="capture-jobs", cursor_type="row")
            with VerticalScroll():
                yield Static("", id="capture-detail", markup=False)
            with HorizontalScroll():
                for label, action in (("Approve once", "approve"), ("Deny", "deny"),
                                      ("Stop", "stop"), ("Refresh", "refresh"), ("Close", "close")):
                    yield Button(label, id="capture-" + action)

    def on_mount(self):
        self.query_one(DataTable).add_columns("Agent", "Target", "Output", "State")
        self.render_jobs()

    def render_jobs(self):
        table = self.query_one(DataTable)
        table.clear()
        for row in self.rows:
            table.add_row(row["agent"], row["target"], row["output"], row["state"], key=row["id"])
        if self.rows:
            ids = [row["id"] for row in self.rows]
            self.selected = self.selected if self.selected in ids else ids[0]
            table.move_cursor(row=ids.index(self.selected), animate=False)
        self.render_detail()

    def render_detail(self):
        row = next((row for row in self.rows if row["id"] == self.selected), None)
        self.query_one("#capture-detail", Static).update(json.dumps(row, indent=2) if row else "No capture jobs.")

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted):
        self.selected = str(event.row_key.value)
        self.render_detail()

    async def on_button_pressed(self, event: Button.Pressed):
        action = event.button.id.removeprefix("capture-")
        if action == "close":
            self.dismiss()
            return
        row = next((row for row in self.rows if row["id"] == self.selected), None)
        try:
            if row and action in {"approve", "deny"}:
                await self.request("POST", f"/v1/demo-capture/{row['id']}/decision",
                                   {"digest": row["digest"], "approve": action == "approve"})
            if row and action == "stop":
                await self.request("POST", f"/v1/demo-capture/{row['id']}/stop")
            self.rows = (await self.request("GET", "/v1/demo-capture"))["jobs"]
            self.render_jobs()
        except ValueError as error:
            self.query_one("#capture-detail", Static).update(str(error))
