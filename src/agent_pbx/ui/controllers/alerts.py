from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from functools import partial
from typing import Any

from textual.app import ScreenStackError
from textual.widgets import Static

from ..screens import (
    DynamicResourceApprovalScreen,
    OperatorHandoffApprovalScreen,
    OperatorHandoffCompletionScreen,
    OperatorReadyActionScreen,
    WorkerBeeControlledRunScreen,
)
from ..screens.message_scope import MessageScopeScreen
from ._base import TUIController
from .operator_handoffs import float_value


@dataclass(frozen=True)
class Alert:
    priority: int
    created_at: float
    kind: str
    item_id: str
    open: Callable[[], Awaitable[Any]]

    @property
    def key(self) -> tuple[str, str]:
        return self.kind, self.item_id

    def sort_key(self) -> tuple[int, float, str, str]:
        return self.priority, self.created_at, self.kind, self.item_id


def alert_time(value: object) -> float:
    stamp = float_value(value)
    return stamp if stamp is not None and math.isfinite(stamp) else math.inf


class AlertNavigationController(TUIController):
    """Walk pending reviews without changing their durable state."""

    def __init__(self, host: Any) -> None:
        super().__init__(host)
        self._seen: set[tuple[str, str]] = set()
        self._lock = asyncio.Lock()

    async def action_focus_next_alert(self) -> None:
        if self._lock.locked():
            return
        async with self._lock:
            await self._focus_next()

    async def _focus_next(self) -> None:
        try:
            screen = self.screen
        except ScreenStackError:
            screen = None
        if isinstance(screen, DynamicResourceApprovalScreen):
            screen.action_approve_selected()
            return
        reviews = (
            self.active_workerbee_controlled_run_screen(),
            self.active_ready_action_screen(),
            self.active_handoff_approval_screen(),
            self.active_completion_receipt_screen(),
        )
        if any(review is not None and review is not screen for review in reviews):
            self.notify("Finish or close the current action before cycling alerts.", severity="warning")
            return
        if any((
            self.handoff_approval_opening_operator_id,
            self.handoff_action_opening_operator_id,
            self.completion_receipt_opening_operator_id,
            self.workerbee_run_opening_operator_id,
        )):
            return
        dm_screen = screen if isinstance(screen, MessageScopeScreen) else None
        alerts = await self._dm_alerts(dm_screen)
        if alerts is None:
            return
        if not any(alert.key not in self._seen for alert in alerts):
            alerts.extend(await self._ordinary_alerts())
            self._seen.intersection_update(alert.key for alert in alerts)
        remaining = [alert for alert in alerts if alert.key not in self._seen]
        if not remaining:
            self._seen.clear()
            remaining = alerts

        # A modal may have closed or gained a confirmation while the reads ran.
        if screen is not None and self.screen is not screen:
            return
        if dm_screen is not None or (screen is not None and screen in reviews):
            await screen.dismiss()
        if not remaining:
            self.notify("No Agent or Operator alerts are pending.")
            return
        target = min(remaining, key=Alert.sort_key)
        await target.open()
        self._seen.add(target.key)

    async def _dm_alerts(self, screen: MessageScopeScreen | None) -> list[Alert] | None:
        if self.remote_client_role == "observer" or not (
            self.pending_message_scope_count or screen is not None
        ):
            return []
        try:
            data = await self.message_scope_payload("GET", "/v2/messages/scopes")
        except RuntimeError as error:
            self.notify(str(error), severity="warning")
            return None
        pending = [row for row in data["requests"] if row["state"] == "pending"]
        self.pending_message_scope_count = len(pending)
        return [
            Alert(
                0, alert_time(row.get("created_at")), "dm", row["request_id"],
                partial(self._show_dm, data, row["request_id"]),
            )
            for row in pending
        ]

    async def _show_dm(self, data: dict[str, Any], request_id: str) -> None:
        await self.push_screen(
            MessageScopeScreen(self.host, data, self.selected_agent_id, selected_id=request_id)
        )

    async def _ordinary_alerts(self) -> list[Alert]:
        reads = [
            *(self._workerbee_alerts(agent_id) for agent_id in self.pending_workerbee_controlled_run_operators()),
            *(self._handoff_alerts(agent_id) for agent_id in self.pending_handoff_operators()),
            *(self._completion_alerts(agent_id) for agent_id in self.pending_completion_operators()),
        ]
        ready_operators = set(self.ready_handoff_action_operators())
        if ready_operators:
            reads.append(self._ready_action_alerts(ready_operators))
        alerts: list[Alert] = []
        for batch in await asyncio.gather(*reads, return_exceptions=True):
            if isinstance(batch, asyncio.CancelledError):
                raise batch
            if isinstance(batch, BaseException):
                self.notify(f"Unable to read pending reviews: {batch}", severity="warning")
            else:
                alerts.extend(batch)
        unseen = {
            agent_id
            for _, agent_ids in self.unseen_latest_alert_groups()
            for agent_id in agent_ids
            if agent_id in self.agents
        }
        for agent_id in unseen:
            stamp = alert_time(self.latest_report_timestamp(agent_id))
            alerts.append(
                Alert(1, stamp, "report", f"{agent_id}:{stamp}", partial(self._show_report, agent_id))
            )
        attention = self.query_one_or_none("#attention", Static)
        agent_id = self.attention_agent_id
        if (
            not alerts
            and attention is not None
            and attention.has_class("attention-active")
            and agent_id in self.agents
        ):
            alerts.append(
                Alert(1, math.inf, "flash", str(self.flash_generation), partial(self._show_report, agent_id))
            )
        return alerts

    async def _show_report(self, agent_id: str) -> None:
        if await self.open_agent_latest(agent_id):
            self.clear_flash(self.flash_generation)
        else:
            self.notify(f"Alert target {agent_id} is no longer available.", severity="warning")

    def _list_alerts(
        self,
        kind: str,
        rows: list[dict[str, Any]],
        id_field: str,
        screen: Callable[[list[dict[str, Any]]], Any],
    ) -> Iterable[Alert]:
        return [
            Alert(
                1, alert_time(row.get("created_at")), kind, str(row[id_field]),
                partial(self._show_list_review, screen, row, rows),
            )
            for row in rows
            if row.get(id_field)
        ]

    async def _show_list_review(
        self,
        screen: Callable[[list[dict[str, Any]]], Any],
        selected: dict[str, Any],
        rows: list[dict[str, Any]],
    ) -> None:
        # Review screens already select the first row. Keep every row available
        # for manual selection or batch review.
        ordered = [selected, *(row for row in rows if row is not selected)]
        await self.push_screen(screen(ordered))

    async def _workerbee_alerts(self, operator_id: str) -> Iterable[Alert]:
        return self._list_alerts(
            "workerbee", await self.fetch_workerbee_controlled_runs(operator_id), "request_id",
            lambda rows: WorkerBeeControlledRunScreen(
                operator_agent_id=operator_id, requests=rows
            ),
        )

    async def _handoff_alerts(self, operator_id: str) -> Iterable[Alert]:
        rows = await self.fetch_operator_handoffs(operator_id, limit=100)
        return self._list_alerts(
            "handoff", self.pending_source_handoffs(operator_id, rows), "handoff_id",
            lambda rows: OperatorHandoffApprovalScreen(operator_agent_id=operator_id, handoffs=rows),
        )

    async def _completion_alerts(self, recipient_id: str) -> Iterable[Alert]:
        rows = await self.fetch_operator_completion_deliveries(
            recipient_id, unacknowledged_only=True, limit=100
        )
        return self._list_alerts(
            "completion", rows, "completion_delivery_id",
            lambda rows: OperatorHandoffCompletionScreen(recipient_agent_id=recipient_id, deliveries=rows),
        )

    async def _ready_action_alerts(self, ready_operators: set[str]) -> Iterable[Alert]:
        return [
            Alert(
                1, alert_time(row.get("updated_at")), "action", str(row["handoff_id"]),
                partial(self._show_ready_action, row),
            )
            for row in await self.fetch_operator_handoff_actions()
            if row.get("handoff_id") and row.get("target_operator_agent_id") in ready_operators
        ]

    async def _show_ready_action(self, row: dict[str, Any]) -> None:
        await self.push_screen(OperatorReadyActionScreen(row))
