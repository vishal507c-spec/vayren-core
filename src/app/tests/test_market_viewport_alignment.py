"""Viewport-limit basis regression: markers must stay on their event candles.

Live sequence that used to shift every marker one candle ahead:

1. Full snapshot loads the last 1500 closed bars; strategy markers are
   indices into that list.
2. A live provisional candle appends in Rust -> ``bars.len() == 1501``.
3. Pan/zoom sent ``ViewportUpdate`` with ``limit=bars.len()`` (1501), so the
   backend reloaded a tail-1501 list whose head is one older bar; every
   overlay index computed on that basis landed one candle to the right.

The fix tracks the snapshot's requested limit and reuses it verbatim for
viewport requests. These tests pin both halves with the real OBR runtime:
the fixed sequence aligns every REF/SELL/EOD event timestamp with the
chart candle at its anchor index, and the old 1501 basis demonstrably
shifts by exactly one (characterization of the bug). Refresh (new tail),
stock switch (independent run) and backfill (limit growth) resync by
construction — each is checked against the same timestamp mapping.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from market import Bar
from strategy.market_runtime import MarketStrategyRuntime
from strategy.registry import get_strategy_registry, reset_strategy_registry

DAYS = 130
SLOTS_PER_DAY = 13  # 30m bars 09:15..15:15


def _day_bars(day: datetime, symbol: str) -> list[Bar]:
    flat = (100.0, 101.0, 99.0, 100.0)
    pattern = {
        2: (104.0, 106.0, 100.0, 102.0),  # reference candle (REF HIGH/LOW)
        3: (101.5, 102.0, 98.5, 99.0),  # break below ref low -> SELL entry
        4: (99.0, 100.5, 97.5, 98.0),
        12: (98.5, 99.5, 97.5, 99.0),  # 15:15 exit bar -> EOD
    }
    bars: list[Bar] = []
    for slot in range(SLOTS_PER_DAY):
        o, h, low, c = pattern.get(slot, flat if slot < 5 else (98.0, 99.0, 97.0, 98.5))
        ts = (day + timedelta(minutes=30 * slot)).strftime("%Y-%m-%d %H:%M:%S")
        bars.append(
            Bar(
                symbol=symbol,
                open=o,
                high=h,
                low=low,
                close=c,
                volume=10_000,
                timestamp=ts,
                bar_size="30m",
                source="sqlite",
            )
        )
    return bars


def _all_bars(symbol: str, days: int = DAYS) -> list[Bar]:
    start = datetime(2026, 1, 5, 9, 15)
    bars: list[Bar] = []
    for d in range(days):
        bars.extend(_day_bars(start + timedelta(days=d), symbol))
    return bars


def _run_events(bars: list[Bar], symbol: str):
    reset_strategy_registry()
    rt = MarketStrategyRuntime(registry=get_strategy_registry())
    res = rt.run("obr-c1c4", symbol, "30m", tuple(bars))
    assert res.status == "PLOTS_RENDERED", res.status
    return res.events


def _pick(events, semantic: str):
    hits = [e for e in events if e.semantic_style == semantic]
    assert hits, f"no {semantic} events in run"
    return hits[-1]


def _assert_aligned(events, rust_timestamps: list[str], label: str) -> None:
    """Each picked event's anchor must name its own timestamp's candle."""
    idx_by_ts = {ts: i for i, ts in enumerate(rust_timestamps)}
    for semantic in ("reference_high", "reference_low", "entry_sell", "exit_eod"):
        event = _pick(events, semantic)
        anchor = event.start_bar if event.event_kind == "RAY" else event.anchor_bar
        expected = idx_by_ts[event.timestamp]
        actual_ts = rust_timestamps[anchor]
        assert anchor == expected, (
            f"{label} {semantic}: anchor {anchor} != chart index {expected} "
            f"(event {event.timestamp}, candle at anchor {actual_ts})"
        )


def _provisional_after(last_ts: str) -> str:
    dt = datetime.strptime(last_ts, "%Y-%m-%d %H:%M:%S") + timedelta(minutes=30)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def test_tracked_limit_keeps_markers_on_event_candles_after_provisional() -> None:
    bars = _all_bars("LXCHEM")
    snapshot_bars = bars[-1500:]  # full-snapshot basis (limit=1500)
    rust_timestamps = [b.timestamp for b in snapshot_bars] + [
        _provisional_after(snapshot_bars[-1].timestamp)
    ]
    assert len(rust_timestamps) == 1501  # 1500 closed + 1 provisional

    # Fixed sequence: viewport reuses the tracked 1500 basis, so the backend
    # serves the identical list the snapshot used.
    fixed_events = _run_events(snapshot_bars, "LXCHEM")
    _assert_aligned(fixed_events, rust_timestamps, "tracked-limit")

    # Characterization of the pre-fix bug: limit=1501 basis shifts every
    # marker type by exactly +1 against the same chart list.
    buggy_bars = bars[-1501:]
    buggy_events = _run_events(buggy_bars, "LXCHEM")
    idx_by_ts = {ts: i for i, ts in enumerate(rust_timestamps)}
    for semantic in ("reference_high", "entry_sell", "exit_eod"):
        event = _pick(buggy_events, semantic)
        anchor = event.start_bar if event.event_kind == "RAY" else event.anchor_bar
        timestamp = event.timestamp
        assert timestamp is not None
        assert anchor == idx_by_ts[timestamp] + 1, semantic


def test_refresh_stock_switch_and_backfill_keep_alignment() -> None:
    bars = _all_bars("LXCHEM")
    # Refresh: one more closed day arrives; new snapshot tail (limit 1500)
    # drops the head bar and the chart list is replaced wholesale.
    refreshed = _all_bars("LXCHEM", days=DAYS + 1)
    snap2 = refreshed[-1500:]
    rust_ts = [b.timestamp for b in snap2] + [_provisional_after(snap2[-1].timestamp)]
    _assert_aligned(_run_events(snap2, "LXCHEM"), rust_ts, "refresh")

    # Stock switch: an independent symbol run aligns on its own basis.
    other = _all_bars("VIKRAN")
    snap_other = other[-1500:]
    rust_other = [b.timestamp for b in snap_other] + [_provisional_after(snap_other[-1].timestamp)]
    _assert_aligned(_run_events(snap_other, "VIKRAN"), rust_other, "stock-switch")

    # Backfill: tracked limit grows (1500 -> 7500 covers all bars); the
    # viewport basis becomes the full list and stays aligned.
    backfill = bars[-7500:]
    rust_full = [b.timestamp for b in backfill] + [_provisional_after(backfill[-1].timestamp)]
    _assert_aligned(_run_events(backfill, "LXCHEM"), rust_full, "backfill")
