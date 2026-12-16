"""Local controls for owner-enrolled, retained Codex plugin seats."""

from textual.app import ComposeResult
from textual.containers import HorizontalScroll, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, DataTable, Static

from .plugin_agents import plugin_badge


class PluginSeatsScreen(ModalScreen[None]):
    DEFAULT_CSS = """
    PluginSeatsScreen { align: center middle; }
    PluginSeatsScreen > Vertical { width: 90%; height: 80%; border: solid $primary; padding: 0 1; }
    PluginSeatsScreen DataTable { height: 1fr; }
    PluginSeatsScreen HorizontalScroll { height: 3; }
    PluginSeatsScreen Button { margin-right: 1; }
    PluginSeatsScreen Static { height: auto; max-height: 4; }
    """
    BINDINGS = [("escape", "dismiss", "Close")]

    def __init__(self, request, change, rows, *, namespace: str | None = None, roster_changed=None):
        super().__init__()
        self.request = request
        self.change = change
        self.rows = rows
        self.namespace = namespace
        self.roster_changed = roster_changed
        self.working = False

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static("Managed plugins")
            yield DataTable(id="managed-plugin-seats", cursor_type="row")
            yield Static("", id="managed-plugin-state", markup=False)
            with HorizontalScroll():
                yield Button("On", id="plugin-seat-on")
                yield Button("Off", id="plugin-seat-off")
                yield Button("Verify start", id="plugin-seat-verify")
                yield Button("Close", id="plugin-seat-close")

    def on_mount(self) -> None:
        self.table(self.rows)

    def table(self, rows):
        roster = self.query_one("#managed-plugin-seats", DataTable)
        index = roster.cursor_row
        roster.clear(columns=True)
        roster.add_columns("Plugin", "Agent", "State")
        for row in rows:
            roster.add_row(plugin_badge(row["display"], row["display"]["name"]),
                           row["agent_id"], row["state"], key=row["namespace"])
        if rows:
            roster.move_cursor(row=max(0, min(index, len(rows) - 1)), animate=False)
        selected = rows[roster.cursor_row] if rows else None
        self.render_actions(selected["state"] if selected else None)

    def render_actions(self, state: str | None) -> None:
        self.query_one("#plugin-seat-on", Button).display = state == "off"
        off = self.query_one("#plugin-seat-off", Button)
        off.display = state in {"on", "stopping"}
        off.label = "Retry Off" if state == "stopping" else "Off"
        self.query_one("#plugin-seat-verify", Button).display = state == "starting"

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        row = next((item for item in self.rows if item["namespace"] == event.row_key.value), None)
        self.render_actions(row["state"] if row else None)

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        action = event.button.id
        if self.working:
            return
        if action == "plugin-seat-close":
            self.dismiss()
            return
        roster = self.query_one("#managed-plugin-seats", DataTable)
        if not roster.is_valid_row_index(roster.cursor_row):
            return
        namespace = str(roster.coordinate_to_cell_key(roster.cursor_coordinate).row_key.value)
        row = next(item for item in self.rows if item["namespace"] == namespace)
        notice = self.query_one("#managed-plugin-state", Static)
        self.working = True
        try:
            if action == "plugin-seat-verify":
                if row["state"] != "starting":
                    raise ValueError("The selected seat has no pending start.")
                await self.request("POST", f"/v1/plugins/seats/{namespace}/finish", {
                    "transition_id": row["transition_id"],
                })
                if self.roster_changed:
                    await self.roster_changed()
                notice.update("The saved seat is On.")
            else:
                enabled = action == "plugin-seat-on"
                notice.update("Resuming the saved Codex thread…" if enabled else "Waiting for Codex to exit…")
                await self.change(namespace, enabled)
                notice.update("The saved seat is On." if enabled else "Off. The workspace and Codex thread are retained.")
        except ValueError as exc:
            notice.update(str(exc))
        finally:
            self.working = False
            try:
                rows = await self.request("GET", "/v1/plugins/seats")
                self.rows = [row for row in rows if self.namespace in (None, row["namespace"])]
            except ValueError:
                pass
            self.table(self.rows)
