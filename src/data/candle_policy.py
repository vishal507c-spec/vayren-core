"""Shared candle-session policy: user-excluded sessions.

One rule for every candle writer and reader in the product. Excluded dates
are EXACT dates (never a weekday and never a month/day pattern): 2026-12-05
was excluded by the user, not every Saturday and not every 5 December.

An excluded session is neither "missing" nor "saved":
* coverage must not count it as a gap to fetch;
* it must not be counted as available data either;
* the download planner must not request it (and any rows a broker still
  returns for it are dropped before the SQLite commit).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import date, datetime, timedelta, timezone
from typing import Any

#: Venue wall clock (IST): stored candle stamps are naive IST text.
VENUE_TZ = timezone(timedelta(hours=5, minutes=30))

#: Exact excluded sessions. Durable by construction (shipped in code), so an
#: app or server restart can never lose the exclusion.
EXCLUDED_SESSIONS: dict[date, str] = {
    date(2026, 12, 5): "User-excluded session",
}

#: Inclusive/exclusive bounds used for storage cleanup and commit filtering:
#: ``[EXCLUDED_START[day], EXCLUDED_END[day])`` in the DB's wall-clock text.
_STAMP = "%Y-%m-%d %H:%M:%S"


def _as_date(value: date | datetime | str | None) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    if len(text) >= 10:
        try:
            return date.fromisoformat(text[:10])
        except ValueError:
            return None
    return None


def is_excluded(value: date | datetime | str | None) -> bool:
    """True only for an exact excluded session date."""
    day = _as_date(value)
    return day is not None and day in EXCLUDED_SESSIONS


def exclusion_reason(value: date | datetime | str | None) -> str:
    day = _as_date(value)
    return EXCLUDED_SESSIONS.get(day, "") if day is not None else ""


def exclusion_bounds(value: date | datetime | str) -> tuple[str, str] | None:
    """``[start, end)`` wall-clock text bounds of the excluded session."""
    day = _as_date(value)
    if day is None or day not in EXCLUDED_SESSIONS:
        return None
    start = datetime(day.year, day.month, day.day)
    return start.strftime(_STAMP), (start + timedelta(days=1)).strftime(_STAMP)


def exclusion_notice() -> str:
    """One short line naming every excluded session (the UI shows it once)."""
    if not EXCLUDED_SESSIONS:
        return ""
    parts = [f"{day:%d %b %Y}" for day in sorted(EXCLUDED_SESSIONS)]
    return "Excluded session: " + ", ".join(parts) + "."


def filter_excluded_candles(
    candles: Sequence[Any],
) -> tuple[list[Any], int]:
    """Split candle rows by their OWN timestamp into ``(kept, dropped)``.

    Accepts dict rows (``date`` key) and ``(epoch, o, h, l, c, v)`` tuples, so
    every writer can share the same rule at its commit boundary.
    """
    kept: list[Any] = []
    dropped = 0
    for candle in candles:
        raw: Any
        if isinstance(candle, dict):
            raw = candle.get("date")
        elif isinstance(candle, (list, tuple)) and candle:
            raw = candle[0]
            if isinstance(raw, (int, float)):
                raw = datetime.fromtimestamp(float(raw), VENUE_TZ)
        else:
            raw = None
        if raw is not None and is_excluded(raw):
            dropped += 1
            continue
        kept.append(candle)
    return kept, dropped


def clip_excluded(start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
    """Split a requested window into sub-ranges that skip excluded days.

    Handles an excluded day in the MIDDLE of a range, not just a clamped end.
    Returns ``[]`` when the whole window is excluded.
    """
    if start > end:
        return []
    out: list[tuple[datetime, datetime]] = []
    cursor = start
    for day in sorted(EXCLUDED_SESSIONS):
        day_start = datetime(day.year, day.month, day.day)
        day_end = day_start + timedelta(days=1) - timedelta(seconds=1)
        if day_end < cursor or day_start > end:
            continue
        if cursor < day_start:
            out.append((cursor, min(end, day_start - timedelta(seconds=1))))
        cursor = max(cursor, day_end + timedelta(seconds=1))
        if cursor > end:
            break
    if cursor <= end:
        out.append((cursor, end))
    return [(a, b) for a, b in out if a <= b]


def has_eligible_day(start: datetime, end: datetime) -> bool:
    """True when at least one non-excluded day exists inside the window."""
    return bool(clip_excluded(start, end))


def is_excluded_iter(values: Iterable[Any]) -> bool:
    """True when every timestamp in ``values`` is excluded (empty is False)."""
    items = list(values)
    return bool(items) and all(is_excluded(value) for value in items)


__all__ = [
    "EXCLUDED_SESSIONS",
    "clip_excluded",
    "exclusion_bounds",
    "exclusion_notice",
    "exclusion_reason",
    "filter_excluded_candles",
    "has_eligible_day",
    "is_excluded",
    "is_excluded_iter",
]
