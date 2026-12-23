"""Mathematical equivalence, caching, incremental, scheduling, and failure tests."""

from __future__ import annotations

import json
import threading
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from app.services.market_strategy_cache import (
    BACKTEST_CACHE_SCHEMA_VERSION,
    BacktestCacheKey,
    PersistentBacktestCache,
)
from app.services.market_strategy_scheduler import (
    P0_SELECTED,
    P2_NEIGHBOR,
    BacktestScheduler,
    select_preload_neighbors,
)
from app.services.market_strategy_service import MarketStrategyService
from market import Bar
from strategy.market_runtime import MarketStrategyRuntime, _strategy_performance
from strategy.obr_c1c4_engine import Bar as EngineBar
from strategy.obr_c1c4_engine import OBREngine, StrategyConfig


def _next_day(d: date) -> date:
    nxt = d + timedelta(days=1)
    while nxt.weekday() >= 5:
        nxt += timedelta(days=1)
    return nxt


def _synthetic_bars(symbol: str, n_days: int, *, zero_vol: bool = False) -> tuple[Bar, ...]:
    """Build deterministic 30m bars exercising wins, losses, breakeven, and NT days."""
    vol = 0 if zero_vol else 1000
    cur = date(2020, 1, 1)
    out: list[Bar] = [
        Bar(symbol, 100.0, 100.0, 100.0, 100.0, vol, f"{cur.isoformat()} 15:00:00", "30m")
    ]
    for i in range(n_days):
        cur = _next_day(cur)
        ds = cur.isoformat()
        mode = i % 4
        if mode == 0:  # win: fill 98.0, EOD 96.0 (+2.0)
            out.extend(
                [
                    Bar(symbol, 100.0, 101.0, 99.0, 100.0, vol, f"{ds} 09:15:00", "30m"),
                    Bar(symbol, 100.0, 100.5, 99.5, 100.0, vol, f"{ds} 09:45:00", "30m"),
                    Bar(symbol, 100.0, 100.8, 99.2, 100.0, vol, f"{ds} 10:15:00", "30m"),
                    Bar(symbol, 100.0, 100.5, 98.0, 98.5, vol, f"{ds} 10:45:00", "30m"),
                    Bar(symbol, 98.5, 99.0, 97.5, 97.8, vol, f"{ds} 11:15:00", "30m"),
                    Bar(symbol, 96.0, 96.5, 95.5, 96.0, vol, f"{ds} 15:15:00", "30m"),
                ]
            )
        elif mode == 1:  # loss: fill 98.0, SL 100.8 (-2.8)
            out.extend(
                [
                    Bar(symbol, 100.0, 101.0, 99.0, 100.0, vol, f"{ds} 09:15:00", "30m"),
                    Bar(symbol, 100.0, 100.5, 99.5, 100.0, vol, f"{ds} 09:45:00", "30m"),
                    Bar(symbol, 100.0, 100.8, 99.2, 100.0, vol, f"{ds} 10:15:00", "30m"),
                    Bar(symbol, 100.0, 100.5, 98.0, 98.5, vol, f"{ds} 10:45:00", "30m"),
                    Bar(symbol, 98.5, 99.0, 97.5, 98.2, vol, f"{ds} 11:15:00", "30m"),
                    Bar(symbol, 99.0, 101.0, 98.5, 100.2, vol, f"{ds} 12:15:00", "30m"),
                ]
            )
        elif mode == 2:  # breakeven: fill 98.0, EOD 98.0 (0.0)
            out.extend(
                [
                    Bar(symbol, 100.0, 101.0, 99.0, 100.0, vol, f"{ds} 09:15:00", "30m"),
                    Bar(symbol, 100.0, 100.5, 99.5, 100.0, vol, f"{ds} 09:45:00", "30m"),
                    Bar(symbol, 100.0, 100.8, 99.2, 100.0, vol, f"{ds} 10:15:00", "30m"),
                    Bar(symbol, 100.0, 100.5, 98.0, 98.5, vol, f"{ds} 10:45:00", "30m"),
                    Bar(symbol, 98.5, 99.0, 97.5, 98.0, vol, f"{ds} 11:15:00", "30m"),
                    Bar(symbol, 98.0, 98.5, 97.5, 98.0, vol, f"{ds} 15:15:00", "30m"),
                ]
            )
        else:  # NT day
            out.extend(
                [
                    Bar(symbol, 100.0, 101.0, 99.0, 100.0, vol, f"{ds} 09:15:00", "30m"),
                    Bar(symbol, 100.0, 100.5, 99.5, 100.0, vol, f"{ds} 09:45:00", "30m"),
                    Bar(symbol, 100.0, 100.8, 99.2, 100.0, vol, f"{ds} 10:15:00", "30m"),
                    Bar(symbol, 100.0, 100.6, 99.4, 100.0, vol, f"{ds} 10:45:00", "30m"),
                    Bar(symbol, 100.0, 100.5, 99.5, 100.0, vol, f"{ds} 15:15:00", "30m"),
                ]
            )
    return tuple(out)


