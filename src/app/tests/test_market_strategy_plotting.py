"""Integration tests for MarketStrategyService and headless MARKET snapshots."""

from __future__ import annotations

import io
import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from app import headless as hmod
from app.services.market_data_service import MarketDataService
from app.services.market_strategy_service import MarketStrategyService
from strategy.market_runtime import (
    FORBIDDEN_MARKET_ORDER_APIS,
    NO_EVENTS,
    PLOTS_RENDERED,
    STRATEGY_ERROR,
    STRATEGY_NOT_SELECTED,
    TIMEFRAME_UNSUPPORTED,
    ZERO_EVENT_MESSAGE,
)
from strategy.registry import StrategyRegistry, reset_strategy_registry
from strategy.tests.test_market_plotting import (
    DUMMY_STRATEGY_SOURCE,
    RAISING_STRATEGY_SOURCE,
    SILENT_STRATEGY_SOURCE,
)


def _seed_symbol_db(
    db_path: Path,
    days: int = 2,
    *,
    flat_no_trade: bool = False,
) -> None:
    """Create a canonical 15m SQLite candle DB (matching MarketDataService schema)."""
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "CREATE TABLE IF NOT EXISTS ohlcv ("
        "candle_time TEXT PRIMARY KEY, "
        "open REAL, high REAL, low REAL, close REAL, volume INTEGER)"
    )
    rows: list[tuple[str, float, float, float, float, int]] = []
    start_day = datetime(2026, 2, 2, 9, 15)
    for d in range(days):
        day_base = start_day + timedelta(days=d)
        # 24 x 15m bars per day (09:15..15:00) -> 12 x 30m aggregated candles!
        for slot in range(24):
            ts = (day_base + timedelta(minutes=15 * slot)).strftime("%Y-%m-%d %H:%M:%S")
            b30 = slot // 2
            if flat_no_trade:
                o, h, low, c = 200.0, 200.5, 199.5, 200.0
            elif d == 0:
                if b30 == 2:  # 10:15..10:45 REF bar
                    o, h, low, c = 104.0, 106.0, 100.0, 102.0
                elif b30 == 3:  # 10:45..11:15 break below refLow -> SELL
                    o, h, low, c = 101.5, 102.0, 98.5, 99.0
                elif b30 == 4:
                    o, h, low, c = 99.0, 100.5, 97.5, 98.0
                else:
                    o, h, low, c = 102.0, 103.0, 101.0, 102.0
            else:
                if b30 == 2:
                    o, h, low, c = 100.0, 101.0, 99.0, 100.0
                elif b30 == 3:
                    o, h, low, c = 100.5, 103.5, 100.0, 102.5
                else:
                    o, h, low, c = 100.0, 100.8, 99.2, 100.0
            rows.append((ts, o, h, low, c, 5000 + slot * 100))
    conn.executemany("INSERT INTO ohlcv VALUES (?, ?, ?, ?, ?, ?)", rows)
    conn.commit()
    conn.close()


def _make_repo(tmp_path: Path) -> tuple[MarketDataService, Path, Path]:
    data_dir = tmp_path / "data"
    strat_dir = tmp_path / "strategies"
    data_dir.mkdir(parents=True)
    strat_dir.mkdir(parents=True)
    _seed_symbol_db(data_dir / "TEXRAIL.db", days=2, flat_no_trade=False)
    _seed_symbol_db(data_dir / "INFY.db", days=1, flat_no_trade=True)
    return MarketDataService(data_dir), data_dir, strat_dir


