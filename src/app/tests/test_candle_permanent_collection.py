"""Permanent candle-collection system regressions (15 Dec 2026 incident).

Covers: FYERS Data-API budget governance (minute/day caps, priority
shedding, 429 cooldown, persistence), Download/Collector selection
isolation, sync-drain robustness (status failure must not skip pull;
unproductive batches must not wedge the queue), EC2 collect 429 abort,
reconcile 429 no-retry, and in-process sleep/wake recovery.
"""

from __future__ import annotations

import json
import threading
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pytest

from app.lifecycle.candle_collector import (
    run_collector_daemon,
)
from app.services.candle_sync_client_service import (
    CandleCollectorSyncService,
    load_collector_selection,
    load_download_selection,
    save_download_selection,
)
from app.services.ec2_candle_buffer_service import EC2CandleBufferService
from app.services.live_market_candle_service import LiveMarketCandleService
from broker.common.api_governance import (
    PRIORITY_COLLECTOR,
    PRIORITY_MANUAL_DOWNLOAD,
    PRIORITY_RECOVERY,
    PRIORITY_SESSION_PREP,
    ApiBudgetShedError,
    APIGovernor,
)
from data import candle_store


class _RateLimitedError(Exception):
    http_status = 429
    code = "RATE_LIMITED"


def _ok() -> str:
    return "ok"


# -- Governor: budget caps, priority shedding, 429 cooldown -------------------


def test_governor_minute_cap_sheds_background_and_enforces_hard_cap() -> None:
    gov = APIGovernor()
    gov.data_per_min = 3
    for _ in range(3):
        gov.call("hist", _ok, category="data", priority=PRIORITY_SESSION_PREP)
    with pytest.raises(ApiBudgetShedError):
        gov.call("hist", _ok, category="data", priority=PRIORITY_MANUAL_DOWNLOAD)
    with pytest.raises(ApiBudgetShedError):
        gov.call("hist", _ok, category="data", priority=PRIORITY_RECOVERY)
    # Hard minute limit applies to P1/P2 too (zero minute bypass).
    with pytest.raises(ApiBudgetShedError):
        gov.call("hist", _ok, category="data", priority=PRIORITY_SESSION_PREP)
    with pytest.raises(ApiBudgetShedError):
        gov.call("hist", _ok, category="data", priority=PRIORITY_COLLECTOR)


def test_governor_day_cap_and_persistence(tmp_path: Path) -> None:
    usage = tmp_path / "api_usage.json"
    gov = APIGovernor(usage_path=usage)
    gov.data_per_day = 2
    gov.call("hist", _ok, category="data", priority=PRIORITY_SESSION_PREP)
    gov.call("hist", _ok, category="data", priority=PRIORITY_SESSION_PREP)
    with pytest.raises(ApiBudgetShedError):
        gov.call("hist", _ok, category="data", priority=PRIORITY_COLLECTOR)
    with pytest.raises(ApiBudgetShedError):
        gov.call("hist", _ok, category="data", priority=PRIORITY_SESSION_PREP)
    # Usage persisted to disk and reloaded by a fresh governor (same IST day).
    gov._save_usage_locked()
    fresh = APIGovernor(usage_path=usage)
    assert fresh.usage_summary()["day_used"] == 2
    assert fresh.usage_summary()["local_blocks"] >= 2


def test_governor_429_cooldown_sheds_all_data_priorities_but_not_txn() -> None:
    gov = APIGovernor()

    def _raise429() -> None:
        raise _RateLimitedError("rate limited by venue (HTTP 429, retry in 5s)")

    with pytest.raises(_RateLimitedError):
        gov.call("hist", _raise429, category="data", priority=PRIORITY_RECOVERY)
    # All Data-API priorities shed during 429 cooldown (no P1/P2 bypass).
    with pytest.raises(ApiBudgetShedError):
        gov.call("hist", _ok, category="data", priority=PRIORITY_MANUAL_DOWNLOAD)
    with pytest.raises(ApiBudgetShedError):
        gov.call("hist", _ok, category="data", priority=PRIORITY_SESSION_PREP)
    # Txn reads (profile/positions/orders) stay isolated from Data-API 429s.
    assert gov.call("positions", _ok, category="txn", priority=0) == "ok"


def test_governor_txn_category_unaffected_by_data_caps() -> None:
    gov = APIGovernor()
    gov.data_per_min = 1
    gov.data_per_day = 1
    assert gov.call("hist", _ok, category="data", priority=PRIORITY_MANUAL_DOWNLOAD) == "ok"
    # Transaction-category work (orders/positions) has its own pacing and is
    # never shed by Data-API budget exhaustion.
    for _ in range(3):
        assert gov.call("positions", _ok, category="txn", priority=0) == "ok"


