"""Numeric five-field UTC cron with bounded calendar search."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from itertools import product

from .contracts import ContractError

MINUTE = 60
DAY = 86_400
MAX_SEARCH_DAYS = 146_097
TOKEN = re.compile(r"(?:(\*)|(\d{1,2})(?:-(\d{1,2}))?)(?:/(\d{1,2}))?")


def _field(expression: str, low: int, high: int) -> frozenset[int]:
    values: set[int] = set()
    for token in expression.split(","):
        match = TOKEN.fullmatch(token)
        if match is None:
            raise ContractError("unsupported numeric cron field")
        star, first, last, increment = match.groups()
        start = low if star else int(first)
        end = high if star else int(last or first)
        step = int(increment or 1)
        if not low <= start <= end <= high or not 1 <= step <= high - low + 1:
            raise ContractError("cron field is out of range")
        if increment and not (star or last):
            raise ContractError("cron step requires a wildcard or range")
        values.update(range(start, end + 1, step))
    return frozenset(values)


@dataclass(frozen=True)
class Cron:
    expression: str
    minutes: tuple[int, ...]
    dom: frozenset[int]
    months: frozenset[int]
    dow: frozenset[int]
    any_dom: bool
    any_dow: bool

    @classmethod
    def parse(cls, expression: str) -> Cron:
        if not isinstance(expression, str) or len(expression) > 200 or "\n" in expression:
            raise ContractError("cron must be five numeric UTC fields")
        fields = expression.split()
        if len(fields) != 5:
            raise ContractError("cron must be five numeric UTC fields")
        minute, hour, dom, month, dow = (
            _field(part, lo, hi)
            for part, (lo, hi) in zip(fields, ((0,59),(0,23),(1,31),(1,12),(0,7)))
        )
        result = cls(
            " ".join(fields), tuple(sorted(h * 60 + m for h, m in product(hour, minute))),
            dom, month, frozenset(value % 7 for value in dow),
            fields[2] == "*", fields[4] == "*",
        )
        # February 29 can occur in a leap year. A restricted weekday
        # can satisfy a restricted, impossible month day by cron's OR.
        max_days = (31, 29, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)
        if result.any_dow and min(dom) > max(max_days[m - 1] for m in month):
            raise ContractError("cron has no possible occurrence")
        return result

    def _matches(self, day: date) -> bool:
        if day.month not in self.months:
            return False
        dom, dow = day.day in self.dom, (day.weekday() + 1) % 7 in self.dow
        if self.any_dom:
            return dow
        if self.any_dow:
            return dom
        return dom or dow

    def _find(self, anchor: int, direction: int) -> int:
        day = datetime.fromtimestamp(anchor, timezone.utc).date()
        offsets = self.minutes if direction > 0 else self.minutes[::-1]
        for _ in range(MAX_SEARCH_DAYS):
            if self._matches(day):
                start = (day - date(1970, 1, 1)).days * DAY
                for minute in offsets:
                    occurrence = start + minute * MINUTE
                    if (occurrence >= anchor if direction > 0 else occurrence <= anchor):
                        return occurrence
            day += timedelta(days=direction)
        raise ContractError("cron has no reachable occurrence")

    def next(self, after: int) -> int:
        return self._find(after + 1, 1)

    def previous(self, at_or_before: int) -> int:
        return self._find(at_or_before, -1)

    def preview(self, after: int) -> list[int]:
        values = []
        for _ in range(5):
            after = self.next(after)
            values.append(after)
        return values
