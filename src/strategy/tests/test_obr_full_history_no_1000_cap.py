"""Regression tests verifying OBR C1C4 retains full history (no 1000-day cap)."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import pytest

from app.services.market_strategy_service import MarketStrategyService
from market import Bar
from strategy.market_runtime import _strategy_performance
from strategy.obr_c1c4_engine import Bar as EngineBar
from strategy.obr_c1c4_engine import OBREngine, StrategyConfig


def _next_trading_day(d: date) -> date:
    nxt = d + timedelta(days=1)
    while nxt.weekday() >= 5:
        nxt += timedelta(days=1)
    return nxt


def _make_session_bars(
    day: date,
    idx_start: int,
    *,
    outcome: str = "win",
    zero_volume: bool = False,
    incomplete: bool = False,
) -> list[EngineBar]:
    """Build one synthetic 30m session (C1..C4 + break + exit) for OBREngine.

    Outcomes:
      - ``win``: SHORT fills at 98.0, EOD exits at 96.0 (+2.0 pts)
      - ``loss``: SHORT fills at 98.0, hits SL refHigh 100.8 (-2.8 pts)
      - ``breakeven``: SHORT fills at 98.0, EOD exits at 98.0 (0.0 pts)
      - ``nt``: passes C1/C4, never breaks refLow, records NO TRADE at 15:15
    """
    vol = 0.0 if zero_volume else 1000.0
    ds = day.isoformat()
    if incomplete:
        return [
            EngineBar(idx_start, f"{ds} 09:15:00", 100.0, 101.0, 99.0, 100.0, vol, day),
            EngineBar(idx_start + 1, f"{ds} 09:45:00", 100.0, 100.5, 99.5, 100.0, vol, day),
        ]
    bars = [
        EngineBar(idx_start, f"{ds} 09:15:00", 100.0, 101.0, 99.0, 100.0, vol, day),  # C1
        EngineBar(idx_start + 1, f"{ds} 09:45:00", 100.0, 100.5, 99.5, 100.0, vol, day),  # C2
        EngineBar(idx_start + 2, f"{ds} 10:15:00", 100.0, 100.8, 99.2, 100.0, vol, day),  # C3 REF
    ]
    if outcome == "nt":
        bars.append(EngineBar(idx_start + 3, f"{ds} 10:45:00", 100.0, 100.6, 99.4, 100.0, vol, day))
        bars.append(
            EngineBar(
                idx_start + 4,
                f"{ds} 15:15:00",
                100.0,
                100.5,
                99.5,
                100.0,
                vol,
                day,
                is_exit_time=True,
            )
        )
        return bars

    # C4 breaks refLow (99.2) cleanly without touching refHigh (100.8)
    bars.append(EngineBar(idx_start + 3, f"{ds} 10:45:00", 100.0, 100.5, 98.0, 98.5, vol, day))
    # Subsequent bar fills pending SLM SELL at 98.0 (below refHigh 100.8 so it is not invalidated).
    if outcome == "loss":
        bars.append(EngineBar(idx_start + 4, f"{ds} 11:15:00", 98.5, 99.0, 97.5, 98.2, vol, day))
        bars.append(EngineBar(idx_start + 5, f"{ds} 12:15:00", 99.0, 101.0, 98.5, 100.2, vol, day))
    elif outcome == "breakeven":
        bars.append(EngineBar(idx_start + 4, f"{ds} 11:15:00", 98.5, 99.0, 97.5, 98.0, vol, day))
        bars.append(
            EngineBar(
                idx_start + 5,
                f"{ds} 15:15:00",
                98.0,
                98.5,
                97.5,
                98.0,
                vol,
                day,
                is_exit_time=True,
            )
        )
    else:  # win
        bars.append(EngineBar(idx_start + 4, f"{ds} 11:15:00", 98.5, 99.0, 97.5, 97.8, vol, day))
        bars.append(
            EngineBar(
                idx_start + 5,
                f"{ds} 15:15:00",
                96.0,
                96.5,
                95.5,
                96.0,
                vol,
                day,
                is_exit_time=True,
            )
        )
    return bars


def _run_synthetic_days(num_days: int, *, outcome_fn: Any = None, max_days: int = 0):
    cfg = StrategyConfig(maxDays=max_days)
    eng = OBREngine(cfg)
    if num_days == 0:
        return eng, []
    cur = date(2020, 1, 2)
    bars: list[EngineBar] = []
    idx = 0
    # Seed previous day close so C1/C4 MetaLabel evaluates cleanly on day 1.
    prev_bar = EngineBar(
        idx, "2020-01-01 15:15:00", 100.0, 100.0, 100.0, 100.0, 1000.0, date(2020, 1, 1)
    )
    eng.process_bar(prev_bar)
    idx += 1
    for i in range(num_days):
        outcome = outcome_fn(i) if outcome_fn is not None else "win"
        sess = _make_session_bars(cur, idx, outcome=outcome)
        for b in sess:
            eng.process_bar(b)
            bars.append(b)
        idx += len(sess)
        cur = _next_trading_day(cur)
    return eng, bars


def _make_market_bars(symbol: str, num_days: int, *, price_shift: float = 0.0) -> list[Bar]:
    """Generate canonical ``market.Bar`` 30m history suitable for MarketStrategyService."""
    cur = date(2020, 1, 1)
    out: list[Bar] = [
        Bar(
            symbol=symbol,
            open=100.0 + price_shift,
            high=100.0 + price_shift,
            low=100.0 + price_shift,
            close=100.0 + price_shift,
            volume=1000,
            timestamp=f"{cur.isoformat()} 15:00:00",
            bar_size="30m",
        )
    ]
    for _ in range(num_days):
        cur = _next_trading_day(cur)
        ds = cur.isoformat()
        p = price_shift
        out.extend(
            [
                Bar(symbol, 100 + p, 101 + p, 99 + p, 100 + p, 1000, f"{ds} 09:15:00", "30m"),
                Bar(symbol, 100 + p, 100.5 + p, 99.5 + p, 100 + p, 1000, f"{ds} 09:45:00", "30m"),
                Bar(symbol, 100 + p, 100.8 + p, 99.2 + p, 100 + p, 1000, f"{ds} 10:15:00", "30m"),
                Bar(symbol, 100 + p, 100.5 + p, 98 + p, 98.5 + p, 1000, f"{ds} 10:45:00", "30m"),
                Bar(symbol, 98.5 + p, 99 + p, 97.5 + p, 97.8 + p, 1000, f"{ds} 11:15:00", "30m"),
                Bar(symbol, 96 + p, 96.5 + p, 95.5 + p, 96 + p, 1000, f"{ds} 15:15:00", "30m"),
            ]
        )
    return out


def test_default_strategy_config_has_no_1000_day_cap() -> None:
    assert StrategyConfig().maxDays == 0


def _tested_bars(engine_bars: list[EngineBar]) -> list[Bar]:
    return [
        Bar("NSE:SYN", b.open, b.high, b.low, b.close, int(b.volume), str(b.ts), "30m")
        for b in engine_bars
    ]


@pytest.mark.parametrize("n_days", [0, 1, 999, 1000, 1001, 1500, 2500, 5000, 10000])
def test_full_history_retained_across_boundary_counts(n_days: int) -> None:
    eng, bars = _run_synthetic_days(n_days)
    assert len(eng.sharedMarketDays) == n_days
    assert len(eng.trades) == n_days
    # Label arrays stay bounded without dropping statistical trade records.
    for arr in (
        eng.dayEntryPriceLabelArr,
        eng.dayEntryShapeLabelArr,
        eng.dayExitTextLabelArr,
        eng.dayExitShapeLabelArr,
        eng.dayNTLabelArr,
    ):
        assert len(arr) <= 2000
    if n_days == 0:
        assert _strategy_performance(eng, "OBR C1C4", [], bars=_tested_bars(bars)) is None
        return
    perf = _strategy_performance(eng, "OBR C1C4", [], bars=_tested_bars(bars))
    assert perf is not None
    assert perf["days"] == n_days
    assert perf["wins"] == n_days
    assert perf["losses"] == 0
    assert perf["closed_trades"] == n_days
    assert perf["profit"] == pytest.approx(2.0 * n_days, rel=0, abs=1e-6)
    assert perf["total_tested_days"] == n_days


def test_100000_synthetic_bars_processed_without_truncation() -> None:
    """Process 100,000+ bars (20,000 sessions of 5 bars) with zero truncation."""
    n_sessions = 20_000
    cfg = StrategyConfig()
    eng = OBREngine(cfg)
    cur = date(1950, 1, 2)
    eng.process_bar(
        EngineBar(0, "1949-12-30 15:15:00", 100.0, 100.0, 100.0, 100.0, 1000.0, date(1949, 12, 30))
    )
    bar_idx = 1
    for i in range(n_sessions):
        outcome = "nt" if (i % 5 == 0) else "loss"
        sess = _make_session_bars(cur, bar_idx, outcome=outcome)
        for b in sess:
            eng.process_bar(b)
        bar_idx += len(sess)
        cur = _next_trading_day(cur)
    assert bar_idx >= 100_000
    assert len(eng.sharedMarketDays) == n_sessions
    assert len(eng.trades) == n_sessions
    assert len(eng.dayEntryPriceLabelArr) <= 2000


def test_explicit_rolling_window_still_supported_when_requested() -> None:
    eng, _ = _run_synthetic_days(1200, max_days=1000)
    assert len(eng.sharedMarketDays) == 1000
    assert len(eng.trades) == 1000


def test_losing_streak_and_metrics_cross_record_1000() -> None:
    # First 500 days are losses, next 1000 are wins -> max_ls=500 must survive!
    def _outcome(i: int) -> str:
        if i < 500:
            return "loss"
        if i == 1499:
            return "breakeven"
        if i == 1498:
            return "nt"
        return "win"

    eng, bars = _run_synthetic_days(1500, outcome_fn=_outcome)
    perf = _strategy_performance(eng, "OBR C1C4", [], bars=_tested_bars(bars))
    assert perf is not None
    assert perf["days"] == 1500
    assert perf["losses"] == 500
    assert perf["wins"] == 998
    assert perf["no_trade_days"] == 1
    assert perf["closed_trades"] == 1498
    assert perf["max_losing_streak"] == 500
    assert perf["current_losing_streak"] == 0
    assert perf["profit"] == pytest.approx(998 * 2.0)
    assert perf["loss"] == pytest.approx(-500 * 2.8)
    assert perf["profit_factor"] == pytest.approx((998 * 2.0) / (500 * 2.8), abs=1e-4)
    # Breakeven (0.0) contributes to expectancy denominator (1499 non-NT trades)
    assert perf["expectancy"] == pytest.approx(((998 * 2.0) - (500 * 2.8)) / 1499, abs=1e-4)


def test_mixed_sessions_holidays_missing_candles_zero_volume_and_incomplete() -> None:
    cfg = StrategyConfig()
    eng = OBREngine(cfg)
    days = [
        date(2025, 1, 1),  # seed close
        date(2025, 1, 2),  # zero-volume valid win
        date(2025, 1, 3),  # incomplete (<4 bars, no exit bar)
        # Skip weekend + simulated holiday 2025-01-06
        date(2025, 1, 7),  # NT day
        date(2025, 1, 8),  # breakeven
        date(2025, 1, 9),  # loss
    ]
    all_bars: list[EngineBar] = [
        EngineBar(0, f"{days[0].isoformat()} 15:15:00", 100.0, 100.0, 100.0, 100.0, 1000.0, days[0])
    ]
    eng.process_bar(all_bars[0])
    idx = 1
    specs = [
        (days[1], {"outcome": "win", "zero_volume": True}),
        (days[2], {"incomplete": True}),
        (days[3], {"outcome": "nt"}),
        (days[4], {"outcome": "breakeven"}),
        (days[5], {"outcome": "loss"}),
    ]
    for d, kw in specs:
        sess = _make_session_bars(d, idx, **kw)
        for b in sess:
            eng.process_bar(b)
            all_bars.append(b)
        idx += len(sess)

    perf = _strategy_performance(eng, "OBR C1C4", [], bars=_tested_bars(all_bars))
    assert perf is not None
    assert perf["days"] == 4
    assert perf["wins"] == 1
    assert perf["losses"] == 1
    assert perf["no_trade_days"] == 1
    assert perf["closed_trades"] == 2
    # Note: seed bar (2020-01-01) is excluded from total_tested_days only if omitted;
    # here _run_synthetic_days doesn't append seed bar to bars so total_tested_days == n_days.
    # For mixed_sessions, seed bar IS in all_bars so total_tested_days == 6.
    assert perf["total_tested_days"] == 6
    assert perf["current_losing_streak"] == 1
    assert perf["max_losing_streak"] == 1


def test_service_full_history_cache_lru_restart_zoom_and_mid_history_db_update() -> None:
    sym_a = _make_market_bars("NSE:AAA", 1050)
    sym_b = _make_market_bars("NSE:BBB", 300, price_shift=50.0)
    svc = MarketStrategyService()
    ok, msg = svc.dispatch("indicator:add:OBR C1C4")
    assert ok, msg

    # Windowed chart view (last 300 bars) with full backtest_bars must match full view.
    res_full = svc.build_overlay(
        symbol="NSE:AAA",
        timeframe="30m",
        bars=sym_a[-300:],
        backtest_bars=sym_a,
        visible_start=0,
        visible_end=120,
    )
    perf_a = res_full["strategy_performance"]
    assert perf_a["days"] == 1050
    assert perf_a["wins"] == 1050

    # Zoom/scroll change leaves performance identical.
    res_zoom = svc.build_overlay(
        symbol="NSE:AAA",
        timeframe="30m",
        bars=sym_a[-300:],
        backtest_bars=sym_a,
        visible_start=200,
        visible_end=260,
    )
    assert res_zoom["strategy_performance"] == perf_a

    # Switch to B and back to A -> LRU cache keeps A isolated & intact.
    res_b = svc.build_overlay(symbol="NSE:BBB", timeframe="30m", bars=sym_b)
    assert res_b["strategy_performance"]["days"] == 300
    res_a_again = svc.build_overlay(
        symbol="NSE:AAA",
        timeframe="30m",
        bars=sym_a[-300:],
        backtest_bars=sym_a,
        visible_start=200,
        visible_end=260,
    )
    assert res_a_again["strategy_performance"] == perf_a
    assert res_a_again["plots_unchanged"] is True

    # Simulated DB edit strictly before the visible chart window invalidates cache!
    edited_a = list(sym_a)
    old_bar = edited_a[12]  # day 2 EOD open (idx 1 + 6 + 5) shifted 96 -> 95 (+3 instead of +2)
    edited_a[12] = Bar(
        old_bar.symbol,
        95.0,
        95.5,
        94.5,
        95.0,
        old_bar.volume,
        old_bar.timestamp,
        old_bar.bar_size,
    )
    res_edited = svc.build_overlay(
        symbol="NSE:AAA",
        timeframe="30m",
        bars=edited_a[-300:],
        backtest_bars=edited_a,
        visible_start=200,
        visible_end=260,
    )
    assert res_edited["strategy_performance"]["profit"] == pytest.approx(
        perf_a["profit"] + 1.0, abs=1e-4
    )

    # Fresh service instance (application restart) matches identical metrics.
    svc_restart = MarketStrategyService()
    ok2, msg2 = svc_restart.dispatch("indicator:add:OBR C1C4")
    assert ok2, msg2
    res_restart = svc_restart.build_overlay(
        symbol="NSE:AAA",
        timeframe="30m",
        bars=edited_a[-300:],
        backtest_bars=edited_a,
    )
    assert res_restart["strategy_performance"] == res_edited["strategy_performance"]