# -- Selection isolation -------------------------------------------------------


def test_download_selection_is_fully_isolated_from_collector(tmp_path: Path) -> None:
    save_download_selection(tmp_path, ["KEC"] + [f"SYM{i:03d}" for i in range(60)])
    assert load_collector_selection(tmp_path) is None
    dl = load_download_selection(tmp_path)
    assert dl is not None and len(dl.symbols) == 61


def _write_live_universe(pc_dir: Path, symbols: list[str]) -> None:
    live_dir = pc_dir / "live"
    live_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "kind": "vayren.strategy_universes",
        "version": 2,
        "universes": {
            "obr-c1c4": {
                "instruments": [f"NSE:{s}" for s in symbols],
                "symbols": [f"NSE:{s}" for s in symbols],
                "unresolved": [],
                "updated_at": "2026-12-04T00:00:00+00:00",
            }
        },
    }
    (live_dir / "strategy_universes.json").write_text(json.dumps(payload), encoding="utf-8")


class _RecordingBufferClient:
    def __init__(
        self, *, status_fails: bool = False, pull_batches: list[dict[str, Any]] | None = None
    ) -> None:
        self.status_fails = status_fails
        self.pull_batches = list(pull_batches or [])
        self.pushed_subscription: list[str] | None = None
        self.pull_calls = 0
        self.acked: list[tuple[str, str]] = []

    def status(self) -> dict[str, Any]:
        if self.status_fails:
            raise ConnectionError("EC2 unreachable (simulated)")
        return {"ok": True, "status": {"subscribed_symbols": [], "subscription_version": 0}}

    def set_subscription(
        self,
        symbols: list[str],
        *,
        expected_version: int | None = None,
        source: str = "local-pc",
    ) -> dict[str, Any]:
        _ = (expected_version, source)
        self.pushed_subscription = list(symbols)
        return {"ok": True, "ack": True, "subscription_version": 7}

    def pull_candles(
        self, *, symbols: Any = None, since_by_symbol: Any = None, limit: int = 1500
    ) -> dict[str, Any]:
        _ = (symbols, since_by_symbol, limit)
        self.pull_calls += 1
        if self.pull_batches:
            return self.pull_batches.pop(0)
        return {"ok": True, "candles": [], "has_more": False, "status": {}}

    def ack_candles(self, items: Any, *, ack_token: str = "") -> dict[str, Any]:
        _ = ack_token
        self.acked.extend((str(s), str(t)) for s, t in items)
        return {"ok": True, "acked_count": len(items), "status": {}}


def _buffer_rows(sym: str, *, invalid: bool = False) -> list[dict[str, Any]]:
    slots, _sp = candle_store.expected_closed_15m_slots_for_day(date(2026, 12, 4))
    rows: list[dict[str, Any]] = []
    for idx, stamp in enumerate(slots):
        price = 100.0 + idx * 0.25
        rows.append(
            {
                "symbol": sym,
                "candle_time": stamp,
                "interval": "15m",
                "open": price + 10.0 if invalid else price,
                "high": price - 5.0 if invalid else price + 1.5,
                "low": price - 0.5,
                "close": price + 0.5,
                "volume": 1000 + idx,
                "source": "fyers",
            }
        )
    return rows


def test_sync_uses_live_universe_not_download_selection(tmp_path: Path) -> None:
    _write_live_universe(tmp_path, ["KEC", "ZEEL"])
    save_download_selection(tmp_path, ["KEC", "ZEEL"] + [f"DL{i:03d}" for i in range(40)])
    client = _RecordingBufferClient()
    svc = CandleCollectorSyncService(tmp_path, buffer_client=client, backfill_lookback_days=1)
    rep = svc.sync_once(now_ist=datetime(2026, 12, 4, 15, 35, 0))
    # Desktop sync never pushes local-pc-collector subscription overwrites to EC2.
    assert client.pushed_subscription is None
    assert rep["selected_symbols"] == ["KEC", "ZEEL"]


def test_sync_status_failure_still_drains_buffer(tmp_path: Path) -> None:
    """A transient status failure must never skip the whole drain (15 Dec)."""
    _write_live_universe(tmp_path, ["KEC"])
    valid = _buffer_rows("KEC")
    client = _RecordingBufferClient(
        status_fails=True,
        pull_batches=[{"ok": True, "candles": valid, "has_more": False, "status": {}}],
    )
    svc = CandleCollectorSyncService(tmp_path, buffer_client=client, backfill_lookback_days=1)
    rep = svc.sync_once(now_ist=datetime(2026, 12, 4, 15, 35, 0))
    assert client.pull_calls >= 1
    assert rep["written_local"] == len(valid)


