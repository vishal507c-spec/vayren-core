"""Backtest orchestration tests (synthetic SQLite store, real kernels)."""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

import pytest  # noqa: E402

from app.services.backtest_service import (  # noqa: E402
    BacktestError,
    describe_strategy,
    run_backtest,
)


def _write_trend_db(path: Path, days: int = 60) -> None:
    """30m NSE-session bars with a guaranteed original-rule SELL setup/day.

    C1 (09:15) and C4 (10:45) ranges exceed 0.35%/0.45% of the previous
    close; the 10:15 candle is the reference; 10:45 breaks ref_low without
    breaking ref_high (DOWN break -> pending SLM SELL @ break low, fills on
    a LATER bar); 11:15 reaches the trigger below ref_high (fill); 11:45
    re-touches ref_high (SL exit). This matches VAYREN OS v5.3.0 SELL-only OBR.
    """
    con = sqlite3.connect(str(path))
    con.execute(
        "CREATE TABLE ohlcv(candle_time TEXT PRIMARY KEY, open REAL NOT NULL,"
        " high REAL NOT NULL, low REAL NOT NULL, close REAL NOT NULL,"
        " volume INTEGER NOT NULL)"
    )
    from datetime import date, timedelta

    slots = [
        "09:15",
        "09:45",
        "10:15",
        "10:45",
        "11:15",
        "11:45",
        "12:15",
        "12:45",
        "13:15",
        "13:45",
        "14:15",
        "14:45",
        "15:15",
    ]
    rows = []
    for day in range(days):
        day_label = (date(2026, 1, 1) + timedelta(days=day)).strftime("%Y-%m-%d")
        base = 100.0 + day * 0.1
        for hm in slots:
            if hm == "09:15":
                o, h, lo, c = base, base + 1.0, base - 1.0, base
            elif hm == "09:45":
                o, h, lo, c = base, base + 0.5, base - 0.5, base
            elif hm == "10:15":
                o, h, lo, c = base, base + 0.8, base - 0.8, base
            elif hm == "10:45":
                o, h, lo, c = base, base + 0.6, base - 1.5, base - 1.0
            elif hm == "11:15":
                # Fills pending SLM (low <= trigger base-1.5), high stays below refHigh.
                o, h, lo, c = base - 1.0, base + 0.7, base - 1.6, base - 1.55
            elif hm == "11:45":
                # SL exit: high re-touches refHigh (base+0.8) after the fill.
                o, h, lo, c = base - 1.55, base + 0.9, base - 1.4, base + 0.85
            else:
                o, h, lo, c = base, base + 0.2, base - 0.2, base
            rows.append((f"{day_label} {hm}:00", o, h, lo, c, 5000))
    con.executemany(
        "INSERT INTO ohlcv(candle_time, open, high, low, close, volume) VALUES (?, ?, ?, ?, ?, ?)",
        rows,
    )
    con.commit()
    con.close()


@pytest.fixture()
def store(tmp_path: Path) -> Path:
    _write_trend_db(tmp_path / "TREND.db")
    return tmp_path


def test_builtin_strategy_runs_on_real_bars(store: Path, tmp_path: Path) -> None:
    results = run_backtest(
        "OBR C1C4",
        ["TREND"],
        "30m",
        None,
        None,
        1000000.0,
        "sell",
        store,
        tmp_path,
    )
    metrics = results["metrics"]
    assert metrics["total_trades"] > 0
    assert metrics["winning_trades"] + metrics["losing_trades"] == metrics["total_trades"]
    assert len(results["trades"]) == metrics["total_trades"]
    assert len(results["equity_curve"]) == metrics["total_trades"] + 1
    assert results["ranking"][0]["symbol"] == "TREND"
    first = results["trades"][0]
    assert first["side"] == "SHORT"  # original v5.3.0 is SELL-only
    assert first["exit_time"] >= first["entry_time"]


def test_obr_c1c4_runs_again_on_real_bars(store: Path, tmp_path: Path) -> None:
    results = run_backtest(
        "OBR C1C4", ["TREND"], "30m", None, None, 1000000.0, "sell", store, tmp_path
    )
    assert results["metrics"]["total_trades"] >= 0
    assert results["ranking"][0]["symbol"] == "TREND"