def _reference_engine_trades(bars: tuple[Bar, ...]) -> tuple[list[tuple[Any, ...]], dict[str, Any]]:
    cfg = StrategyConfig(maxDays=0)
    eng = OBREngine(cfg)
    for i, b in enumerate(bars):
        s = str(b.timestamp)
        h, m = int(s[11:13]), int(s[14:16])
        eng.process_bar(
            EngineBar(
                i,
                s,
                float(b.open),
                float(b.high),
                float(b.low),
                float(b.close),
                float(b.volume),
                date(int(s[:4]), int(s[5:7]), int(s[8:10])),
                h > cfg.exitHour or (h == cfg.exitHour and m >= cfg.exitMinute),
            )
        )
    perf = _strategy_performance(eng, "OBR C1C4", [], bars=bars)
    assert perf is not None
    sig = [
        (
            t.entry_time,
            t.exit_time,
            t.direction,
            t.entry_price,
            t.exit_price,
            t.day_type,
            t.exit_reason,
            t.day_points,
        )
        for t in eng.trades
    ]
    return sig, perf


def test_equivalence_full_optimized_l1_l2_incremental_and_restart(tmp_path: Path) -> None:
    bars = _synthetic_bars("EQTEST", 1050)
    ref_sig, ref_perf = _reference_engine_trades(bars)

    # Optimized runtime (cold full + incremental 1 new candle + multiple candles)
    rt = MarketStrategyRuntime()
    r_prefix = rt.run("obr-c1c4", "EQTEST", "30m", bars[:-12])
    r_one = rt.run("obr-c1c4", "EQTEST", "30m", bars[:-11])
    r_full = rt.run("obr-c1c4", "EQTEST", "30m", bars)
    assert r_prefix.performance is not None
    assert r_one.performance is not None
    assert r_full.performance == ref_perf

    # Verify individual trades in runtime session match reference identically
    session = next(iter(rt._sessions.values()))
    opt_sig = [
        (
            t.entry_time,
            t.exit_time,
            t.direction,
            t.entry_price,
            t.exit_price,
            t.day_type,
            t.exit_reason,
            t.day_points,
        )
        for t in session.logic.engine.trades
    ]
    assert opt_sig == ref_sig

    # L1 + L2 persistent cache + restart
    l2 = PersistentBacktestCache(tmp_path / "l2", enabled=True)
    svc = MarketStrategyService(persistent_cache=l2)
    svc.dispatch("indicator:add:OBR C1C4")
    cold = svc.build_overlay(symbol="EQTEST", timeframe="30m", bars=bars[-300:], backtest_bars=bars)
    warm = svc.build_overlay(symbol="EQTEST", timeframe="30m", bars=bars[-300:], backtest_bars=bars)
    assert cold["strategy_performance"] == ref_perf
    assert warm["strategy_performance"] == ref_perf
    assert warm["plots_unchanged"] is True

    # Simulate restart with fresh service & fresh L2 reader on same directory
    l2_restart = PersistentBacktestCache(tmp_path / "l2", enabled=True)
    svc_restart = MarketStrategyService(persistent_cache=l2_restart)
    svc_restart.dispatch("indicator:add:OBR C1C4")
    restarted = svc_restart.build_overlay(
        symbol="EQTEST", timeframe="30m", bars=bars[-300:], backtest_bars=bars
    )
    assert restarted["strategy_performance"] == ref_perf
    assert restarted["strategy_markers"] == cold["strategy_markers"]
    assert restarted["strategy_rays"] == cold["strategy_rays"]
    assert svc_restart.cache_stats()["l2_hits"] == 1