def test_obr_plots_appear_on_market_and_refresh_no_duplicates(tmp_path: Path) -> None:
    reset_strategy_registry()
    repo, data_dir, strat_dir = _make_repo(tmp_path)
    svc = MarketStrategyService(strategy_dir=str(strat_dir))

    ok, msg = svc.dispatch("indicator:add:OBR C1C4", strategy_dir=str(strat_dir))
    assert ok, msg
    # Adding twice must never duplicate the strategy instance
    svc.dispatch("indicator:add:obr-c1c4", strategy_dir=str(strat_dir))
    assert svc.active_strategy_ids() == ("obr-c1c4",)

    snap1 = hmod._market_snapshot(
        repo,
        {"symbol": "TEXRAIL", "timeframe": "30m"},
        str(strat_dir),
        data_dir=data_dir,
        strategy_service=svc,
    )
    assert snap1["selected_symbol"] == "TEXRAIL"
    assert snap1["timeframe"] == "30m"
    assert "OBR C1C4" in snap1["strategies"]
    assert snap1["indicators"] == {"OBR C1C4": True}
    assert "OBR C1C4" in snap1["indicator_params"]
    assert snap1["strategy_rays"], "OBR REF HIGH/LOW rays must reach MARKET snapshot"
    assert snap1["strategy_markers"], "OBR signal/EOD/no-trade markers must reach MARKET snapshot"
    assert snap1["strategy_status"]["visible"] is True
    assert snap1["strategy_status"]["strategy"] == "OBR C1C4"
    assert snap1["strategy_status"]["runtime_status"] == PLOTS_RENDERED
    assert snap1["strategy_status"]["events_generated"] > 0
    assert snap1["run_record"] is not None
    assert snap1["run_record"]["symbol"] == "TEXRAIL"
    assert snap1["run_record"]["timeframe"] == "30m"

    # Repeated refresh keeps exact count (never duplicates plots)
    snap2 = hmod._market_snapshot(
        repo,
        {"symbol": "TEXRAIL", "timeframe": "30m"},
        str(strat_dir),
        data_dir=data_dir,
        strategy_service=svc,
    )
    assert snap2["strategy_markers"] == snap1["strategy_markers"]
    assert snap2["strategy_rays"] == snap1["strategy_rays"]
    assert not (data_dir / "live" / "strategy_universes.json").exists()
    reset_strategy_registry()


def test_real_texrail_30m_obr_if_local_data_available() -> None:
    real_db = Path(r"D:\ZerodhaTradingData\TEXRAIL.db")
    if not real_db.is_file():
        pytest.skip("Local D:\\ZerodhaTradingData\\TEXRAIL.db not present")
    reset_strategy_registry()
    repo = MarketDataService(real_db.parent)
    strat_dir = (
        str(Path(r"D:\VAYREN_STRATEGIES"))
        if Path(r"D:\VAYREN_STRATEGIES").is_dir()
        else str(real_db.parent)
    )
    svc = MarketStrategyService(strategy_dir=strat_dir)
    svc.dispatch("indicator:add:OBR C1C4", strategy_dir=strat_dir)
    snap = hmod._market_snapshot(
        repo,
        {"symbol": "TEXRAIL", "timeframe": "30m", "limit": 500},
        strat_dir,
        data_dir=real_db.parent,
        strategy_service=svc,
    )
    assert snap["selected_symbol"] == "TEXRAIL"
    assert snap["timeframe"] == "30m"
    assert len(snap["bars"]) > 10
    assert snap["strategy_status"]["runtime_status"] == PLOTS_RENDERED
    assert len(snap["strategy_rays"]) > 0
    assert len(snap["strategy_markers"]) > 0
    reset_strategy_registry()


def test_symbol_timeframe_strategy_change_clears_old_plots(tmp_path: Path) -> None:
    reset_strategy_registry()
    repo, data_dir, strat_dir = _make_repo(tmp_path)
    svc = MarketStrategyService(strategy_dir=str(strat_dir))
    svc.dispatch("indicator:add:OBR C1C4", strategy_dir=str(strat_dir))

    tex = hmod._market_snapshot(
        repo,
        {"symbol": "TEXRAIL", "timeframe": "30m"},
        str(strat_dir),
        data_dir=data_dir,
        strategy_service=svc,
    )
    assert len(tex["strategy_markers"]) > 0

    # Switching symbol replaces plots cleanly with INFY's own result
    infy = hmod._market_snapshot(
        repo,
        {"symbol": "INFY", "timeframe": "30m"},
        str(strat_dir),
        data_dir=data_dir,
        strategy_service=svc,
    )
    assert infy["selected_symbol"] == "INFY"
    tex_ids = {m["event_id"] for m in tex["strategy_markers"]}
    infy_ids = {m["event_id"] for m in infy["strategy_markers"]}
    assert not (tex_ids & infy_ids)

    # Switching timeframe to 15m clears 30m plots & shows TIMEFRAME_UNSUPPORTED
    infy_15m = hmod._market_snapshot(
        repo,
        {"symbol": "TEXRAIL", "timeframe": "15m"},
        str(strat_dir),
        data_dir=data_dir,
        strategy_service=svc,
    )
    assert infy_15m["strategy_markers"] == []
    assert infy_15m["strategy_rays"] == []
    assert infy_15m["strategy_status"]["runtime_status"] == TIMEFRAME_UNSUPPORTED

    # Clearing strategy empties overlays and marks removed indicator
    ok, _ = svc.dispatch("indicator:clear", strategy_dir=str(strat_dir))
    assert ok
    cleared = hmod._market_snapshot(
        repo,
        {"symbol": "TEXRAIL", "timeframe": "30m"},
        str(strat_dir),
        data_dir=data_dir,
        strategy_service=svc,
    )
    assert cleared["strategy_markers"] == []
    assert cleared["strategy_rays"] == []
    assert cleared["strategy_status"]["runtime_status"] == STRATEGY_NOT_SELECTED
    assert cleared["strategy_status"]["visible"] is False
    reset_strategy_registry()