def test_sell_mode_shorts(store: Path, tmp_path: Path) -> None:
    results = run_backtest(
        "OBR C1C4", ["TREND"], "30m", None, None, 1000000.0, "sell", store, tmp_path
    )
    assert results["metrics"]["total_trades"] > 0
    assert all(t["side"] == "SHORT" for t in results["trades"])


def test_insufficient_data_fails_closed(tmp_path: Path) -> None:
    con = sqlite3.connect(str(tmp_path / "TINY.db"))
    con.execute(
        "CREATE TABLE ohlcv(candle_time TEXT PRIMARY KEY, open REAL NOT NULL,"
        " high REAL NOT NULL, low REAL NOT NULL, close REAL NOT NULL,"
        " volume INTEGER NOT NULL)"
    )
    con.execute("INSERT INTO ohlcv VALUES ('2026-01-05 09:30:00', 1, 2, 0.5, 1.5, 10)")
    con.commit()
    con.close()
    with pytest.raises(BacktestError, match="Insufficient data"):
        run_backtest(
            "OBR C1C4",
            ["TINY"],
            "15m",
            None,
            None,
            1000000.0,
            "buy",
            tmp_path,
            tmp_path,
        )


def test_unknown_strategy_and_bad_inputs_fail_actionably(store: Path, tmp_path: Path) -> None:
    with pytest.raises(BacktestError, match="Unknown strategy"):
        run_backtest("Nope", ["TREND"], "15m", None, None, 1000000.0, "buy", store, tmp_path)
    with pytest.raises(BacktestError, match="No universe"):
        run_backtest("OBR C1C4", [], "15m", None, None, 1000000.0, "buy", store, tmp_path)
    with pytest.raises(BacktestError, match="capital must be positive"):
        run_backtest("OBR C1C4", ["TREND"], "15m", None, None, 0.0, "buy", store, tmp_path)
    with pytest.raises(BacktestError, match="after end date"):
        run_backtest(
            "OBR C1C4",
            ["TREND"],
            "15m",
            "2026-02-01",
            "2026-01-01",
            1000000.0,
            "buy",
            store,
            tmp_path,
        )


def test_describe_strategy_reports_params(tmp_path: Path) -> None:
    detail = describe_strategy("OBR C1C4", tmp_path)
    assert detail["kind"] == "obr_c1c4"
    assert {p["key"] for p in detail["params"]} == {
        "refIndex",
        "c1ThresholdPct",
        "c4ThresholdPct",
        "exitHour",
        "exitMinute",
        "buySlippagePct",
        "sellSlippagePct",
        "slSlippagePct",
        "commissionPct",
        "extendBars",
    }
    assert "OBREngine" in detail["code"]


def _run(store: Path, tmp_path: Path, **overrides):
    args = {
        "strategy_name": "OBR C1C4",
        "symbols": ["TREND"],
        "timeframe": "30m",
        "start": None,
        "end": None,
        "capital": 1000000.0,
        "mode": "sell",
        "data_dir": store,
        "strategy_dir": tmp_path,
    }
    args.update(overrides)
    return run_backtest(**args)


def _shared_lab_universe(store: Path) -> None:
    """Seed the shared Lab Universe with the test symbol (no production fallback)."""
    from strategy.instrument_registry import reset_instrument_registry
    from strategy.research_universe import ResearchUniverseStore

    reset_instrument_registry(seed=("NSE:TREND",))
    ResearchUniverseStore(store).commit(
        member_ids=("NSE:EQUITY:TREND",),
        members=("NSE:TREND",),
        selected_ids=("NSE:EQUITY:TREND",),
        selected=("NSE:TREND",),
        expected_revision=0,
        source="test",
    )


def test_cost_none_keeps_default_commission(store: Path, tmp_path: Path) -> None:
    defaulted = _run(store, tmp_path)
    explicit = _run(store, tmp_path, cost_pct=0.03)
    assert defaulted["metrics"]["total_trades"] > 0
    assert explicit["metrics"] == defaulted["metrics"]
    assert [t["pnl"] for t in explicit["trades"]] == [t["pnl"] for t in defaulted["trades"]]


