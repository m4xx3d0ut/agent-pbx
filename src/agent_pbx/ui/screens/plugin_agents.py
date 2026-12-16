from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from urllib.parse import quote

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import HorizontalScroll, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, DataTable, Input, Static, TextArea

COLOR = re.compile(r"#[a-fA-F0-9]{6}")


def plugin_badge(display: dict, label: str = "") -> Text:
    accent = display.get("accent")
    text = Text()
    # Severity is always also named. Using a colored accent glyph plus
    # theme-default badge text retains contrast on light and dark themes.
    text.append("▌ ", style=accent if isinstance(accent, str) and COLOR.fullmatch(accent) else "")
    text.append(str(display.get("badge") or "PLUGIN"), style="bold")
    if label:
        text.append(f" · {label}")
    return text


def utc(value: int | None) -> str:
    return datetime.fromtimestamp(value, timezone.utc).isoformat() if value is not None else "—"


def briefing_text(run: dict) -> str:
    result = run.get("result") or {}
    data = result.get("data") or {}
    cards = data.get("cards")
    if not isinstance(cards, list):
        return json.dumps(run, indent=2, ensure_ascii=False)
    lines = [result.get("summary", ""), f"Run {run['id']}"]
    for card in cards:
        if not isinstance(card, dict) or not isinstance(card.get("title"), str):
            return json.dumps(run, indent=2, ensure_ascii=False)
        lines.extend(("", card["title"], " · ".join(
            str(card[key]) for key in ("technical_lane", "source_label", "local_item_id") if card.get(key)
        )))
        for field, label in (("matched", "Matches"), ("checks", "Review")):
            values = card.get(field)
            if isinstance(values, list) and values:
                lines.append(f"{label} · " + " · ".join(map(str, values)))
        if card.get("link"):
            lines.append(str(card["link"]))
    return "\n".join(lines)