def test_sync_continues_past_unproductive_batch(tmp_path: Path) -> None:
    """A fully-quarantined first batch must not wedge the queue behind it."""
    _write_live_universe(tmp_path, ["KEC"])
    bad = _buffer_rows("KEC", invalid=True)
    good = _buffer_rows("KEC")
    client = _RecordingBufferClient(
        pull_batches=[
            {"ok": True, "candles": bad, "has_more": True, "status": {}},
            {"ok": True, "candles": good, "has_more": False, "status": {}},
        ]
    )
    svc = CandleCollectorSyncService(tmp_path, buffer_client=client, backfill_lookback_days=1)
    rep = svc.sync_once(now_ist=datetime(2026, 12, 4, 15, 35, 0))
    assert rep["written_local"] == len(good)
    assert client.pull_calls == 2


# -- EC2 collect: 429 aborts the cycle ----------------------------------------


def test_collect_once_aborts_cycle_on_first_429(tmp_path: Path) -> None:
    calls: list[str] = []

    def _history(sym: str, _iv: str, _s: datetime, _e: datetime) -> list[dict[str, Any]]:
        calls.append(sym)
        raise RuntimeError("rate limited by venue (HTTP 429, retry in 5s)")

    svc = EC2CandleBufferService(
        tmp_path / "ec2_buffer",
        history_fn=_history,
        broker_status_fn=lambda: (True, "fyers"),
        retry_delay_s=0.0,
    )
    svc.set_subscription(["KEC", "ZEEL", "SCI", "MOIL", "RCF"], source="test")
    result = svc.collect_once(now_ist=datetime(2026, 12, 4, 15, 35, 0), lookback_days=1)
    assert result["inserted_this_cycle"] == 0
    assert result["state"] == "DEGRADED"
    # One symbol attempted, then the cycle stopped (no 5x retry storm).
    assert calls == ["KEC"]


def test_reconcile_does_not_retry_on_429(tmp_path: Path) -> None:
    calls: list[str] = []

    def _history(sym: str, _iv: str, _s: datetime, _e: datetime) -> list[dict[str, Any]]:
        calls.append(sym)
        raise RuntimeError("rate limited by venue (HTTP 429, retry in 5s)")

    svc = LiveMarketCandleService(tmp_path, history_fn=_history)
    svc.reconcile_history("ZEEL", now_ist=datetime(2026, 12, 4, 15, 35, 0), lookback_days=2)
    # Missing slots coalesce into at most a couple of ranges; a 429 must not
    # double them with an immediate second attempt per range.
    assert 1 <= len(calls) <= 2


# -- Daemon lifecycle (no watchdog by design) ---------------------------------


def test_no_watchdog_surface_remains() -> None:
    """The collector must have NO watchdog process/task dependency at all."""
    import app.lifecycle.candle_collector as collector

    for name in (
        "watchdog_once",
        "build_watchdog_task_xml",
        "register_watchdog_task",
        "DEFAULT_WATCHDOG_TASK_NAME",
        "_heartbeat_stale",
        "_read_lock_pid",
    ):
        assert not hasattr(collector, name), name


def test_sleep_gap_detection() -> None:
    from app.lifecycle.candle_collector import _sleep_gap_seconds

    # Awake: wall and mono advance together -> ~0 gap.
    assert _sleep_gap_seconds(1000.0, 100.0, 1060.0, 160.0) == 0.0
    # Slept 1h: wall jumps 3600s, mono only 5s of active time -> ~3595 gap.
    assert _sleep_gap_seconds(1000.0, 100.0, 4600.0, 105.0) == 3595.0


def test_daemon_logs_stop_reason(tmp_path: Path, caplog: Any) -> None:
    class _FakeSvc:
        def sync_once(self) -> dict[str, Any]:
            return {
                "collector_health": "HEALTHY",
                "selected_symbols": ["KEC"],
                "inserted_from_buffer": 0,
                "inserted_from_backfill": 0,
                "written_local": 0,
                "acked_to_ec2": 0,
            }

    import logging

    fake_svc: Any = _FakeSvc()
    with caplog.at_level(logging.INFO):
        rc = run_collector_daemon(
            tmp_path,
            interval_seconds=60.0,
            sync_service=fake_svc,
            max_cycles=2,
        )
    assert rc == 0
    assert "reason=max_cycles" in caplog.text
    assert "daemon started" in caplog.text and "pid=" in caplog.text


def test_governor_shared_usage_file_merges_across_instances(tmp_path: Path) -> None:
    """Two governor instances sharing one usage file spend ONE budget."""
    usage = tmp_path / "api_usage.json"
    g1 = APIGovernor(usage_path=usage)
    g1.data_per_min = 2
    assert g1.call("hist", _ok, category="data", priority=PRIORITY_MANUAL_DOWNLOAD) == "ok"
    assert g1.call("hist", _ok, category="data", priority=PRIORITY_MANUAL_DOWNLOAD) == "ok"
    g2 = APIGovernor(usage_path=usage)
    g2.data_per_min = 2
    with pytest.raises(ApiBudgetShedError):
        g2.call("hist", _ok, category="data", priority=PRIORITY_MANUAL_DOWNLOAD)