def test_higher_cost_reduces_net_profit(store: Path, tmp_path: Path) -> None:
    cheap = _run(store, tmp_path, cost_pct=0.0)
    pricey = _run(store, tmp_path, cost_pct=0.50)
    assert cheap["metrics"]["total_trades"] > 0
    assert pricey["metrics"]["total_trades"] == cheap["metrics"]["total_trades"]
    assert pricey["metrics"]["net_profit"] < cheap["metrics"]["net_profit"]


def test_negative_cost_fails_closed(store: Path, tmp_path: Path) -> None:
    with pytest.raises(BacktestError, match="non-negative"):
        _run(store, tmp_path, cost_pct=-0.05)


def test_lab_run_applies_full_command_config(store: Path, tmp_path: Path) -> None:
    """End-to-end proof (backend side): the run command's universe, dates and
    capital reach the engine and echo back in the workspace config.
    """
    sys.path.insert(0, str(ROOT / "src"))
    from app.headless import _lab_run
    from app.services.market_data_service import MarketDataService

    _shared_lab_universe(store)
    repository = MarketDataService(store)
    symbols = repository.list_symbols()
    assert "TREND" in symbols
    first, last = repository.date_range("TREND")
    command = {
        "strategy": "OBR C1C4",
        "symbols": ["TREND"],
        "timeframe": "30m",
        "start": first,
        "end": last,
        "capital": 500000.0,
        "mode": "sell",
    }
    workspace = _lab_run(str(tmp_path), str(store), command, repository)
    assert workspace["run"] == "complete"
    assert workspace["config"]["universe"] == "TREND"
    assert workspace["config"]["timeframe"] == "30m"
    assert workspace["config"]["dates"] == f"{first} → {last}"
    assert workspace["config"]["capital"] == "₹500,000"
    assert workspace["results"]["metrics"]["total_trades"] > 0
    # Stale-config guard: empty universe fails actionably, never silently.
    bad = dict(command, symbols=[])
    failed = _lab_run(str(tmp_path), str(store), bad, repository)
    assert failed["run"] == "failed"
    assert "No universe" in failed["cfg_edit"]["config_error"]


def test_lab_run_defaults_capital_to_ten_thousand(store: Path, tmp_path: Path) -> None:
    """An omitted capital lands on the ₹10,000 default; an unparseable or
    non-positive capital fails actionably instead of silently defaulting.
    """
    sys.path.insert(0, str(ROOT / "src"))
    from app.headless import _lab_run
    from app.services.market_data_service import MarketDataService

    _shared_lab_universe(store)
    repository = MarketDataService(store)
    first, last = repository.date_range("TREND")
    command = {
        "strategy": "OBR C1C4",
        "symbols": ["TREND"],
        "timeframe": "15m",
        "start": first,
        "end": last,
        "mode": "buy",
    }
    default_run = _lab_run(str(tmp_path), str(store), dict(command), repository)
    assert default_run["config"]["capital"] == "₹10,000"
    assert default_run["cfg_edit"]["capital"] == 10000.0
    junk_run = _lab_run(
        str(tmp_path), str(store), dict(command, capital="not-a-number"), repository
    )
    assert junk_run["run"] == "failed"
    assert "capital" in junk_run["cfg_edit"]["config_error"].lower()
    zero_run = _lab_run(str(tmp_path), str(store), dict(command, capital=0), repository)
    assert zero_run["run"] == "failed"
    assert "capital" in zero_run["cfg_edit"]["config_error"].lower()