def test_indicator_command_routing_all_verbs_and_no_order_apis(tmp_path: Path) -> None:
    repo, data_dir, strat_dir = _make_repo(tmp_path)
    reg = StrategyRegistry()
    reg.create_or_update("DummyStrategy", DUMMY_STRATEGY_SOURCE, timeframe="30m")
    reg.create_or_update("SilentStrategy", SILENT_STRATEGY_SOURCE, timeframe="30m")
    reg.create_or_update("RaisingStrategy", RAISING_STRATEGY_SOURCE, timeframe="30m")

    svc = MarketStrategyService(registry=reg)
    assert svc.read_only is True
    for forbidden in FORBIDDEN_MARKET_ORDER_APIS:
        assert not hasattr(svc, forbidden)

    # Unknown strategy rejected cleanly without crashing
    ok_bad, err_bad = svc.dispatch("indicator:add:NON_EXISTENT")
    assert ok_bad is False
    assert "Unknown strategy" in err_bad
    bad_snap = hmod._market_snapshot(
        repo,
        {"symbol": "TEXRAIL", "timeframe": "30m"},
        str(strat_dir),
        data_dir=data_dir,
        strategy_service=svc,
    )
    assert bad_snap["strategy_status"]["runtime_status"] == STRATEGY_ERROR
    assert "NON_EXISTENT" in bad_snap.get("removed_indicators", [])

    # DummyStrategy renders automatically with marker + ray + line + text
    ok_add, _ = svc.dispatch("indicator:add:DummyStrategy")
    assert ok_add
    dummy_snap = hmod._market_snapshot(
        repo,
        {"symbol": "TEXRAIL", "timeframe": "30m"},
        str(strat_dir),
        data_dir=data_dir,
        strategy_service=svc,
    )
    assert len(dummy_snap["strategy_markers"]) == 1
    assert len(dummy_snap["strategy_rays"]) == 1
    assert len(dummy_snap["strategy_lines"]) == 1
    assert len(dummy_snap["strategy_text"]) == 1
    assert dummy_snap["strategy_status"]["runtime_status"] == PLOTS_RENDERED

    # toggle / hide / show
    svc.dispatch("indicator:hide:DummyStrategy")
    hidden_snap = hmod._market_snapshot(
        repo,
        {"symbol": "TEXRAIL", "timeframe": "30m"},
        str(strat_dir),
        data_dir=data_dir,
        strategy_service=svc,
    )
    assert hidden_snap["indicators"] == {"DummyStrategy": False}
    assert hidden_snap["strategy_markers"] == []

    svc.dispatch("indicator:show:DummyStrategy")
    shown_snap = hmod._market_snapshot(
        repo,
        {"symbol": "TEXRAIL", "timeframe": "30m"},
        str(strat_dir),
        data_dir=data_dir,
        strategy_service=svc,
    )
    assert shown_snap["indicators"] == {"DummyStrategy": True}
    assert len(shown_snap["strategy_markers"]) == 1

    svc.dispatch("indicator:toggle:DummyStrategy")
    assert svc.is_visible("dummy-strategy") is False

    # remove + zero-event status
    svc.dispatch("indicator:remove:DummyStrategy")
    assert svc.active_strategy_ids() == ()

    svc.dispatch("indicator:add:SilentStrategy")
    silent_snap = hmod._market_snapshot(
        repo,
        {"symbol": "TEXRAIL", "timeframe": "30m"},
        str(strat_dir),
        data_dir=data_dir,
        strategy_service=svc,
    )
    assert silent_snap["strategy_status"]["runtime_status"] == NO_EVENTS
    assert silent_snap["strategy_status"]["message"] == ZERO_EVENT_MESSAGE

    # exception inside strategy does not crash MARKET
    svc.dispatch("indicator:clear")
    svc.dispatch("indicator:add:RaisingStrategy")
    err_snap = hmod._market_snapshot(
        repo,
        {"symbol": "TEXRAIL", "timeframe": "30m"},
        str(strat_dir),
        data_dir=data_dir,
        strategy_service=svc,
    )
    assert err_snap["strategy_status"]["runtime_status"] == STRATEGY_ERROR
    assert "boom inside bar logic" in err_snap["strategy_status"]["last_error"]


