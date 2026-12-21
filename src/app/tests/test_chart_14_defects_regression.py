"""Regression tests for the 14-defect MARKET chart, backtest, volume, and lifecycle fix."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from app import headless
from app.services.live_market_candle_service import LiveMarketCandleService
from app.services.market_data_service import MarketDataService
from app.services.market_strategy_service import MarketStrategyService
from market import Bar


def _write_temp_db(path: Path, bars: list[Bar]) -> None:
    con = sqlite3.connect(str(path))
    try:
        con.execute(
            "CREATE TABLE ohlcv ("
            "candle_time TEXT PRIMARY KEY, "
            "open REAL, high REAL, low REAL, close REAL, volume INTEGER)"
        )
        con.executemany(
            "INSERT INTO ohlcv(candle_time, open, high, low, close, volume) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [(b.timestamp, b.open, b.high, b.low, b.close, int(b.volume)) for b in bars],
        )
        con.commit()
    finally:
        con.close()


def _make_obr_bars(symbol: str, days: int = 80, *, low_price_prefix_days: int = 0) -> list[Bar]:
    """Generate deterministic 15m NSE sessions (09:15..15:15) with valid OBR setups."""
    start = datetime(2024, 1, 2, 9, 15)
    out: list[Bar] = []
    cur = start
    built = 0
    while built < days:
        if cur.weekday() >= 5:
            cur += timedelta(days=1)
            continue
        base = 29.0 if built < low_price_prefix_days else 2000.0
        for slot in range(25):
            ts = (cur + timedelta(minutes=15 * slot)).strftime("%Y-%m-%d %H:%M:%S")
            if slot == 4:
                o, h, lo, c = base + 3.0, base + 5.0, base - 1.0, base + 1.0
            elif slot == 6:
                o, h, lo, c = base + 0.5, base + 1.0, base - 3.0, base - 2.0
            elif slot == 24:
                o, h, lo, c = base - 1.5, base - 0.5, base - 2.5, base - 1.0
            else:
                o, h, lo, c = base, base + 1.5, base - 1.0, base + 0.5
            vol = 0 if (built == 0 and slot == 1) else 121_998
            out.append(
                Bar(
                    symbol=symbol,
                    open=o,
                    high=h,
                    low=lo,
                    close=c,
                    volume=vol,
                    timestamp=ts,
                    bar_size="15m",
                    source="sqlite",
                )
            )
        built += 1
        cur += timedelta(days=1)
    return out


def test_backtest_performance_invariant_across_scroll_limits_and_viewport_updates(
    tmp_path: Path,
) -> None:
    """P02: performance table must reflect full eligible DB history regardless of chart limit."""
    bars = _make_obr_bars("TESTSYM", days=90)
    _write_temp_db(tmp_path / "TESTSYM.db", bars)
    repo = MarketDataService(tmp_path)
    strat_dir = str(Path(__file__).resolve().parents[3] / "src" / "strategy")
    svc = MarketStrategyService(strategy_dir=strat_dir)
    ok, _ = svc.dispatch("indicator:add:obr-c1c4", strategy_dir=strat_dir)
    assert ok

    full_snap = headless._market_snapshot(
        repo,
        {"symbol": "TESTSYM", "timeframe": "30m", "limit": None},
        strat_dir,
        data_dir=tmp_path,
        strategy_service=svc,
    )
    expected = full_snap.get("strategy_performance")
    assert expected and expected["days"] > 0
    # Every evaluated trading date is counted (traded, no-trade and
    # invalidated days), independent of chart limit / zoom / pan.
    assert expected["total_tested_days"] == 90

    for lim in (200, 400, 800):
        snap = headless._market_snapshot(
            repo,
            {"symbol": "TESTSYM", "timeframe": "30m", "limit": lim},
            strat_dir,
            data_dir=tmp_path,
            strategy_service=svc,
        )
        assert snap["strategy_performance"] == expected
        assert snap["has_more_bars"] is (lim < len(repo.get_bars("TESTSYM", "30m", None)))

        vp = headless._viewport_update(
            repo,
            {
                "symbol": "TESTSYM",
                "timeframe": "30m",
                "limit": lim,
                "visible_start": 0,
                "visible_end": 120,
                "generation": 1,
            },
            strat_dir,
            strategy_service=svc,
        )
        if "strategy_performance" in vp:
            assert vp["strategy_performance"] == expected


def test_indicator_and_volume_100_add_remove_cycles_without_stale_removed_leak() -> None:
    """P04: 100 add/remove/re-add cycles keep rows clean and simultaneous with Volume."""
    strat_dir = str(Path(__file__).resolve().parents[3] / "src" / "strategy")
    svc = MarketStrategyService(strategy_dir=strat_dir)
    ok, _ = svc.dispatch("indicator:add:Vol", strategy_dir=strat_dir)
    assert ok
    for _ in range(100):
        assert svc.dispatch("indicator:add:obr-c1c4", strategy_dir=strat_dir)[0]
        assert "obr-c1c4" in svc.active_strategy_ids()
        assert "volume" in svc.active_indicator_ids()
        assert svc.dispatch("indicator:rm:obr-c1c4", strategy_dir=strat_dir)[0]
        assert "obr-c1c4" not in svc.active_strategy_ids()
        assert "volume" in svc.active_indicator_ids()
    for _ in range(100):
        assert svc.dispatch("indicator:rm:Vol", strategy_dir=strat_dir)[0]
        assert svc.dispatch("indicator:add:Vol", strategy_dir=strat_dir)[0]
        assert svc.active_indicator_ids().count("volume") == 1


@pytest.mark.parametrize("tf", ["15m", "30m", "45m", "1h", "2h", "4h", "1D", "1W"])
def test_complete_history_accessible_across_supported_timeframes(tmp_path: Path, tf: str) -> None:
    """P10: DB coverage spans earliest low-price bar to latest bar across all timeframes."""
    bars = _make_obr_bars("MIXED", days=20, low_price_prefix_days=5)
    _write_temp_db(tmp_path / "MIXED.db", bars)
    repo = MarketDataService(tmp_path)
    out = repo.get_bars("MIXED", tf, None)
    assert out
    assert out[0].timestamp.startswith("2024-01-01" if tf == "1W" else "2024-01-02")
    assert out[0].low < 35.0
    assert out[-1].high > 1990.0


def test_live_volume_reset_clears_next_trading_day(tmp_path: Path) -> None:
    """P11: intra-day cumulative reset stays unverified, new session clears the latch."""
    svc = LiveMarketCandleService(tmp_path)
    day1 = datetime(2026, 12, 18, 9, 20)
    svc.select_series("TEST", "15m", now_ist=day1)
    res1 = svc.ingest_ticks(
        [
            {
                "symbol": "NSE:TEST-EQ",
                "price": 100.0,
                "volume": 5000.0,
                "volume_kind": "cumulative_day",
                "raw_ltp_present": True,
                "timestamp": f"{day1.isoformat()}+05:30",
            },
            {
                "symbol": "NSE:TEST-EQ",
                "price": 101.0,
                "volume": 1000.0,
                "volume_kind": "cumulative_day",
                "raw_ltp_present": True,
                "timestamp": f"{(day1 + timedelta(minutes=1)).isoformat()}+05:30",
            },
        ],
        now_ist=day1 + timedelta(minutes=2),
        mono_now=10.0,
    )
    assert res1["accepted"] == 2
    snap1 = svc.build_market_delta(
        "TEST", "15m", now_ist=day1 + timedelta(minutes=2), mono_now=11.0
    )
    assert snap1["volume_unverified"] is True

    day2 = datetime(2026, 12, 21, 9, 15, 5)
    res2 = svc.ingest_ticks(
        [
            {
                "symbol": "NSE:TEST-EQ",
                "price": 102.0,
                "volume": 500.0,
                "volume_kind": "cumulative_day",
                "raw_ltp_present": True,
                "timestamp": f"{day2.isoformat()}+05:30",
            }
        ],
        now_ist=day2 + timedelta(seconds=10),
        mono_now=20.0,
    )
    assert res2["accepted"] == 1
    snap2 = svc.build_market_delta(
        "TEST", "15m", now_ist=day2 + timedelta(seconds=10), mono_now=21.0
    )
    assert snap2["volume_unverified"] is False