def test_formation_ingest_accepts_universe_symbols_beyond_active_chart(tmp_path: Path) -> None:
    svc = LiveMarketCandleService(tmp_path)
    info = svc.select_series("KEC")
    gen = int(info["series_generation"])
    svc.set_formation_symbols(["ZEEL"])
    tick = {
        "symbol": "NSE:ZEEL-EQ",
        "price": 100.0,
        "timestamp": "2026-12-04T09:20:00",
        "volume": 1000,
    }
    res = svc.ingest_ticks([tick], now_ist=datetime(2026, 12, 4, 9, 20, 0), series_generation=gen)
    assert res["accepted"] == 1
    outlier = dict(tick, symbol="NSE:SCI-EQ")
    res2 = svc.ingest_ticks(
        [outlier], now_ist=datetime(2026, 12, 4, 9, 20, 0), series_generation=gen
    )
    assert res2["accepted"] == 0 and res2["rejected"] == 1


def test_recovery_dryrun_reports_exact_gaps(tmp_path: Path) -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "candle_recovery_dryrun",
        Path(__file__).resolve().parents[3] / "tools" / "candle_recovery_dryrun.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def _bars(_sym: str, _iv: str, _s: datetime, _e: datetime) -> list[dict[str, Any]]:
        slots, _sp = candle_store.expected_closed_15m_slots_for_day(date(2026, 12, 4))
        return [
            {
                "date": datetime.fromisoformat(stamp),
                "open": 100.0 + i * 0.25,
                "high": 101.5 + i * 0.25,
                "low": 99.5 + i * 0.25,
                "close": 100.5 + i * 0.25,
                "volume": 1000 + i,
            }
            for i, stamp in enumerate(slots)
        ]

    ec2 = EC2CandleBufferService(
        tmp_path / "ec2_buffer",
        history_fn=_bars,
        broker_status_fn=lambda: (True, "fyers"),
    )
    ec2.set_subscription(["KEC"], source="test")
    ec2.collect_once(now_ist=datetime(2026, 12, 4, 15, 35, 0), lookback_days=1)

    pc_dir = tmp_path / "pc"
    pc_dir.mkdir()
    slots, _sp = candle_store.expected_closed_15m_slots_for_day(date(2026, 12, 4))
    seeded = [
        (stamp, 100.0 + i * 0.25, 101.5 + i * 0.25, 99.5 + i * 0.25, 100.5 + i * 0.25, 1000 + i)
        for i, stamp in enumerate(slots[:5])
    ]
    with candle_store_store_conn(pc_dir / "KEC.db") as con:
        con.execute(
            "CREATE TABLE IF NOT EXISTS ohlcv (candle_time TEXT PRIMARY KEY, "
            "open REAL, high REAL, low REAL, close REAL, volume INTEGER)"
        )
        con.executemany("INSERT OR REPLACE INTO ohlcv VALUES (?,?,?,?,?,?)", seeded)

    plan = module.build_plan(
        buffer_db=tmp_path / "ec2_buffer" / "candle_buffer.db",
        pc_data_dir=pc_dir,
        lookback_days=1,
        today=date(2026, 12, 4),
    )
    kec = plan["per_symbol"]["KEC"]
    assert kec["buffer_unacked"] == len(slots)
    assert kec["planned_pull_rows"] == len(slots) - 5
    assert kec["missing_count"] == 0
    assert kec["buffer_pc_conflicts"] == 0
    assert plan["read_only"] is True


def candle_store_store_conn(path: Path) -> Any:
    import sqlite3

    return sqlite3.connect(path)


def test_daemon_thread_lifecycle_smoke(tmp_path: Path) -> None:
    """Daemon loop honors stop event (signal path uses the same halt flag)."""
    stop = threading.Event()
    cycles = {"n": 0}

    class _FakeSvc:
        def sync_once(self) -> dict[str, Any]:
            cycles["n"] += 1
            stop.set()
            return {
                "collector_health": "IDLE",
                "selected_symbols": [],
                "inserted_from_buffer": 0,
                "inserted_from_backfill": 0,
                "written_local": 0,
                "acked_to_ec2": 0,
            }

    fake_svc: Any = _FakeSvc()
    rc = run_collector_daemon(
        tmp_path,
        interval_seconds=60.0,
        sync_service=fake_svc,
        stop_event=stop,
    )
    assert rc == 0 and cycles["n"] == 1
    time.sleep(0.05)