def test_indicator_params_override_and_headless_ipc_market_action(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reset_strategy_registry()
    repo, data_dir, strat_dir = _make_repo(tmp_path)
    svc = MarketStrategyService(strategy_dir=str(strat_dir))

    svc.dispatch("indicator:add:OBR C1C4", strategy_dir=str(strat_dir))
    ok_p, _ = svc.dispatch(
        'indicator:params:OBR C1C4:{"extendBars": 9}', strategy_dir=str(strat_dir)
    )
    assert ok_p is True
    snap_p = hmod._market_snapshot(
        repo,
        {"symbol": "TEXRAIL", "timeframe": "30m"},
        str(strat_dir),
        data_dir=data_dir,
        strategy_service=svc,
    )
    assert snap_p["strategy_rays"]
    assert snap_p["strategy_rays"][0]["cap"] == 9

    svc.dispatch("indicator:clear-params:OBR C1C4", strategy_dir=str(strat_dir))
    snap_def = hmod._market_snapshot(
        repo,
        {"symbol": "TEXRAIL", "timeframe": "30m"},
        str(strat_dir),
        data_dir=data_dir,
        strategy_service=svc,
    )
    assert snap_def["strategy_rays"][0]["cap"] == 5

    # Verify IPC JSON command handling (`market_action` -> `market_snapshot`)
    out = io.StringIO()
    commands = [
        json.dumps(
            {
                "type": "market_action",
                "action": "indicator:add:OBR C1C4",
                "symbol": "TEXRAIL",
                "timeframe": "30m",
            }
        ),
        json.dumps(
            {
                "type": "market_action",
                "action": "indicator:clear",
                "symbol": "TEXRAIL",
                "timeframe": "30m",
            }
        ),
    ]
    import argparse

    cmd_iter = iter([*commands, hmod._LAB_EOF])
    monkeypatch.setattr(hmod.sys, "stdout", out)
    monkeypatch.setattr(hmod, "_ensure_stdin_reader", lambda: None)
    monkeypatch.setattr(hmod, "_next_line", lambda: next(cmd_iter, hmod._LAB_EOF))
    monkeypatch.setattr(hmod, "_ensure_download_service", lambda *_a, **_kw: object())
    monkeypatch.setattr(hmod, "_download_snapshot", lambda: {"open": False})

    # Re-use headless backend with mocked download/stdin and real SQLite repository
    args = argparse.Namespace(
        data_dir=str(data_dir),
        strategy_dir=str(strat_dir),
        log_level="WARNING",
    )
    assert hmod.run_headless_backend(args) == 0
    lines = [json.loads(line) for line in out.getvalue().strip().splitlines() if line.strip()]
    snapshots = [m["data"] for m in lines if m.get("type") == "market_snapshot"]
    assert len(snapshots) == 2
    assert snapshots[0]["strategy_status"]["runtime_status"] == PLOTS_RENDERED
    assert len(snapshots[0]["strategy_rays"]) > 0
    assert snapshots[1]["strategy_status"]["runtime_status"] == STRATEGY_NOT_SELECTED
    assert snapshots[1]["strategy_rays"] == []
    assert "OBR C1C4" in snapshots[1]["removed_indicators"]
    reset_strategy_registry()