def test_l2_cache_corruption_schema_mismatch_and_silent_edit_recovery(tmp_path: Path) -> None:
    cache_dir = tmp_path / "bt_cache"
    cache = PersistentBacktestCache(cache_dir, max_entries=2, max_bytes=200_000, enabled=True)
    k1 = BacktestCacheKey("NSE", "AAA", "30m", "obr", "1.0", "h1", "p1", "10|a|b", "d1")
    assert cache.get(k1) is None
    assert cache.put(k1, {"profit": 10.0})
    assert cache.get(k1) == {"profit": 10.0}

    # Corrupt checksum silently -> auto-evict and return None
    entry_file = next(cache_dir.glob("*.json"))
    data = json.loads(entry_file.read_text(encoding="utf-8"))
    data["payload"]["profit"] = 9999.0
    entry_file.write_text(json.dumps(data), encoding="utf-8")
    assert cache.get(k1) is None
    assert cache.corrupt_evictions >= 1
    assert not entry_file.exists()

    # Corrupt JSON garbage -> auto-evict
    assert cache.put(k1, {"profit": 12.0})
    entry_file = next(cache_dir.glob("*.json"))
    entry_file.write_text("{truncated", encoding="utf-8")
    assert cache.get(k1) is None

    # Schema version mismatch -> rejected
    assert cache.put(k1, {"profit": 13.0})
    entry_file = next(cache_dir.glob("*.json"))
    bad_schema = json.loads(entry_file.read_text(encoding="utf-8"))
    bad_schema["schema_version"] = BACKTEST_CACHE_SCHEMA_VERSION + 99
    entry_file.write_text(json.dumps(bad_schema), encoding="utf-8")
    assert cache.get(k1) is None

    # Bounded LRU eviction (max_entries=2)
    k2 = BacktestCacheKey("NSE", "BBB", "30m", "obr", "1.0", "h1", "p1", "10|a|b", "d2")
    k3 = BacktestCacheKey("NSE", "CCC", "30m", "obr", "1.0", "h1", "p1", "10|a|b", "d3")
    assert cache.put(k1, {"sym": "AAA"})
    time.sleep(0.02)
    assert cache.put(k2, {"sym": "BBB"})
    time.sleep(0.02)
    assert cache.put(k3, {"sym": "CCC"})
    assert cache.stats()["entries"] == 2

    # Silent mid-history edit (same count & same first/last timestamp!) invalidates L1 & L2
    bars = _synthetic_bars("EDITTEST", 120)
    svc = MarketStrategyService(persistent_cache=PersistentBacktestCache(tmp_path / "l2_edit"))
    svc.dispatch("indicator:add:OBR C1C4")
    r_orig = svc.build_overlay(
        symbol="EDITTEST", timeframe="30m", bars=bars[-100:], backtest_bars=bars
    )
    edited_list = list(bars)
    old = edited_list[6]  # day 1 EOD open changed (row count & first/last ts identical!)
    edited_list[6] = Bar(
        old.symbol, 95.0, 95.5, 94.5, 95.0, old.volume, old.timestamp, old.bar_size
    )
    edited = tuple(edited_list)
    assert len(edited) == len(bars)
    assert edited[0].timestamp == bars[0].timestamp
    assert edited[-1].timestamp == bars[-1].timestamp
    r_edit = svc.build_overlay(
        symbol="EDITTEST", timeframe="30m", bars=edited[-100:], backtest_bars=edited
    )
    assert r_edit["strategy_performance"]["profit"] != r_orig["strategy_performance"]["profit"]


def test_has_cached_overlay_and_param_or_strategy_change_invalidation(tmp_path: Path) -> None:
    bars = _synthetic_bars("CACHECHK", 40)
    svc = MarketStrategyService(persistent_cache=PersistentBacktestCache(tmp_path / "l2"))
    svc.dispatch("indicator:add:OBR C1C4")
    sig = "abc123456789"
    ident = f"{len(bars)}|{bars[0].timestamp}|{bars[-1].timestamp}|{sig}"
    svc.build_overlay(
        symbol="CACHECHK",
        timeframe="30m",
        bars=bars,
        bars_revision=ident,
    )
    import hashlib

    expected_data_sig = hashlib.sha256(f"CACHECHK|30m|{ident}".encode()).hexdigest()[:12]
    assert svc.has_cached_overlay("CACHECHK", "30m", expected_data_sig)
    assert not svc.has_cached_overlay("OTHER", "30m", expected_data_sig)

    # Parameter change invalidates L1 immediately
    svc.dispatch('indicator:params:OBR C1C4:{"c1ThresholdPct": 1.5}')
    assert not svc.has_cached_overlay("CACHECHK", "30m", expected_data_sig)