class PluginAgentsScreen(ModalScreen[None]):
    """Local-controller view over plugin records, separate from managed Agents."""

    DEFAULT_CSS = """
    PluginAgentsScreen { align: center middle; }
    PluginAgentsScreen > Vertical { width: 92%; height: 92%; border: solid $primary; background: $surface; }
    PluginAgentsScreen DataTable { height: 8; }
    PluginAgentsScreen TextArea { height: 1fr; }
    PluginAgentsScreen HorizontalScroll { height: 3; scrollbar-size-horizontal: 0; }
    PluginAgentsScreen Button { margin-right: 1; min-width: 10; }
    """
    BINDINGS = [("escape", "dismiss", "Close")]

    def __init__(self, request, roster: dict, alert: dict | None = None, *,
                 seat: dict | None = None, view: str | None = None) -> None:
        super().__init__()
        self.request = request
        self.seat = seat
        self.view = view
        self.roster = self.scoped_roster(roster)
        self.alert = alert
        self.instance = alert["instance_id"] if alert else None
        self.previewed_expression: str | None = None
        self.operation_pending = False
        self.manual_key: tuple[str, str] | None = None

    def scoped_roster(self, roster: dict) -> dict:
        if self.seat is None:
            return roster
        instances = [
            row for row in roster["instances"]
            if (row["plugin_id"], row["active_digest"]) == (self.seat["plugin_id"], self.seat["artifact"])
        ]
        ids = {row["id"] for row in instances}
        return {"instances": instances,
                "alerts": [row for row in roster["alerts"] if row["instance_id"] in ids]}

    def compose(self) -> ComposeResult:
        with Vertical():
            title = f"{self.seat['display']['name']} / {self.view.title()}" if self.seat else "Agents / Plugin"
            yield Static(Text(title))
            yield DataTable(id="plugin-roster", cursor_type="row")
            yield Static("", id="plugin-notice")
            yield TextArea(read_only=True, id="plugin-detail")
            with HorizontalScroll():
                yield Button("Run now", id="plugin-run")
                yield Button("Pause", id="plugin-pause")
                yield Button("Resume", id="plugin-resume")
                if self.seat is None:
                    yield Button("Packages", id="plugin-packages")
                yield Button("Acknowledge", id="plugin-ack")
                yield Button("Close", id="plugin-close")
            with HorizontalScroll():
                yield Input(placeholder="Five-field UTC cron", id="plugin-cron")
                yield Button("Preview", id="plugin-preview")
                yield Button("Save", id="plugin-save")

    async def on_mount(self) -> None:
        await self.render_roster()
        if self.alert:
            await self.open_alert()
        elif self.seat is not None:
            if len(self.roster["instances"]) == 1:
                self.instance = self.roster["instances"][0]["id"]
                await self.open_instance()
            elif not self.roster["instances"]:
                self.show_notice("No instance is configured for this plugin revision.")

    async def render_roster(self) -> None:
        table = self.query_one("#plugin-roster", DataTable)
        table.clear(columns=True)
        table.add_columns("Plugin", "Instance", "Project", "State", "Next UTC")
        for row in self.roster.get("instances", []):
            table.add_row(
                plugin_badge(row["display"], row["display"]["name"]),
                row["id"], row["project"], row["admission"], utc(row["next_due"]), key=row["id"],
            )

    def show_notice(self, text: str) -> None:
        self.query_one("#plugin-notice", Static).update(Text(text))

    def show_detail(self, content: str) -> None:
        self.query_one("#plugin-detail", TextArea).load_text(content)

    def target(self) -> str:
        if self.instance is None:
            raise ValueError("Select a Plugin instance.")
        return "/v1/plugin-agents/" + quote(self.instance, safe="")

    async def open_alert(self) -> None:
        if self.alert is None:
            return
        self.instance = self.alert["instance_id"]
        try:
            if not any(row["id"] == self.instance for row in self.roster["instances"]):
                raise ValueError("Plugin alert is outside the current view.")
            await self.read_alert(False)
            row = await self.request("GET", self.target() + "/runs/" + quote(self.alert["run_id"], safe=""))
            self.show_detail(briefing_text(row) if self.view == "inbox" else json.dumps(row, indent=2, ensure_ascii=False))
        except (ValueError, KeyError):
            self.show_notice("Plugin alert changed or is unavailable. Refresh and reopen.")

    async def read_alert(self, acknowledge: bool) -> None:
        if self.alert is None:
            raise ValueError("Open an exact Plugin alert first.")
        await self.request("POST", self.target() + "/alerts/" + quote(self.alert["key"], safe=""), {
            "run_id": self.alert["run_id"], "acknowledge": acknowledge,
        })

    async def history(self) -> None:
        row = next((item for item in self.roster["instances"] if item["id"] == self.instance), {})
        rows = await self.request("GET", self.target() + "/runs")
        if self.view == "inbox":
            run = next((item for item in rows["runs"] if item.get("result")), None)
            self.show_detail(briefing_text(run) if run else "No briefing has completed for this instance.")
        elif self.view == "history":
            lines = [f"{row['project']} · {row['id']}"]
            for run in rows["runs"]:
                label = (run.get("result") or {}).get("summary") or run.get("reason") or ""
                lines.append(f"{utc(run['queued_at'])} · {run['state']} · {run['trigger']} · {run['id']}")
                if label:
                    lines.append(f"  {label}")
            self.show_detail("\n".join(lines) if rows["runs"] else "No runs have been recorded.")
        else:
            self.show_detail(json.dumps({"instance": row, "history": rows}, indent=2, ensure_ascii=False))

    async def open_instance(self) -> None:
        try:
            if self.view == "inbox":
                self.alert = next((row for row in self.roster["alerts"] if row["instance_id"] == self.instance), None)
                if self.alert is not None:
                    await self.open_alert()
                    return
            await self.history()
        except ValueError as exc:
            self.show_notice(str(exc))

    async def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        if self.operation_pending:
            return
        self.instance = str(event.row_key.value)
        if self.alert and self.alert["instance_id"] != self.instance:
            self.alert = None
        self.previewed_expression = None
        await self.open_instance()

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        action = event.button.id
        if action == "plugin-close":
            self.dismiss(None)
            return
        if self.operation_pending:
            return
        self.operation_pending = True
        try:
            await self.perform(action)
        except ValueError as exc:
            self.show_notice(str(exc))
        finally:
            self.operation_pending = False

    async def perform(self, action: str | None) -> None:
        if action == "plugin-packages":
            rows = await self.request("GET", "/v1/plugins")
            self.show_detail(json.dumps(rows, indent=2, ensure_ascii=False))
            return
        target = self.target()
        if action == "plugin-ack":
            await self.read_alert(True)
            self.alert = None
            self.show_notice("Alert acknowledged.")
            return
        if action == "plugin-run":
            if self.manual_key is None or self.manual_key[0] != target:
                self.manual_key = (target, uuid.uuid4().hex)
            try:
                result = await self.request("POST", target + "/runs", {"request_id": self.manual_key[1]})
                self.show_notice(f"Run receipt {result['run_id']}")
                self.manual_key = None
            except ValueError as exc:
                self.show_notice(f"{exc} Retry uses the same request ID.")
                return
        elif action in {"plugin-pause", "plugin-resume"}:
            await self.request("POST", target + "/pause", {"paused": action == "plugin-pause"})
        elif action in {"plugin-preview", "plugin-save"}:
            expression = self.query_one("#plugin-cron", Input).value
            body = {"expression": expression, "timezone": "UTC"}
            if action == "plugin-preview":
                result = await self.request("POST", "/v1/plugin-agents/schedule-preview", body)
                self.previewed_expression = expression
                self.show_notice("Next UTC: " + " · ".join(utc(value) for value in result["upcoming"]))
                return
            if self.previewed_expression != expression:
                raise ValueError("Preview the exact cron expression before saving.")
            await self.request("PUT", target + "/schedule", body)
            self.previewed_expression = None
        self.roster = self.scoped_roster(await self.request("GET", "/v1/plugin-agents"))
        await self.render_roster()
        if any(row["id"] == self.instance for row in self.roster["instances"]):
            await self.open_instance()
        else:
            self.instance = None
            self.alert = None
            self.show_detail("")
            self.show_notice("The selected instance is no longer available in this view.")
