"""Owner review for Kronos schedules and receipts."""

from __future__ import annotations

import json
from datetime import datetime, timezone

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import HorizontalScroll, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Select, Static, TabbedContent, TabPane, TextArea


class SchedulerScreen(ModalScreen[None]):
    CSS = """
    SchedulerScreen { align: center middle; }
    SchedulerScreen > Vertical { width: 94%; height: 92%; border: solid #9c5a28; padding: 0 1; }
    SchedulerScreen TabbedContent { height: 1fr; min-height: 4; }
    SchedulerScreen TabPane { padding: 0; height: 1fr; }
    SchedulerScreen VerticalScroll { height: 1fr; }
    SchedulerScreen TextArea { height: 1fr; }
    SchedulerScreen #cron-status { height: auto; max-height: 2; }
    SchedulerScreen HorizontalScroll { height: 3; }
    SchedulerScreen HorizontalScroll Button { margin-right: 1; }
    """
    BINDINGS = [Binding("escape", "dismiss_screen", "Close")]

    def __init__(self, request, roster, alert=None, requester=None, *, history=False):
        super().__init__()
        self.request = request
        self.roster = roster
        self.alert = alert
        self.requester = requester
        self.initial_view = "cron-runs" if history else "cron-overview"
        self.detail = None

    def compose(self) -> ComposeResult:
        schedules = self.roster["schedules"]
        selection = self.alert["schedule_id"] if self.alert else (
            schedules[0]["id"] if schedules else Select.BLANK
        )
        options = [
            (f"{row['owner_id']} · {row['state']} · {row['id'][:8]}", row["id"])
            for row in schedules
        ]
        if self.alert and not any(value == selection for _, value in options):
            options.append((f"Alert · {selection[:8]}", selection))
        with Vertical():
            yield Static("Kronos", markup=False)
            yield Select(options, value=selection, id="cron-schedule", prompt="Select a schedule")
            yield Static("", id="cron-status", markup=False)
            with TabbedContent(initial=self.initial_view):
                with TabPane("Schedule", id="cron-overview"):
                    with VerticalScroll():
                        yield Static("Select a schedule to see its timing and approval.", id="cron-review", markup=False)
                with TabPane("Runs", id="cron-runs"):
                    yield TextArea(read_only=True, id="cron-history", show_line_numbers=False)
                with TabPane("Edit plan"):
                    yield TextArea(id="cron-editor", show_line_numbers=False)
            yield Select([
                ("Create proposal", "propose"), ("Edit future revision", "edit"),
                ("Approve once", "once"), ("Approve until expiration", "expires"),
                ("Approve until campaign end", "campaign"),
                ("Approve until revoked", "until_revoked"),
                ("Enable", "enable"), ("Disable", "pause"), ("Run now", "run_now"),
                ("Skip next", "skip"), ("Cancel remaining", "cancel"), ("Revoke grant", "revoke"),
                ("Resolve uncertain occurrence", "resolve_uncertain"),
                ("Acknowledge alert", "acknowledge"),
            ], id="cron-action", prompt="Select an action")
            yield Input(placeholder="Expiration UTC epoch, campaign ID or resolution", id="cron-value")
            with HorizontalScroll():
                yield Button("Review action", id="cron-apply", variant="primary")
                yield Button("Refresh", id="cron-refresh")
                yield Button("Close", id="cron-close")

    def action_dismiss_screen(self):
        self.dismiss()

    async def reload(self, schedule_id) -> None:
        self.confirmation = None
        self.detail = None
        self.query_one("#cron-apply", Button).label = "Review action"
        if schedule_id is Select.BLANK:
            return
        try:
            self.detail = await self.request("GET", f"/v1/scheduler/schedules/{schedule_id}")
            row = self.detail
            times = [
                datetime.fromtimestamp(value, timezone.utc).isoformat()
                for value in row["preview_utc"]
            ]
            plan = row["plan"]
            grant = row["grant"]
            timing_label = f"Next UTC  {', '.join(times) if times else 'None'}"
            grant_label = f"Grant  {grant['mode']}" if grant else "Grant  Awaiting review"
            steps = [
                (f"{number}. {step['target']['agent_id']} · {step['action']} · {step['timeout']}s"
                 f"\n    {step['prompt']}")
                for number, step in enumerate(plan["steps"], 1)
            ]
            summary = [
                plan["title"], f"{row['state'].title()} · revision {row['revision']}",
                f"Requester  {row['owner']['agent_id']}", timing_label, grant_label, "", *steps,
            ]
            self.query_one("#cron-review", Static).update("\n".join(summary))
            self.query_one("#cron-history", TextArea).load_text(json.dumps(row["runs"], indent=2))
            timing = plan["timing"]
            edit = {
                "title": plan["title"],
                "timing": {
                    key: value for key, value in {
                        "kind": timing["kind"], "start": timing["start"], "end": timing["end"],
                        "count": timing["count"], "missed": timing["missed"],
                        "grace_seconds": timing["grace"], "timezone": timing["timezone"],
                        "fold": timing["fold"], "interval_seconds": timing["interval"],
                        "cron": timing["cron"],
                    }.items() if value is not None
                },
                "steps": [{
                    "target": step["target"]["agent_id"], "action": step["action"],
                    "timeout_seconds": step["timeout"],
                    **({"workflow_ref": step["workflow_ref"]} if step["action"] == "workflow"
                       else {"prompt": step["prompt"]}),
                } for step in plan["steps"]],
            }
            self.query_one("#cron-editor", TextArea).load_text(json.dumps(edit, indent=2))
        except (KeyError, ValueError) as exc:
            self.notice(str(exc))

    def notice(self, text):
        self.query_one("#cron-status", Static).update(text)

    async def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id == "cron-schedule":
            self.detail = None
            await self.reload(event.value)

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        from uuid import uuid4

        event.stop()
        button = event.button
        selected = self.query_one("#cron-schedule", Select)
        if button.id == "cron-close":
            self.dismiss()
            return
        if button.id == "cron-refresh":
            await self.reload(selected.value)
            return
        action = self.query_one("#cron-action", Select).value
        argument = self.query_one("#cron-value", Input).value.strip()
        try:
            if action is Select.BLANK:
                raise ValueError("Select an action")
            value = None
            if action in {"edit", "propose"}:
                value = json.loads(self.query_one("#cron-editor", TextArea).text)
            elif action in {"once", "expires", "campaign", "until_revoked"}:
                value = {"mode": action}
                if action == "expires":
                    value["expires_at"] = int(argument)
                if action == "campaign":
                    value["campaign_id"] = argument
                action = "approve"
            elif action == "resolve_uncertain":
                value = argument
            record = self.detail
            confirmation = action, selected.value, record["digest"] if record else None, value
            if getattr(self, "confirmation", None) != confirmation:
                self.confirmation = confirmation
                self.decision_id = str(uuid4())
                button.label = "Confirm action"
                self.notice(f"Confirm {action.replace('_', ' ')} for the displayed selection")
                return
            if action == "acknowledge":
                if self.alert is None:
                    raise ValueError("Open the alert from the Kronos banner or F8")
                await self.request("POST", f"/v1/scheduler/alerts/{self.alert['id']}/acknowledge")
                self.dismiss()
                return
            if action == "propose":
                if not self.requester:
                    raise ValueError("Select a managed Agent or Operator before opening Scheduler")
                endpoint = f"/v1/scheduler/agents/{self.requester}/proposal"
                body = {"request_id": self.decision_id, "plan": value}
            else:
                if not record:
                    raise ValueError("Select a schedule")
                endpoint = f"/v1/scheduler/schedules/{record['id']}/decision"
                body = {
                    "revision": record["revision"], "plan_sha": record["digest"],
                    "action": action, "value": value, "decision_id": self.decision_id,
                }
            result = await self.request("POST", endpoint, body)
            if action == "propose" and result["id"] != selected.value:
                self.roster = await self.request("GET", "/v1/scheduler")
                selected.set_options([
                    (f"{row['owner_id']} · {row['state']} · {row['id'][:8]}", row["id"])
                    for row in self.roster["schedules"]
                ])
                selected.value = result["id"]
            await self.reload(result["id"])
            self.notice("Scheduler decision recorded.")
        except (ValueError, KeyError) as exc:
            self.confirmation = None
            button.label = "Review action"
            self.notice(str(exc))
