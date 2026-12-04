"""Market snapshot bridge tests: the strategy names the chart popup lists."""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

import pytest  # noqa: E402

from app.headless import (  # noqa: E402
    _bars_revision,
    _empty_market_snapshot,
    _market_snapshot,
    _strategy_names,
    _viewport_update,
)
from app.services.market_data_service import MarketDataService  # noqa: E402


def _write_db(path: Path) -> None:
    con = sqlite3.connect(str(path))
    con.execute(
        "CREATE TABLE ohlcv(candle_time TEXT PRIMARY KEY, open REAL,"
        " high REAL, low REAL, close REAL, volume INTEGER)"
    )
    con.execute("CREATE TABLE non_trading(date_str TEXT, interval TEXT)")
    con.execute("CREATE TABLE history_boundaries(boundary_type TEXT)")
    con.execute(
        "INSERT INTO ohlcv(candle_time, open, high, low, close, volume)"
        " VALUES ('2026-01-05 09:15:00', 9.0, 11.0, 8.0, 10.0, 500),"
        " ('2026-01-05 09:30:00', 10.0, 12.0, 9.0, 11.0, 600)"
    )
    con.commit()
    con.close()


@pytest.fixture()
def store(tmp_path: Path) -> Path:
    _write_db(tmp_path / "AAA.db")
    return tmp_path


@pytest.fixture()
def library(tmp_path: Path) -> Path:
    strategy_dir = tmp_path / "strategies"
    strategy_dir.mkdir()
    (strategy_dir / "OBR.py").write_text("# opening breakout\n", encoding="utf-8")
    return strategy_dir


def test_strategy_names_match_the_lab_library(library: Path) -> None:
    names = _strategy_names(str(library))
    assert "OBR" in names


def test_strategy_names_are_honest_empty_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A broken strategy backend never raises into the snapshot and never
    # invents names: the popup shows no STRATEGIES section instead.
    def _boom(_strategy_dir: str) -> list[dict]:
        raise RuntimeError("lab backend unavailable")

    monkeypatch.setattr("app.headless._lab_library_rows", _boom)
    assert _strategy_names(str(tmp_path)) == []


def test_market_snapshot_carries_the_strategy_names(store: Path, library: Path) -> None:
    service = MarketDataService(store)
    snapshot = _market_snapshot(service, {}, str(library))
    assert snapshot["selected_symbol"] == "AAA"
    assert snapshot["bars"]
    assert "OBR" in snapshot["strategies"]


def test_every_market_snapshot_path_reports_the_strategies(store: Path, library: Path) -> None:
    service = MarketDataService(store)
    # Unknown symbol, unsupported timeframe and no repository at all each
    # keep the key present, so the popup's STRATEGIES section never silently
    # disappears with the bars.
    for snapshot in (
        _market_snapshot(service, {"symbol": "ZZZ"}, str(library)),
        _market_snapshot(service, {"timeframe": "9x"}, str(library)),
        _market_snapshot(None, {}, str(library)),
    ):
        assert "OBR" in snapshot["strategies"]
    assert _empty_market_snapshot("No symbols discovered", ["OBR"])["strategies"] == ["OBR"]
    assert _empty_market_snapshot()["strategies"] == []


def test_market_snapshot_carries_trend_and_strategy_stocks_readonly(
    store: Path, library: Path
) -> None:
    service = MarketDataService(store)
    snapshot = _market_snapshot(service, {}, str(library))
    assert snapshot["symbols"][0]["trend"] == [10.0, 11.0]
    by_name = {row["name"]: row["symbols"] for row in snapshot["strategy_stocks"]}
    assert "OBR C1C4" in by_name
    assert "KAYNES" in by_name["OBR C1C4"]
    assert not (store / "live" / "strategy_universes.json").exists()


def test_bars_revision_tracks_real_candle_changes() -> None:
    from market import Bar

    one = Bar("AAA", 9.0, 11.0, 8.0, 10.0, 500, "2026-01-05T09:15:00", "15m")
    same = Bar("AAA", 9.0, 11.0, 8.0, 10.0, 500, "2026-01-05T09:15:00", "15m")
    changed = Bar("AAA", 9.0, 11.0, 8.0, 10.5, 500, "2026-01-05T09:15:00", "15m")
    appended = Bar("AAA", 10.0, 12.0, 9.0, 11.0, 600, "2026-01-05T09:30:00", "15m")
    assert _bars_revision((one,)) == _bars_revision((same,))
    assert _bars_revision((one,)) != _bars_revision((changed,))
    assert _bars_revision((one,)) != _bars_revision((one, appended))


def test_viewport_update_uses_cached_context_without_reloading_history(
    store: Path, library: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = MarketDataService(store)
    full = _market_snapshot(service, {"symbol": "AAA", "timeframe": "15m"}, str(library))

    def _must_not_reload(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("viewport update must not re-read the full bar history")

    monkeypatch.setattr(service, "get_bars", _must_not_reload)
    light = _viewport_update(
        service,
        {
            "symbol": "AAA",
            "timeframe": "15m",
            "generation": 2,
            "visible_start": 0,
            "visible_end": 2,
        },
        str(library),
    )
    assert light["bars_revision"] == full["bars_revision"]
    assert light["status"] == "ready"


def test_viewport_update_is_light_but_carries_matching_context(store: Path, library: Path) -> None:
    service = MarketDataService(store)
    full = _market_snapshot(service, {"symbol": "AAA", "timeframe": "15m"}, str(library))
    light = _viewport_update(
        service,
        {
            "symbol": "AAA",
            "timeframe": "15m",
            "generation": 9,
            "visible_start": 0,
            "visible_end": 2,
        },
        str(library),
    )
    assert "bars" not in light
    assert "download" not in light
    assert "symbols" not in light
    assert light["status"] == "ready"
    assert light["symbol"] == "AAA"
    assert light["timeframe"] == "15m"
    assert light["generation"] == 9
    assert light["visible_start"] == 0
    assert light["visible_end"] == 2
    assert light["bars_revision"] == full["bars_revision"]
    assert full["bars_revision"]