def test_empty_zero_volume_and_strategy_removal_safety(tmp_path: Path) -> None:
    svc = MarketStrategyService(persistent_cache=PersistentBacktestCache(tmp_path / "l2"))
    svc.dispatch("indicator:add:OBR C1C4")
    empty = svc.build_overlay(symbol="EMPTY", timeframe="30m", bars=())
    assert empty["strategy_performance"] == {}

    zbars = _synthetic_bars("ZVOL", 20, zero_vol=True)
    res = svc.build_overlay(symbol="ZVOL", timeframe="30m", bars=zbars)
    assert res["strategy_performance"]["days"] == 20

    svc.dispatch("indicator:remove:OBR C1C4")
    removed = svc.build_overlay(symbol="ZVOL", timeframe="30m", bars=zbars)
    assert removed.get("strategy_performance") in (None, {})


def test_scheduler_priority_dedup_cancellation_throttle_and_neighbors() -> None:
    wl = [f"S{i}" for i in range(530)]
    assert select_preload_neighbors(wl, "S10", radius=2) == ["S11", "S9", "S12", "S8"]
    assert select_preload_neighbors(wl, "S0", radius=2) == ["S1", "S2"]
    assert select_preload_neighbors(wl, "MISSING", radius=2) == []

    # Low RAM throttles speculative P2 work but allows P0 user selection
    low_mem = BacktestScheduler(max_workers=2, memory_probe=lambda: 0.05)
    try:
        f_spec, _ = low_mem.submit("p2", lambda _c: 1, priority=P2_NEIGHBOR)
        assert f_spec is None
        assert low_mem.throttled == 1
        f_p0, is_new = low_mem.submit("p0", lambda _c: 42, priority=P0_SELECTED)
        assert f_p0 is not None and is_new
        assert f_p0.done.wait(timeout=2.0)
        assert f_p0.value == 42
    finally:
        low_mem.shutdown(wait=True)

    # Single-flight deduplication + generation cancellation
    sched = BacktestScheduler(max_workers=1, rapid_burst_ms=0.0, memory_probe=lambda: 0.80)
    started = threading.Event()
    release = threading.Event()
    calls = 0
    try:

        def _slow(_cancelled: Any) -> str:
            nonlocal calls
            calls += 1
            started.set()
            release.wait(timeout=2.0)
            return "ok"

        f1, n1 = sched.submit("same", _slow, priority=P0_SELECTED)
        assert started.wait(timeout=2.0)
        f2, n2 = sched.submit("same", _slow, priority=P0_SELECTED)
        assert n1 is True and n2 is False and f1 is f2
        assert sched.deduped == 1

        # Queue obsolete speculative task and bump generation -> cancelled cleanly
        gen0 = sched.current_generation()
        f_old, _ = sched.submit("old", lambda _c: "stale", priority=P2_NEIGHBOR, generation=gen0)
        sched.bump_generation()
        release.set()
        assert f1 is not None and f1.done.wait(timeout=2.0)
        assert f1.value == "ok"
        assert calls == 1
        assert f_old is not None and f_old.cancelled
        assert sched.cancelled >= 1
    finally:
        sched.shutdown(wait=True)


def test_1000_consecutive_rapid_switches_and_no_stale_leak(tmp_path: Path) -> None:
    syms = [f"STK{i:02d}" for i in range(21)]
    data = {s: _synthetic_bars(s, 30) for s in syms}
    svc = MarketStrategyService(persistent_cache=PersistentBacktestCache(tmp_path / "l2"))
    svc.dispatch("indicator:add:OBR C1C4")
    for i in range(1000):
        sym = syms[i % len(syms)]
        res = svc.build_overlay(symbol=sym, timeframe="30m", bars=data[sym])
        assert res["strategy_status"]["symbol"] == sym
        assert res["strategy_performance"]["days"] == 30
    stats = svc.cache_stats()
    assert stats["l1_entries"] <= 16
    assert stats["l2_hits"] + stats["l1_hits"] > 900
