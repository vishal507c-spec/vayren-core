"""Lab snapshot: one shared stock list for every strategy (no per-strategy copy)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

import pytest  # noqa: E402

from app import headless  # noqa: E402
from app.services.lab_universe_service import LabUniverseService  # noqa: E402
from strategy.instrument_master import MIN_PLAUSIBLE_EQUITIES, refresh_catalog  # noqa: E402
from strategy.instrument_registry import reset_instrument_registry  # noqa: E402

STRATEGY_SOURCE = """
class Alpha:
    name = "Alpha"

    def on_bar(self, view, state):
        return None
"""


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
    ]
    return "\n".join([header, *filler, *named]) + "\n"


@pytest.fixture(autouse=True)
def _isolated_registry():
    reset_instrument_registry()
    headless._DESCRIBE_CACHE.clear()
    headless._LAST_SENT_CODE.clear()
    yield
    reset_instrument_registry()


@pytest.fixture()
def dirs(tmp_path: Path) -> tuple[str, str]:
    data_dir = tmp_path / "data"
    strategy_dir = tmp_path / "strategies"
    data_dir.mkdir()
    strategy_dir.mkdir()
    for symbol in ("RELIANCE", "TCS", "INFY"):
        (data_dir / f"{symbol}.db").touch()
    (strategy_dir / "Alpha.py").write_text(STRATEGY_SOURCE, encoding="utf-8")
    (strategy_dir / "Beta.py").write_text(STRATEGY_SOURCE, encoding="utf-8")
    return str(data_dir), str(strategy_dir)


@pytest.fixture()
def lab(dirs: tuple[str, str]) -> LabUniverseService:
    svc = LabUniverseService(dirs[0])
    refresh_catalog(svc._catalog_path, fetch=_master_payload)
    svc.shared_universe()
    return svc


def _snap(dirs: tuple[str, str], name: str) -> dict:
    data_dir, strategy_dir = dirs
    return headless._lab_snapshot(strategy_dir, {"strategy": name}, None, data_dir=data_dir)


def test_missing_shared_universe_is_not_a_fallback_list(tmp_path):
    data_dir = tmp_path / "empty"
    data_dir.mkdir()
    strategy_dir = tmp_path / "strategies"
    strategy_dir.mkdir()
    (strategy_dir / "Alpha.py").write_text(STRATEGY_SOURCE, encoding="utf-8")
    snap = headless._lab_snapshot(
        str(strategy_dir), {"strategy": "Alpha"}, None, data_dir=str(data_dir)
    )
    assert snap["saved_universe"]["state"] == "missing"
    assert snap["saved_universe"]["symbols"] == []
    assert snap["universe"]["symbols"] == []
    assert snap["shared_universe"]["read_only"] is False


def test_every_strategy_sees_the_same_list_and_selection(dirs, lab):
    lab.save("Alpha", ["RELIANCE", "TCS"])

    alpha = _snap(dirs, "Alpha")
    beta = _snap(dirs, "Beta")
    assert alpha["universe"]["symbols"] == beta["universe"]["symbols"]
    assert (
        alpha["universe"]["selected"]
        == beta["universe"]["selected"]
        == [
            "NSE:RELIANCE",
            "NSE:TCS",
        ]
    )
    # Selected/available never become the run echo of another strategy.
    assert alpha["config"]["universe"] == "NSE:RELIANCE, NSE:TCS"


def test_explicit_empty_selection_is_a_real_state(dirs, lab):
    lab.save("Alpha", ["RELIANCE"])
    lab.save("Alpha", [])
    snap = _snap(dirs, "Alpha")
    assert snap["saved_universe"]["state"] == "ok"
    assert snap["universe"]["selected"] == []
    assert snap["config"]["universe"] == "NO UNIVERSE"


def test_corrupt_revision_pointer_is_read_only_for_every_strategy(dirs, lab):
    lab.save("Alpha", ["RELIANCE"])
    current = Path(dirs[0]) / "live" / "research_universe" / "current.json"
    current.write_text("{not json", encoding="utf-8")
    snap = _snap(dirs, "Alpha")
    assert snap["universe"]["read_only"] is True
    assert snap["universe"]["error"]
    assert snap["saved_universe"]["read_only"] is True


def test_unreadable_shared_store_reports_error_state(dirs, monkeypatch):
    def boom(*_args, **_kwargs):
        raise RuntimeError("store offline")

    monkeypatch.setattr(
        "app.services.lab_universe_service.LabUniverseService.shared_snapshot", boom
    )
    snap = _snap(dirs, "Alpha")
    assert snap["saved_universe"]["state"] == "missing"
    assert snap["saved_universe"]["symbols"] == []


def test_code_save_never_overwrites_the_shared_universe(dirs, lab):
    lab.save("Alpha", ["RELIANCE", "TCS"])
    store_path = Path(dirs[0]) / "live" / "research_universe" / "current.json"
    before = store_path.read_text(encoding="utf-8")

    strategy_dir = Path(dirs[1])
    (strategy_dir / "Alpha.py").write_text(STRATEGY_SOURCE + "# edited\n", encoding="utf-8")
    headless._LAB_ROWS_CACHE.clear()
    headless._DESCRIBE_CACHE.clear()

    assert store_path.read_text(encoding="utf-8") == before
    snap = _snap(dirs, "Alpha")
    assert snap["universe"]["selected"] == ["NSE:RELIANCE", "NSE:TCS"]


def test_code_save_branch_never_touches_the_universe_store():
    source = Path(headless.__file__).read_text(encoding="utf-8")
    start = source.index('if cmd_type == "save_lab_strategy":')
    end = source.index("snapshot = _lab_snapshot(", start)
    branch = source[start:end]
    assert "write_text" in branch
    assert "universe" not in branch.lower()
    assert "ResearchUniverseStore" not in branch


def test_shared_store_file_is_versioned_and_not_per_strategy(dirs, lab):
    lab.save("Alpha", ["RELIANCE"])
    store_path = Path(dirs[0]) / "live" / "research_universe" / "revisions" / "000002.json"
    data = json.loads(store_path.read_text(encoding="utf-8"))
    assert data["kind"] == "vayren.research_universe"
    assert data["version"] == 1
    assert data["selected"] == ["NSE:RELIANCE"]
    assert "universes" not in data


def test_strategy_stock_source_reads_registered_then_read_only_live_snapshot(dirs):
    from strategy.universe_store import StrategyUniverseStore

    live_path = Path(dirs[0]) / "live" / "strategy_universes.json"
    store = StrategyUniverseStore(live_path)
    store.save("Alpha", ["NSE:RELIANCE", "NSE:TCS"])
    before = live_path.read_bytes()

    snap = _snap(dirs, "Alpha")
    rows = {row["name"]: row for row in snap["strategies"]}
    # File-backed strategy without registry symbols: saved LIVE list is a
    # read-only snapshot source, never written or synchronized.
    assert rows["Alpha"]["stock_source"] == "live-snapshot"
    assert rows["Alpha"]["stocks"] == ["NSE:RELIANCE", "NSE:TCS"]
    assert live_path.read_bytes() == before
    # Strategy with no saved list stays explicitly empty (never all stocks).
    assert rows["Beta"]["stock_source"] == "none"
    assert rows["Beta"]["stocks"] == []
    # Registered configured symbols take priority and are labeled registered.
    enriched = headless._lab_with_strategy_stocks(
        [{"name": "Alpha", "configured_symbols": ["INFY"]}], dirs[0]
    )
    assert enriched[0]["stock_source"] == "registered"
    assert enriched[0]["stocks"] == ["INFY"]
    assert live_path.read_bytes() == before
