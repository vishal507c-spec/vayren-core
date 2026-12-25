"""Shared Lab research universe: revisions, shared selection, refusals, search."""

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
from strategy.instrument_master import MIN_PLAUSIBLE_EQUITIES, refresh_catalog  # noqa: E402
from strategy.instrument_registry import NSE_EQUITY_SEED, reset_instrument_registry  # noqa: E402
from strategy.research_universe import ResearchUniverseStore  # noqa: E402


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
    rows = [
        f"{i},{i},EQ{i:05d},N{i},0,,0,0,1,EQ,NSE,NSE" for i in range(MIN_PLAUSIBLE_EQUITIES + 5)
    ]
    rows += [
        "1,1,RELIANCE,RELIANCE,0,,0,0,1,EQ,NSE,NSE",
        "2,2,TCS,TCS,0,,0,0,1,EQ,NSE,NSE",
        "3,3,INFY,INFY,0,,0,0,1,EQ,NSE,NSE",
    ]
    return "\n".join([header, *rows]) + "\n"


@pytest.fixture
def data_dir(tmp_path):
    """Only data-backed symbols can join the shared available Universe."""
    for symbol in ("RELIANCE", "TCS", "INFY", "EQ00007", "BAJAJ-AUTO"):
        (tmp_path / f"{symbol}.db").touch()
    return tmp_path


@pytest.fixture
def service(data_dir):
    svc = LabUniverseService(data_dir)
    refresh_catalog(svc._catalog_path, fetch=_master_payload)
    svc.shared_universe()
    return svc


def test_save_and_restore_shared_selection(service):
    result = service.save("OBR", ["RELIANCE", "TCS"])
    assert result["state"] == SAVE_SAVED
    assert result["count"] == 2
    assert service.shared_snapshot()["selected"] == ["NSE:RELIANCE", "NSE:TCS"]


def test_one_selection_for_every_strategy(service):
    service.save("Alpha", ["RELIANCE"])
    assert service.shared_snapshot()["selected"] == ["NSE:RELIANCE"]
    # Switching the display strategy cannot load another list.
    assert service.shared_snapshot()["selected"] == ["NSE:RELIANCE"]
    service.save("Beta", ["INFY"])
    assert service.shared_snapshot()["selected"] == ["NSE:INFY"]


def test_invalid_symbol_is_refused_and_previous_kept(service):
    service.save("Alpha", ["RELIANCE"])
    result = service.save("Alpha", ["RELIANCE", "NOTAREALSYMBOL"])
    assert result["state"] == SAVE_REFUSED
    assert result["error"]
    assert service.shared_snapshot()["selected"] == ["NSE:RELIANCE"]


def test_non_nse_symbol_is_refused(service):
    result = service.save("Alpha", ["BSE:RELIANCE"])
    assert result["state"] == SAVE_REFUSED


def test_outside_universe_symbol_is_refused(service):
    # A real catalog equity with no local data is available to search but is
    # not shared Universe membership, so it cannot be silently added by save.
    result = service.save("Alpha", ["EQ00100"])
    assert result["state"] == SAVE_REFUSED
    assert "outside the shared Universe" in result["error"]


