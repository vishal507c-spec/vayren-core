"""Integration tests for MarketStrategyService and headless MARKET snapshots."""

from __future__ import annotations

import io
import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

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
    MarketStrategyRunResult,
    MarketStrategyRuntime,
)
from strategy.registry import StrategyRegistry, get_strategy_registry, reset_strategy_registry
from strategy.tests.test_market_plotting import (
    COUNTING_STRATEGY_SOURCE,
    DUMMY_STRATEGY_SOURCE,
    RAISING_STRATEGY_SOURCE,
    SILENT_STRATEGY_SOURCE,
    _make_30m_bars,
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


def _strat_row(
    sid: str,
    name: str,
    *,
    order: int = 0,
    visible: bool = True,
    parameters: dict[str, float] | None = None,
) -> dict[str, object]:
    return {
        "id": sid,
        "name": name,
        "visible": visible,
        "order": order,
        "parameters": parameters or {},
    }


def _chart_payload(rows: list[dict[str, object]], **extra: object) -> dict[str, object]:
    return {"schema_version": 1, "indicators": rows, **extra}


class _SpyRuntime(MarketStrategyRuntime):
    """Counts runtime executions so cache behavior is observable."""

    def __init__(self, inner: MarketStrategyRuntime) -> None:
        super().__init__(registry=inner.registry)
        self.inner = inner
        self.calls = 0

    def run(self, *args: Any, **kwargs: Any) -> MarketStrategyRunResult:
        self.calls += 1
        return self.inner.run(*args, **kwargs)


def _spy_service(
    strategy_dir: str, *sources: tuple[str, str]
) -> tuple[MarketStrategyService, _SpyRuntime, StrategyRegistry]:
    reset_strategy_registry()
    reg = get_strategy_registry(strategy_dir)
    for name, code in sources:
        reg.create_or_update(name, code, timeframe="30m")
    spy = _SpyRuntime(MarketStrategyRuntime(registry=reg))
    svc = MarketStrategyService(registry=reg, runtime=spy)
    return svc, spy, reg


def test_restore_recreates_parameters_and_order(tmp_path: Path) -> None:
    reset_strategy_registry()
    repo, data_dir, strat_dir = _make_repo(tmp_path)
    svc = MarketStrategyService(strategy_dir=str(strat_dir))
    payload = _chart_payload(
        [_strat_row("obr-c1c4", "OBR C1C4", order=2, parameters={"extendBars": 7})]
    )
    summary = svc.restore(payload, strategy_dir=str(strat_dir))
    assert summary["restore_status"] == "READY"
    assert summary["restored_count"] == 1
    assert svc.active_strategy_ids() == ("obr-c1c4",)

    snap = hmod._market_snapshot(
        repo,
        {"symbol": "TEXRAIL", "timeframe": "30m"},
        str(strat_dir),
        data_dir=data_dir,
        strategy_service=svc,
    )
    assert snap["strategy_rays"]
    assert snap["strategy_rays"][0]["cap"] == 7, "restored parameter drives the run"
    rows = snap["indicator_rows"]
    assert [row["id"] for row in rows] == ["obr-c1c4"]
    assert rows[0]["order"] == 0 and rows[0]["available"] is True
    assert snap["strategy_status"]["restore_status"] == "READY"
    reset_strategy_registry()


def test_restore_is_idempotent_across_reopen_and_restart(tmp_path: Path) -> None:
    reset_strategy_registry()
    repo, data_dir, strat_dir = _make_repo(tmp_path)
    payload = _chart_payload([_strat_row("obr-c1c4", "OBR C1C4")])

    svc1 = MarketStrategyService(strategy_dir=str(strat_dir))
    svc1.restore(payload, strategy_dir=str(strat_dir))
    first = hmod._market_snapshot(
        repo,
        {"symbol": "TEXRAIL", "timeframe": "30m"},
        str(strat_dir),
        data_dir=data_dir,
        strategy_service=svc1,
    )
    svc1.restore(payload, strategy_dir=str(strat_dir))
    again = hmod._market_snapshot(
        repo,
        {"symbol": "TEXRAIL", "timeframe": "30m"},
        str(strat_dir),
        data_dir=data_dir,
        strategy_service=svc1,
    )
    assert again["strategy_markers"] == first["strategy_markers"]
    assert again["strategy_rays"] == first["strategy_rays"]
    assert len(again["indicator_rows"]) == 1

    # A brand-new service (app restart) restores the same authoritative rows.
    svc2 = MarketStrategyService(strategy_dir=str(strat_dir))
    svc2.restore(payload, strategy_dir=str(strat_dir))
    reopened = hmod._market_snapshot(
        repo,
        {"symbol": "TEXRAIL", "timeframe": "30m"},
        str(strat_dir),
        data_dir=data_dir,
        strategy_service=svc2,
    )
    assert reopened["strategy_markers"] == first["strategy_markers"]
    assert reopened["strategy_rays"] == first["strategy_rays"]
    reset_strategy_registry()


def test_restore_replaces_runtime_state_instead_of_appending(tmp_path: Path) -> None:
    reset_strategy_registry()
    repo, data_dir, strat_dir = _make_repo(tmp_path)
    reg = get_strategy_registry(str(strat_dir))
    reg.create_or_update("DummyStrategy", DUMMY_STRATEGY_SOURCE, timeframe="30m")
    svc = MarketStrategyService(strategy_dir=str(strat_dir))
    svc.dispatch("indicator:add:DummyStrategy", strategy_dir=str(strat_dir))
    before = hmod._market_snapshot(
        repo,
        {"symbol": "TEXRAIL", "timeframe": "30m"},
        str(strat_dir),
        data_dir=data_dir,
        strategy_service=svc,
    )
    assert len(before["strategy_markers"]) == 1 and len(before["strategy_text"]) == 1

    svc.restore(
        _chart_payload([_strat_row("obr-c1c4", "OBR C1C4")]),
        strategy_dir=str(strat_dir),
    )
    after = hmod._market_snapshot(
        repo,
        {"symbol": "TEXRAIL", "timeframe": "30m"},
        str(strat_dir),
        data_dir=data_dir,
        strategy_service=svc,
    )
    assert svc.active_strategy_ids() == ("obr-c1c4",)
    assert [row["id"] for row in after["indicator_rows"]] == ["obr-c1c4"]
    assert after["strategy_text"] == [], "old strategy overlays are gone"
    assert all("dummy" not in marker["event_id"] for marker in after["strategy_markers"])
    reset_strategy_registry()


def test_restore_unknown_id_stays_unavailable_without_blocking_others(tmp_path: Path) -> None:
    reset_strategy_registry()
    repo, data_dir, strat_dir = _make_repo(tmp_path)
    svc = MarketStrategyService(strategy_dir=str(strat_dir))
    summary = svc.restore(
        _chart_payload(
            [
                _strat_row("ghost_9", "Ghost", order=0),
                _strat_row("obr-c1c4", "OBR C1C4", order=1),
            ]
        ),
        strategy_dir=str(strat_dir),
    )
    assert summary["restore_status"] == "UNAVAILABLE"
    assert summary["restored_count"] == 1
    assert summary["unavailable_count"] == 1

    snap = hmod._market_snapshot(
        repo,
        {"symbol": "TEXRAIL", "timeframe": "30m"},
        str(strat_dir),
        data_dir=data_dir,
        strategy_service=svc,
    )
    rows = {row["id"]: row for row in snap["indicator_rows"]}
    assert rows["ghost_9"]["available"] is False
    assert rows["ghost_9"]["visible"] is False
    assert "Unknown strategy" in rows["ghost_9"]["error"]
    assert rows["obr-c1c4"]["available"] is True
    assert snap["strategy_rays"], "one unavailable id never blocks valid strategies"
    assert snap["strategy_status"]["restore_status"] == "UNAVAILABLE"
    reset_strategy_registry()


def test_restore_invalid_parameters_fall_back_with_warning(tmp_path: Path) -> None:
    reset_strategy_registry()
    repo, data_dir, strat_dir = _make_repo(tmp_path)
    svc = MarketStrategyService(strategy_dir=str(strat_dir))
    svc.restore(
        _chart_payload([_strat_row("obr-c1c4", "OBR C1C4", parameters={"extendBars": -3})]),
        strategy_dir=str(strat_dir),
    )
    snap = hmod._market_snapshot(
        repo,
        {"symbol": "TEXRAIL", "timeframe": "30m"},
        str(strat_dir),
        data_dir=data_dir,
        strategy_service=svc,
    )
    assert snap["strategy_rays"][0]["cap"] == 5, "invalid value falls back to default"
    status = snap["strategy_status"]
    assert status["restore_status"] == "READY"
    assert "Invalid parameters" in status["last_restore_error"]
    reset_strategy_registry()


def test_restore_hidden_row_stays_hidden(tmp_path: Path) -> None:
    reset_strategy_registry()
    repo, data_dir, strat_dir = _make_repo(tmp_path)
    svc = MarketStrategyService(strategy_dir=str(strat_dir))
    svc.restore(
        _chart_payload([_strat_row("obr-c1c4", "OBR C1C4", visible=False)]),
        strategy_dir=str(strat_dir),
    )
    snap = hmod._market_snapshot(
        repo,
        {"symbol": "TEXRAIL", "timeframe": "30m"},
        str(strat_dir),
        data_dir=data_dir,
        strategy_service=svc,
    )
    assert snap["indicators"] == {"OBR C1C4": False}
    assert snap["strategy_markers"] == [] and snap["strategy_rays"] == []
    assert snap["indicator_rows"][0]["visible"] is False
    assert snap["strategy_status"]["restore_status"] == "READY"
    reset_strategy_registry()


def test_restore_empty_payload_clears_previous_state(tmp_path: Path) -> None:
    reset_strategy_registry()
    repo, data_dir, strat_dir = _make_repo(tmp_path)
    svc = MarketStrategyService(strategy_dir=str(strat_dir))
    svc.dispatch("indicator:add:OBR C1C4", strategy_dir=str(strat_dir))
    svc.restore(_chart_payload([]), strategy_dir=str(strat_dir))
    snap = hmod._market_snapshot(
        repo,
        {"symbol": "TEXRAIL", "timeframe": "30m"},
        str(strat_dir),
        data_dir=data_dir,
        strategy_service=svc,
    )
    assert svc.active_strategy_ids() == ()
    assert snap["indicator_rows"] == []
    assert snap["strategy_markers"] == [] and snap["strategy_rays"] == []
    assert snap["strategy_status"]["runtime_status"] == STRATEGY_NOT_SELECTED
    assert snap["strategy_status"]["restore_status"] == "READY"
    reset_strategy_registry()


def test_restore_settings_quarantine_surfaces_restore_error(tmp_path: Path) -> None:
    reset_strategy_registry()
    repo, data_dir, strat_dir = _make_repo(tmp_path)
    svc = MarketStrategyService(strategy_dir=str(strat_dir))
    svc.restore(
        {"schema_version": 1, "indicators": [], "restore_error": "corrupt settings quarantined"},
        strategy_dir=str(strat_dir),
    )
    snap = hmod._market_snapshot(
        repo,
        {"symbol": "TEXRAIL", "timeframe": "30m"},
        str(strat_dir),
        data_dir=data_dir,
        strategy_service=svc,
    )
    status = snap["strategy_status"]
    assert status["restore_status"] == "RESTORE_ERROR"
    assert "quarantined" in status["last_restore_error"]
    # Corrupt-settings recovery still seeds the documented default Volume.
    assert any(
        row.get("id") == "volume" and row.get("visible") is True
        for row in snap.get("indicator_rows", [])
    )
    reset_strategy_registry()


def test_unchanged_overlay_reports_plots_unchanged_with_stable_revision(tmp_path: Path) -> None:
    svc, spy, _reg = _spy_service(str(tmp_path), ("DummyStrategy", DUMMY_STRATEGY_SOURCE))
    svc.dispatch("indicator:add:DummyStrategy")
    bars = _make_30m_bars(days=1)
    first = svc.build_overlay(symbol="TEXRAIL", timeframe="30m", bars=bars)
    assert spy.calls == 1
    assert first["plots_unchanged"] is False
    revision = first["plot_revision"]

    second = svc.build_overlay(symbol="TEXRAIL", timeframe="30m", bars=bars)
    assert spy.calls == 1, "unchanged snapshot never reruns strategy logic"
    assert second["plots_unchanged"] is True
    assert second["plot_revision"] == revision
    assert second["strategy_markers"] == first["strategy_markers"]
    assert second["removed_indicators"] == []
    reset_strategy_registry()


def test_viewport_change_recompiles_without_rerunning_logic(tmp_path: Path) -> None:
    svc, spy, _reg = _spy_service(str(tmp_path), ("DummyStrategy", DUMMY_STRATEGY_SOURCE))
    svc.dispatch("indicator:add:DummyStrategy")
    bars = _make_30m_bars(days=1)
    full = svc.build_overlay(symbol="TEXRAIL", timeframe="30m", bars=bars)
    assert len(full["strategy_markers"]) == 1
    revision = full["plot_revision"]

    offscreen = svc.build_overlay(
        symbol="TEXRAIL",
        timeframe="30m",
        bars=bars,
        visible_start=0,
        visible_end=1,
    )
    assert spy.calls == 1, "viewport-only change never reruns logic"
    assert offscreen["strategy_markers"] == []
    assert offscreen["plot_revision"] != revision

    restored = svc.build_overlay(symbol="TEXRAIL", timeframe="30m", bars=bars)
    assert spy.calls == 1
    assert restored["strategy_markers"] == full["strategy_markers"]
    reset_strategy_registry()


def test_appended_candle_reaches_runtime_incrementally(tmp_path: Path) -> None:
    svc, spy, _reg = _spy_service(str(tmp_path), ("CountingStrategy", COUNTING_STRATEGY_SOURCE))
    svc.dispatch("indicator:add:CountingStrategy")
    bars = _make_30m_bars(days=1)
    first = svc.build_overlay(symbol="TEXRAIL", timeframe="30m", bars=bars[:-1])
    texts = [m["text"] for m in first["strategy_markers"]]
    assert len(texts) == len(bars) - 1
    assert spy.calls == 1

    second = svc.build_overlay(symbol="TEXRAIL", timeframe="30m", bars=bars)
    assert spy.calls == 2, "appended candle invalidates the overlay cache"
    new_texts = [m["text"] for m in second["strategy_markers"]]
    assert new_texts[: len(texts)] == texts, "consumed history never replays"
    assert len(new_texts) == len(bars)
    assert len({m["event_id"] for m in second["strategy_markers"]}) == len(bars)
    reset_strategy_registry()


def test_parameter_change_invalidates_overlay_cache(tmp_path: Path) -> None:
    reset_strategy_registry()
    reg = get_strategy_registry(str(tmp_path))
    spy = _SpyRuntime(MarketStrategyRuntime(registry=reg))
    svc = MarketStrategyService(registry=reg, runtime=spy)
    svc.dispatch("indicator:add:OBR C1C4")
    bars = _make_30m_bars(days=1)
    default = svc.build_overlay(symbol="TEXRAIL", timeframe="30m", bars=bars)
    assert default["strategy_rays"][0]["cap"] == 5
    assert spy.calls == 1
    revision = default["plot_revision"]

    svc.dispatch('indicator:params:OBR C1C4:{"extendBars": 9}')
    changed = svc.build_overlay(symbol="TEXRAIL", timeframe="30m", bars=bars)
    assert spy.calls == 2
    assert changed["strategy_rays"][0]["cap"] == 9
    assert changed["plot_revision"] != revision
    assert changed["plots_unchanged"] is False

    repeated = svc.build_overlay(symbol="TEXRAIL", timeframe="30m", bars=bars)
    assert spy.calls == 2
    assert repeated["plots_unchanged"] is True
    reset_strategy_registry()


def test_symbol_switch_keeps_configuration_and_returns_plots(tmp_path: Path) -> None:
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
    assert tex["strategy_rays"]

    infy = hmod._market_snapshot(
        repo,
        {"symbol": "INFY", "timeframe": "30m"},
        str(strat_dir),
        data_dir=data_dir,
        strategy_service=svc,
    )
    assert svc.active_strategy_ids() == ("obr-c1c4",), "switch never drops configuration"
    assert [row["id"] for row in infy["indicator_rows"]] == ["obr-c1c4"]

    back = hmod._market_snapshot(
        repo,
        {"symbol": "TEXRAIL", "timeframe": "30m"},
        str(strat_dir),
        data_dir=data_dir,
        strategy_service=svc,
    )
    assert back["strategy_rays"], "returning to the symbol restores its own plots"
    assert all("INFY" not in marker["event_id"] for marker in back["strategy_markers"])
    reset_strategy_registry()


def test_restore_one_failure_does_not_stop_other_strategies(tmp_path: Path) -> None:
    reset_strategy_registry()
    repo, data_dir, strat_dir = _make_repo(tmp_path)
    reg = get_strategy_registry(str(strat_dir))
    reg.create_or_update("RaisingStrategy", RAISING_STRATEGY_SOURCE, timeframe="30m")
    svc = MarketStrategyService(strategy_dir=str(strat_dir))
    summary = svc.restore(
        _chart_payload(
            [
                _strat_row("obr-c1c4", "OBR C1C4", order=0),
                _strat_row("raising-strategy", "RaisingStrategy", order=1),
            ]
        ),
        strategy_dir=str(strat_dir),
    )
    assert summary["restored_count"] == 2
    snap = hmod._market_snapshot(
        repo,
        {"symbol": "TEXRAIL", "timeframe": "30m"},
        str(strat_dir),
        data_dir=data_dir,
        strategy_service=svc,
    )
    assert snap["strategy_rays"], "the healthy strategy still renders"
    status = snap["strategy_status"]
    assert status["runtime_status"] == STRATEGY_ERROR
    assert "boom inside bar logic" in status["last_error"]
    reset_strategy_registry()


def test_restore_dummy_renders_all_kinds(tmp_path: Path) -> None:
    svc, _spy, _reg = _spy_service(str(tmp_path), ("DummyStrategy", DUMMY_STRATEGY_SOURCE))
    svc.restore(
        _chart_payload([_strat_row("dummy-strategy", "DummyStrategy")]),
        strategy_dir=str(tmp_path),
    )
    bars = _make_30m_bars(days=1)
    overlay = svc.build_overlay(
        symbol="TEXRAIL", timeframe="30m", bars=bars, strategy_dir=str(tmp_path)
    )
    assert len(overlay["strategy_markers"]) == 1
    assert len(overlay["strategy_rays"]) == 1
    assert len(overlay["strategy_lines"]) == 1
    assert len(overlay["strategy_text"]) == 1
    reset_strategy_registry()


def test_restore_matches_manual_add_for_obr(tmp_path: Path) -> None:
    reset_strategy_registry()
    bars = _make_30m_bars(days=1)
    manual = MarketStrategyService(strategy_dir=str(tmp_path))
    manual.dispatch("indicator:add:OBR C1C4", strategy_dir=str(tmp_path))
    restored = MarketStrategyService(strategy_dir=str(tmp_path))
    restored.restore(
        _chart_payload([_strat_row("obr-c1c4", "OBR C1C4")]),
        strategy_dir=str(tmp_path),
    )
    left = manual.build_overlay(symbol="TEXRAIL", timeframe="30m", bars=bars)
    right = restored.build_overlay(symbol="TEXRAIL", timeframe="30m", bars=bars)
    assert right["strategy_markers"] == left["strategy_markers"]
    assert right["strategy_rays"] == left["strategy_rays"]
    assert (
        right["strategy_status"]["events_generated"] == left["strategy_status"]["events_generated"]
    )
    reset_strategy_registry()


def test_15m_obr_unsupported_isolated_to_indicator_row_and_keeps_bars(tmp_path: Path) -> None:
    reset_strategy_registry()
    repo, data_dir, strat_dir = _make_repo(tmp_path)
    svc = MarketStrategyService(strategy_dir=str(strat_dir))
    svc.dispatch("indicator:add:OBR C1C4", strategy_dir=str(strat_dir))

    snap15 = hmod._market_snapshot(
        repo,
        {"symbol": "TEXRAIL", "timeframe": "15m", "include_strategy": True},
        str(strat_dir),
        data_dir=data_dir,
        strategy_service=svc,
    )
    assert len(snap15["bars"]) > 0, "15m candles must never be blanked when OBR is unsupported"
    assert snap15["strategy_status"]["runtime_status"] == TIMEFRAME_UNSUPPORTED
    obr_row = next(r for r in snap15["indicator_rows"] if "OBR" in r["name"])
    assert obr_row["error"], "indicator row must carry timeframe-unsupported message"
    reset_strategy_registry()


def test_builtin_volume_indicator_lifecycle_and_no_duplicates(tmp_path: Path) -> None:
    reset_strategy_registry()
    repo, data_dir, strat_dir = _make_repo(tmp_path)
    svc = MarketStrategyService(strategy_dir=str(strat_dir))

    ok, msg = svc.dispatch("indicator:add:Volume", strategy_dir=str(strat_dir))
    assert ok, msg
    assert svc.active_indicator_ids() == ("volume",)
    assert svc.active_strategy_ids() == ()

    # Re-adding via alias must never duplicate
    ok2, _ = svc.dispatch("indicator:add:Vol", strategy_dir=str(strat_dir))
    assert ok2
    assert svc.active_indicator_ids() == ("volume",)

    # Lightweight metadata & full snapshot keep strategy banner hidden cleanly
    meta = svc.lightweight_metadata(symbol="TEXRAIL", timeframe="15m", strategy_dir=str(strat_dir))
    assert meta["indicators"] == {"Vol": True}
    assert meta["strategy_status"]["visible"] is False
    assert meta["strategy_status"]["runtime_status"] == STRATEGY_NOT_SELECTED

    snap = hmod._market_snapshot(
        repo,
        {"symbol": "TEXRAIL", "timeframe": "30m", "include_strategy": True},
        str(strat_dir),
        data_dir=data_dir,
        strategy_service=svc,
    )
    assert snap["indicators"] == {"Vol": True}
    assert snap["strategy_status"]["visible"] is False
    param_keys = {r["key"]: r["value"] for r in snap["indicator_params"]["Vol"]}
    assert param_keys == {"pane_height": 92.0, "ma_length": 0.0, "bar_opacity": 85.0}

    # Hide, show, edit params, and validate range enforcement
    assert svc.dispatch("indicator:hide:Vol", strategy_dir=str(strat_dir))[0]
    assert not svc.is_visible("Volume")
    assert svc.dispatch("indicator:show:Vol", strategy_dir=str(strat_dir))[0]
    assert svc.is_visible("Vol")
    ok_p, _ = svc.dispatch(
        'indicator:params:Vol:{"pane_height": 136, "ma_length": 20, "bar_opacity": 70}',
        strategy_dir=str(strat_dir),
    )
    assert ok_p
    bad_p, _ = svc.dispatch(
        'indicator:params:Vol:{"pane_height": 10}',
        strategy_dir=str(strat_dir),
    )
    assert not bad_p

    # Coexist cleanly with OBR C1C4 and restore without UNAVAILABLE
    restored = MarketStrategyService(strategy_dir=str(strat_dir))
    summary = restored.restore(
        _chart_payload(
            [
                {
                    "id": "volume",
                    "name": "Vol",
                    "visible": True,
                    "order": 0,
                    "parameters": {"pane_height": 136.0, "ma_length": 20.0, "bar_opacity": 70.0},
                },
                _strat_row("obr-c1c4", "OBR C1C4", order=1),
            ]
        ),
        strategy_dir=str(strat_dir),
    )
    assert summary["unavailable_count"] == 0
    assert restored.active_indicator_ids() == ("volume", "obr-c1c4")
    assert restored.active_strategy_ids() == ("obr-c1c4",)

    assert restored.dispatch("indicator:remove:Volume", strategy_dir=str(strat_dir))[0]
    assert restored.active_indicator_ids() == ("obr-c1c4",)
    reset_strategy_registry()


def test_fast_startup_snapshot_applies_restore_when_include_strategy_false(tmp_path: Path) -> None:
    reset_strategy_registry()
    repo, data_dir, strat_dir = _make_repo(tmp_path)
    svc = MarketStrategyService(strategy_dir=str(strat_dir))
    snap = hmod._market_snapshot(
        repo,
        {
            "symbol": "TEXRAIL",
            "timeframe": "30m",
            "include_strategy": False,
            "fast_switch": True,
            "restore": _chart_payload(
                [
                    {
                        "id": "volume",
                        "name": "Vol",
                        "visible": True,
                        "order": 0,
                        "parameters": {"pane_height": 112.0, "ma_length": 14.0},
                    },
                    _strat_row("obr-c1c4", "OBR C1C4", order=1),
                ]
            ),
        },
        str(strat_dir),
        data_dir=data_dir,
        strategy_service=svc,
    )
    row_names = [row["name"] for row in snap["indicator_rows"]]
    assert row_names == ["Vol", "OBR C1C4"]
    assert snap["indicators"] == {"Vol": True, "OBR C1C4": True}
    vol_params = {r["key"]: r["value"] for r in snap["indicator_params"]["Vol"]}
    assert vol_params["pane_height"] == 112.0
    assert vol_params["ma_length"] == 14.0
    reset_strategy_registry()
