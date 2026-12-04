"""End-to-end: one shared Lab Universe, independent from LIVE deployment config.

The Lab owns the research Universe; LIVE keeps its own persisted deployment
subscription. This test proves a Lab save never silently rewrites the LIVE
watchlist, while every Lab strategy still sees the same available list and the
same selected subset.

Nothing here starts, stops, or places a trade.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

import pytest  # noqa: E402

from app.services.lab_universe_service import (  # noqa: E402
    SAVE_REFUSED,
    SAVE_SAVED,
    LabUniverseService,
)
from app.services.live_trading_service import LiveTradingService  # noqa: E402
from strategy.instrument_master import MIN_PLAUSIBLE_EQUITIES, refresh_catalog  # noqa: E402
from strategy.instrument_registry import reset_instrument_registry  # noqa: E402


@pytest.fixture(autouse=True)
def _isolated_registry():
    reset_instrument_registry()
    yield
    reset_instrument_registry()


def _master_payload() -> str:
    header = (
        "instrument_token,exchange_token,tradingsymbol,name,last_price,expiry,strike,"
        "tick_size,lot_size,instrument_type,segment,exchange"
    )
    filler = [
        f"{i},{i},EQ{i:05d},COMPANY {i},0,,0,0.05,1,EQ,NSE,NSE"
        for i in range(MIN_PLAUSIBLE_EQUITIES + 5)
    ]
    named = [
        "1,1,RELIANCE,RELIANCE INDUSTRIES,0,,0,0.1,1,EQ,NSE,NSE",
        "2,2,TCS,TATA CONSULTANCY,0,,0,0.1,1,EQ,NSE,NSE",
        "3,3,INFY,INFOSYS,0,,0,0.1,1,EQ,NSE,NSE",
        "4,4,BAJAJ-AUTO,BAJAJ AUTO,0,,0,1,1,EQ,NSE,NSE",
    ]
    return "\n".join([header, *filler, *named]) + "\n"


@pytest.fixture()
def dirs(tmp_path: Path) -> tuple[str, str]:
    strategy_dir = tmp_path / "strategies"
    strategy_dir.mkdir(parents=True, exist_ok=True)
    for symbol in ("RELIANCE", "TCS", "INFY", "BAJAJ-AUTO"):
        (tmp_path / f"{symbol}.db").touch()
    return str(tmp_path), str(strategy_dir)


@pytest.fixture()
def lab(dirs: tuple[str, str]) -> LabUniverseService:
    svc = LabUniverseService(dirs[0])
    refresh_catalog(svc._catalog_path, fetch=_master_payload)
    svc.shared_universe()
    return svc


def _live(dirs: tuple[str, str]) -> LiveTradingService:
    return LiveTradingService(dirs[0], dirs[1])


def test_one_selection_for_every_lab_strategy(lab):
    assert lab.save("Alpha", ["RELIANCE", "TCS"])["state"] == SAVE_SAVED
    snapshot = lab.shared_snapshot()
    assert set(snapshot["symbols"]) == {
        "NSE:RELIANCE",
        "NSE:TCS",
        "NSE:INFY",
        "NSE:BAJAJ-AUTO",
    }
    assert snapshot["selected"] == ["NSE:RELIANCE", "NSE:TCS"]
    # Strategy switching reads the same persisted revision.
    assert lab.shared_snapshot()["revision"] == snapshot["revision"]


def test_lab_save_does_not_rewrite_the_live_watchlist(dirs, lab):
    assert lab.save("Alpha", ["RELIANCE", "TCS"])["state"] == SAVE_SAVED
    live = _live(dirs)
    live.configure(strategy_name="Alpha")
    # LIVE has no persisted deployment subscription for this strategy.
    assert live.config.symbols == ()
    assert live.status != "RUNNING"


def test_invalid_symbol_is_refused_and_selection_kept(lab):
    lab.save("Alpha", ["RELIANCE"])
    result = lab.save("Alpha", ["RELIANCE", "NOTAREALSTOCK"])
    assert result["state"] == SAVE_REFUSED
    assert result["error"]
    assert lab.shared_snapshot()["selected"] == ["NSE:RELIANCE"]


def test_non_nse_symbol_never_joins_the_shared_selection(lab):
    assert lab.save("Alpha", ["BSE:RELIANCE"])["state"] == SAVE_REFUSED
    assert lab.shared_snapshot()["selected"] == []


def test_save_failure_keeps_the_previous_selection(lab, monkeypatch):
    lab.save("Alpha", ["RELIANCE"])
    previous = lab.shared_snapshot()

    def boom(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(lab._shared_store, "commit", boom)
    result = lab.save("Alpha", ["TCS"])
    assert result["state"] == SAVE_REFUSED
    assert "disk full" in result["error"]
    assert lab.shared_snapshot()["selected"] == previous["selected"]


def test_empty_selection_is_a_valid_explicit_clear(lab):
    lab.save("Alpha", ["RELIANCE"])
    assert lab.save("Alpha", [])["state"] == SAVE_SAVED
    assert lab.shared_snapshot()["selected"] == []


def test_restart_restores_the_same_shared_universe(dirs, lab):
    lab.save("Alpha", ["RELIANCE", "TCS"])
    restarted = LabUniverseService(dirs[0])
    snapshot = restarted.shared_snapshot()
    assert snapshot["selected"] == ["NSE:RELIANCE", "NSE:TCS"]
    assert snapshot["revision"] == 2


def test_code_save_does_not_touch_the_universe_revision(dirs, lab, tmp_path):
    lab.save("Alpha", ["RELIANCE"])
    current = tmp_path / "live" / "research_universe" / "current.json"
    before = current.read_text(encoding="utf-8")
    (Path(dirs[1]) / "Alpha.py").write_text("# code only\n", encoding="utf-8")
    assert current.read_text(encoding="utf-8") == before
    assert json.loads(before)["kind"] == "vayren.research_universe.current"


def test_hyphenated_master_symbol_is_a_valid_selection(lab):
    assert lab.save("Alpha", ["BAJAJ-AUTO"])["state"] == SAVE_SAVED
    assert lab.shared_snapshot()["selected"] == ["NSE:BAJAJ-AUTO"]