def test_persistence_failure_is_reported_not_raised(service, monkeypatch):
    def boom(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(service._shared_store, "commit", boom)
    result = service.save("Alpha", ["RELIANCE"])
    assert result["state"] == SAVE_REFUSED
    assert "disk full" in result["error"]


def test_shared_universe_survives_restart(data_dir):
    service = LabUniverseService(data_dir)
    refresh_catalog(service._catalog_path, fetch=_master_payload)
    service.shared_universe()
    service.save("Alpha", ["RELIANCE"])
    restarted = LabUniverseService(data_dir)
    assert restarted.shared_snapshot()["selected"] == ["NSE:RELIANCE"]
    assert restarted.shared_snapshot()["revision"] == 2


def test_search_is_capped_and_case_insensitive(service):
    hits = service.search("re")
    assert "RELIANCE" in hits
    assert len(service.search("", limit=2)) == 2


def test_unavailable_catalog_reports_error_without_raising(tmp_path):
    svc = LabUniverseService(tmp_path)
    summary = svc.catalog_summary()
    assert summary["count"] >= 0
    assert "stale" in summary


def test_universe_revision_history_is_separate_from_catalog(service, data_dir):
    service.save("Alpha", ["RELIANCE"])
    store = ResearchUniverseStore(data_dir)
    assert [snap.revision for snap in store.history()] == [1, 2]
    revisions = list((data_dir / "live" / "research_universe" / "revisions").glob("*.json"))
    assert len(revisions) == 2
    assert (
        json.loads((data_dir / "live" / "research_universe" / "current.json").read_text())[
            "revision"
        ]
        == 2
    )


def test_master_symbol_outside_seed_is_accepted(service):
    assert "NSE:EQ00007" not in NSE_EQUITY_SEED
    assert service.save("Alpha", ["EQ00007"])["state"] == SAVE_SAVED


def test_bare_bse_prefix_is_still_refused(service):
    assert service.save("Alpha", ["BSE:RELIANCE"])["state"] == SAVE_REFUSED


def test_run_manifest_captures_exact_inputs_and_is_immutable(service, data_dir):
    service.save("Alpha", ["RELIANCE", "TCS"])
    manifest = service.create_run_manifest(
        symbols=["RELIANCE", "TCS"],
        strategy="Alpha",
        parameters={"capital": 100000.0, "cost_pct": 0.03},
        start="2024-01-01",
        end="2024-12-31",
        timeframe="30m",
        mode="sell",
        data_dir=str(data_dir),
        exclusions=[{"symbol": "INFY", "reason": "no bars in window"}],
    )
    path = Path(manifest["manifest_path"])
    assert path.is_file()
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["kind"] == "vayren.research_run_manifest"
    assert stored["universe_revision"] == manifest["universe_revision"] == 2
    assert stored["symbols"] == ["NSE:RELIANCE", "NSE:TCS"]
    assert stored["instrument_ids"] == ["NSE:EQUITY:RELIANCE", "NSE:EQUITY:TCS"]
    assert stored["parameters"] == {"capital": 100000.0, "cost_pct": 0.03}
    assert stored["exclusions"] == [{"symbol": "INFY", "reason": "no bars in window"}]
    # A second identical run still gets its own immutable manifest.
    other = service.create_run_manifest(
        symbols=["RELIANCE", "TCS"],
        strategy="Alpha",
        parameters={"capital": 100000.0, "cost_pct": 0.03},
        start="2024-01-01",
        end="2024-12-31",
        timeframe="30m",
        mode="sell",
        data_dir=str(data_dir),
    )
    assert other["run_id"] != manifest["run_id"]
    assert other["manifest_path"] != manifest["manifest_path"]


def test_run_manifest_refuses_a_symbol_outside_the_selection(service, data_dir):
    service.save("Alpha", ["RELIANCE"])
    with pytest.raises(Exception) as excinfo:
        service.create_run_manifest(
            symbols=["RELIANCE", "TCS"],
            strategy="Alpha",
            parameters={},
            start="",
            end="",
            timeframe="30m",
            mode="sell",
            data_dir=str(data_dir),
        )
    assert "exactly match" in str(excinfo.value) or "not in the applied" in str(excinfo.value)


def test_stale_editor_write_is_refused_and_last_selection_kept(service):
    service.save("Alpha", ["RELIANCE"])
    current = service.shared_snapshot()["revision"]
    # Another editor advances the revision first.
    service.set_shared_selection(["TCS"], expected_revision=current)
    stale = service.set_shared_selection(["INFY"], expected_revision=current)
    assert stale["state"] == SAVE_REFUSED
    assert "revision" in stale["error"].lower()
    assert service.shared_snapshot()["selected"] == ["NSE:TCS"]


def test_host_save_without_expected_revision_is_refused(data_dir):
    from app import headless

    result = headless._lab_universe_result(
        "save_lab_universe", {"strategy": "Alpha", "symbols": ["RELIANCE"]}, data_dir
    )
    assert result["data"]["state"] == SAVE_REFUSED
    assert "expected_revision" in result["data"]["error"]


def test_newly_downloaded_local_db_symbol_is_admitted_while_missing_db_stays_refused(
    service, data_dir
):
    """Repro: Strategy Stocks containing a resolved DB added after migration."""
    import sqlite3

    # Create a real SQLite candle DB for EQ00101 AFTER initial shared migration.
    new_db = data_dir / "EQ00101.db"
    con = sqlite3.connect(str(new_db))
    con.execute("CREATE TABLE ohlcv (candle_time TEXT PRIMARY KEY)")
    con.close()

    # EQ00101 is resolved AND has a local SQLite DB -> admitted & saved cleanly.
    ok = service.save("OBR C1C4", ["RELIANCE", "EQ00101"])
    assert ok["state"] == SAVE_SAVED
    assert ok["symbols"] == ["NSE:RELIANCE", "NSE:EQ00101"]
    snap = service.shared_snapshot()
    assert "NSE:EQ00101" in snap["symbols"]
    assert snap["selected"] == ["NSE:RELIANCE", "NSE:EQ00101"]

    # EQ00102 has NO local DB -> MUST remain strictly refused.
    refused = service.save("OBR C1C4", ["RELIANCE", "EQ00102"])
    assert refused["state"] == SAVE_REFUSED
    assert "outside the shared Universe" in refused["error"]
    assert service.shared_snapshot()["selected"] == ["NSE:RELIANCE", "NSE:EQ00101"]