def test_run_backtest_parameters_override_and_validation(store: Path, tmp_path: Path) -> None:
    """Param Socket: validated overrides reach the engine; bad values fail closed."""
    overridden = _run(store, tmp_path, parameters={"commissionPct": 0.1})
    assert overridden["metrics"]["total_trades"] > 0
    # refIndex override reaches the engine: on this fixture ref=2 changes the
    # reference candle and every setup invalidates (0 trades, still a result).
    ref_changed = _run(store, tmp_path, parameters={"refIndex": 2})
    assert ref_changed["metrics"]["total_trades"] == 0
    with pytest.raises(BacktestError, match="Invalid parameters"):
        _run(store, tmp_path, parameters={"no_such_param": 1})
    with pytest.raises(BacktestError, match="Invalid parameters"):
        _run(store, tmp_path, parameters={"refIndex": 99})  # above spec maximum
    with pytest.raises(BacktestError, match="Invalid parameters"):
        _run(store, tmp_path, parameters={"refIndex": "three"})


def test_lab_run_echoes_carried_params_and_always_sends_code(store: Path, tmp_path: Path) -> None:
    """Socket lock: workspace echoes carried timeframe/params and always
    carries the selected strategy's code (no dedup omission)."""
    sys.path.insert(0, str(ROOT / "src"))
    from app.headless import _lab_run
    from app.services.market_data_service import MarketDataService

    _shared_lab_universe(store)
    repository = MarketDataService(store)
    command = {
        "strategy": "OBR C1C4",
        "symbols": ["TREND"],
        "timeframe": "30m",
        "start": "2026-01-01",
        "end": "2026-02-28",
        "capital": 500000.0,
        "mode": "sell",
        "parameters": {"refIndex": 4},
    }
    workspace = _lab_run(str(tmp_path), str(store), command, repository)
    assert workspace["run"] == "complete"
    assert workspace["cfg_edit"]["timeframe"] == "30m"
    assert workspace.get("code"), "code must always ship for the selected strategy"
    echoed = {str(p.get("key")): str(p.get("value")) for p in workspace.get("params", [])}
    assert echoed.get("refIndex") in ("4", "4.0")
    # Spec bounds ride along for the Slint socket box.
    ref_row = next(p for p in workspace["params"] if p.get("key") == "refIndex")
    assert ref_row.get("minimum") == 1 and ref_row.get("maximum") == 10


def test_process_pool_matches_sequential_1_to_1(tmp_path: Path) -> None:
    """Parallel (process-pool) execution must reproduce the sequential run:
    identical trades/times/reasons, PnL/quantity equal within float rescaling
    tolerance (workers run at base capital; caller re-scales by equity)."""
    store = tmp_path / "multi"
    store.mkdir()
    for name in ("AAA", "BBB", "TREND"):
        _write_trend_db(store / f"{name}.db", days=30)
    symbols = ["AAA", "BBB", "TREND"]

    sequential = _run(store, tmp_path, symbols=symbols, exec_workers=1)
    parallel = _run(store, tmp_path, symbols=symbols, exec_workers=3)

    assert parallel["metrics"]["total_trades"] == sequential["metrics"]["total_trades"] > 0
    assert parallel["metrics"]["net_profit"] == pytest.approx(
        sequential["metrics"]["net_profit"], rel=1e-9, abs=1e-6
    )
    assert [r["symbol"] for r in parallel["ranking"]] == [
        r["symbol"] for r in sequential["ranking"]
    ]
    assert len(parallel["trades"]) == len(sequential["trades"])
    exact_fields = ("symbol", "side", "entry_time", "exit_time", "bars", "reason", "winning")
    for got, want in zip(parallel["trades"], sequential["trades"], strict=True):
        for field in exact_fields:
            assert got[field] == want[field], field
        assert got["entry_px"] == pytest.approx(want["entry_px"], rel=1e-12)
        assert got["exit_px"] == pytest.approx(want["exit_px"], rel=1e-12)
        assert got["pnl"] == pytest.approx(want["pnl"], rel=1e-9, abs=1e-6)
        assert got["r_multiple"] == pytest.approx(want["r_multiple"], rel=1e-9, abs=1e-9)


def test_windows_auto_exec_workers_stays_sequential(monkeypatch) -> None:
    from app.services import backtest_service as bs

    monkeypatch.setattr(bs.sys, "platform", "win32")
    assert bs._resolve_exec_workers(None, 22, None) == 1
    assert bs._resolve_exec_workers(3, 22, None) == 3
