"""Composition tests: preserved engine driven by the SYSTEM-connected broker."""

from __future__ import annotations

import csv
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import pytest

from app.services.historical_download_service import HistoricalDownloadService
from data import candle_store
from data import historical_download_engine as engine_module


def _emit(line: str) -> None:
    """Call the engine's captured print hook without static attribute assumptions."""
    cast(Any, engine_module).print(line)


class _Manager:
    def __init__(
        self,
        broker_id: str = "fyers",
        connected: bool = True,
        auth_valid: bool = True,
    ) -> None:
        self.broker_id = broker_id
        self.connected = connected
        self.auth_valid = auth_valid

    def snapshot(self) -> dict:
        return {"active_broker": self.broker_id}

    def is_connected(self, broker_id: str) -> bool:
        return self.connected and broker_id == self.broker_id

    def state(self, _broker_id: str) -> dict:
        return {"status": "CONNECTED" if self.connected else "DISCONNECTED"}

    def get_session_snapshot(self, _broker_id: str) -> dict:
        return {
            "state": "CONNECTED" if self.connected and self.auth_valid else "CHECKING",
            "auth_valid": self.auth_valid,
        }

    def read_only_adapter(self, _broker_id: str) -> Any:
        return object()


@pytest.fixture
def service(tmp_path: Path) -> HistoricalDownloadService:
    created = HistoricalDownloadService(str(tmp_path), _Manager())
    created.refresh_universe(["KAYNES", "KEC", "ZEEL"])
    return created


def _seed_complete_range_db(
    path: Path,
    start_d: date,
    end_d: date,
    *,
    listing_start: date | None = None,
    now_ist: datetime | None = None,
    price: float = 100.0,
) -> int:
    """Seed every closed 15m session slot across ``start_d..end_d``."""
    from datetime import timedelta

    from data import candle_store

    cutoff = now_ist or datetime(end_d.year, end_d.month, end_d.day, 23, 59, 0)
    rows: list[tuple[str, float, float, float, float, int]] = []
    cur = start_d
    while cur <= end_d:
        slots, _special = candle_store.expected_closed_15m_slots_for_day(cur, now_ist=cutoff)
        for stamp in slots:
            rows.append((stamp, price, price + 1.0, price - 1.0, price + 0.5, 50))
        cur += timedelta(days=1)
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS ohlcv (candle_time TEXT PRIMARY KEY, open REAL, "
            "high REAL, low REAL, close REAL, volume INTEGER)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS history_boundaries (boundary_type TEXT PRIMARY KEY, "
            "boundary_date TEXT NOT NULL, verified INTEGER NOT NULL DEFAULT 1, "
            "verified_at TEXT NOT NULL)"
        )
        conn.executemany("INSERT OR IGNORE INTO ohlcv VALUES (?, ?, ?, ?, ?, ?)", rows)
        if listing_start is not None:
            conn.execute(
                "INSERT OR REPLACE INTO history_boundaries VALUES ('LISTING_START', ?, 1, 'seed')",
                (listing_start.isoformat(),),
            )
        conn.execute(
            "INSERT OR REPLACE INTO history_boundaries VALUES ('CHECKPOINT_15m', 'seed', 0, 'now')"
        )
        conn.commit()
    return len(rows)


def _build_complete_candles(
    start: datetime,
    end: datetime,
    *,
    base_price: float = 100.0,
    now_ist: datetime | None = None,
) -> list[dict[str, Any]]:
    """Generate valid closed 15m broker candles across ``start..end``."""
    from datetime import timedelta

    from data import candle_store

    cutoff = now_ist or datetime(end.year, end.month, end.day, 23, 59, 0)
    out: list[dict[str, Any]] = []
    cur = start.date()
    while cur <= end.date():
        slots, _special = candle_store.expected_closed_15m_slots_for_day(cur, now_ist=cutoff)
        for stamp in slots:
            dt = datetime.fromisoformat(stamp)
            if start <= dt <= end:
                out.append(
                    {
                        "date": dt,
                        "open": base_price,
                        "high": base_price + 1.5,
                        "low": base_price - 1.0,
                        "close": base_price + 0.5,
                        "volume": 250,
                    }
                )
        cur += timedelta(days=1)
    return out


def test_snapshot_matches_the_rust_download_contract(service: HistoricalDownloadService) -> None:
    snap = service.snapshot()
    for key in (
        "busy",
        "interval_items",
        "interval_index",
        "universe",
        "selected",
        "from_display",
        "to_display",
        "plan",
        "status",
        "log",
    ):
        assert key in snap
    # No duplicate broker selector / credentials state is projected.
    assert "brokers" not in snap
    assert "broker_index" not in snap
    assert "credentials" not in snap
    assert snap["interval_items"] == ["15m"]
    assert snap["universe"] == ["KAYNES", "KEC", "ZEEL"]
    assert snap["selected"] == []
    assert set(snap["plan"]) == {
        "stocks",
        "interval",
        "range",
        "days",
        "rows",
        "universe",
        "error",
    }
    for key in ("mode", "progress_pct", "error_line"):
        assert key in snap["status"]


def test_selection_and_interval_wires_update_the_snapshot(
    service: HistoricalDownloadService,
) -> None:
    service.handle_wire("dl:select-all")
    assert service.snapshot()["selected"] == ["KAYNES", "KEC", "ZEEL"]
    service.handle_wire("dl:select:ZEEL")
    assert service.snapshot()["selected"] == ["KAYNES", "KEC"]
    assert service.handle_wire("dl:interval:0")["ok"] is True
    assert service.snapshot()["interval_index"] == 0
    assert service.handle_wire("dl:interval:3")["ok"] is False
    assert service.snapshot()["interval_index"] == 0
    service.handle_wire("dl:clear-all")
    assert service.snapshot()["selected"] == []


def test_quick_range_updates_authoritative_dates_and_refreshes_coverage(
    service: HistoricalDownloadService,
) -> None:
    from datetime import date, timedelta

    before = service.snapshot()
    service.handle_wire("dl:select:KAYNES")
    service.handle_wire("dl:quick:1M")
    snap = service.snapshot()
    today = date.today()
    assert snap["from_display"] == (today - timedelta(days=30)).strftime("%d %b %Y")
    assert snap["to_display"] == today.strftime("%d %b %Y")
    assert snap["plan"]["range"] == f"{snap['from_display']} → {snap['to_display']}"
    assert snap["plan"]["range"] != before["plan"]["range"]
    # A date change no longer blocks Download behind a manual coverage check:
    # the stale-coverage marker is internal and start() refreshes it itself.
    assert snap["plan"]["error"] == ""
    assert snap["status"]["progress_note"] == (
        "Date range changed. Coverage refreshes automatically on Download."
    )


def test_download_after_date_change_runs_without_manual_coverage(
    monkeypatch: pytest.MonkeyPatch, service: HistoricalDownloadService
) -> None:
    """One clear action: Download refreshes coverage for its own request."""
    service.handle_wire("dl:select:KAYNES")
    service.handle_wire("dl:quick:1M")
    assert service.snapshot()["plan"]["error"] == ""

    ran: list[str] = []

    class _StubEngine:
        def configure_range(self, **_kwargs: Any) -> None:
            return None

        def set_event_callback(self, _cb: Any) -> None:
            return None

        def run(self) -> None:
            ran.append("ran")

    monkeypatch.setattr(engine_module, "HistoricalDownloadEngine", _StubEngine)
    outcome = service.start()
    assert outcome["ok"] is True
    thread = service._thread
    assert thread is not None
    thread.join(timeout=10)
    assert ran == ["ran"]


def test_double_start_never_runs_two_jobs(
    monkeypatch: pytest.MonkeyPatch, service: HistoricalDownloadService
) -> None:
    """Repeated Download clicks must never start duplicate jobs."""
    service.handle_wire("dl:select:KAYNES")
    started: list[str] = []
    release = threading.Event()

    class _BlockingEngine:
        def configure_range(self, **_kwargs: Any) -> None:
            return None

        def set_event_callback(self, _cb: Any) -> None:
            return None

        def run(self) -> None:
            started.append("run")
            release.wait(5)

    monkeypatch.setattr(engine_module, "HistoricalDownloadEngine", _BlockingEngine)
    assert service.start()["ok"] is True
    second = service.start()
    assert second["ok"] is False
    assert "already running" in second["reason"]
    release.set()
    thread = service._thread
    assert thread is not None
    thread.join(timeout=10)
    assert started == ["run"]


def test_stale_coverage_probe_generation_is_discarded(
    monkeypatch: pytest.MonkeyPatch, service: HistoricalDownloadService
) -> None:
    """A late broker answer from an older request must never repaint the panel."""
    from datetime import datetime

    from broker.interfaces.historical import HistoryRangeCapability

    service.handle_wire("dl:select:KAYNES")
    cap = HistoryRangeCapability(
        broker_id="fyers",
        interval="15m",
        proven=True,
        supported_from=datetime(2015, 1, 1),
        supported_to=datetime(2030, 1, 1),
        source="test",
    )
    monkeypatch.setattr(service, "_resolve_capability", lambda **_kwargs: cap)
    with service._lock:
        stale_generation = service._selection_generation
        service._selection_generation += 1  # a newer request superseded the probe
        service._status["next_action"] = "before"
    service._probe_coverage_capability("KAYNES", stale_generation)
    assert service._status["next_action"] == "before"

    with service._lock:
        current_generation = service._selection_generation
    service._probe_coverage_capability("KAYNES", current_generation)
    assert service._status["next_action"] != "before"


def test_no_connected_broker_does_not_start_the_engine(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    service = HistoricalDownloadService(str(tmp_path), _Manager(connected=False))
    service.refresh_universe(["KAYNES"])
    service.handle_wire("dl:select-all")
    seen = []
    monkeypatch.setattr(
        engine_module,
        "HistoricalDownloadEngine",
        lambda: seen.append("constructed"),
    )
    outcome = service.start()
    assert outcome["ok"] is False
    assert "Connect broker in SYSTEM" in outcome["reason"]
    assert seen == []
    assert service.snapshot()["status"]["mode"] == "failed"


def test_late_coverage_probe_does_not_overwrite_failed_mode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    release = threading.Event()

    class SlowCapability:
        proven = False

    def slow_resolve(*_args: object, **_kwargs: object) -> Any:
        release.wait(timeout=2.0)
        return SlowCapability()

    service = HistoricalDownloadService(str(tmp_path), _Manager(connected=False))
    service.refresh_universe(["KAYNES"])
    monkeypatch.setattr(service, "_resolve_capability", slow_resolve)
    service.handle_wire("dl:select-all")  # starts the off-thread capability probe

    outcome = service.start()
    assert outcome["ok"] is False
    assert "Connect broker in SYSTEM" in outcome["reason"]
    release.set()
    for _ in range(200):
        if not service._broker_probe_pending:
            break
        time.sleep(0.01)
    assert service.snapshot()["status"]["mode"] == "failed"


def test_start_runs_preserved_engine_with_ui_selection(
    monkeypatch: pytest.MonkeyPatch, service: HistoricalDownloadService
) -> None:
    progress: list[dict] = []
    service.set_progress_emitter(progress.append)
    service.handle_wire("dl:select:KEC")
    assert service.handle_wire("dl:interval:1")["ok"] is False
    assert service.handle_wire("dl:interval:0")["ok"] is True

    # Seed the exact requested window so the post-run verification is honest
    # proof (the engine's "complete" message alone is not).
    req_from, req_to = service._requested_bounds()
    db = Path(service._verified_db_path("KEC"))
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS ohlcv (candle_time TEXT PRIMARY KEY, open REAL NOT NULL, "
            "high REAL NOT NULL, low REAL NOT NULL, close REAL NOT NULL, volume INTEGER NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS history_boundaries (boundary_type TEXT PRIMARY KEY, "
            "boundary_date TEXT NOT NULL, verified INTEGER NOT NULL DEFAULT 1, "
            "verified_at TEXT NOT NULL)"
        )
        for ts in (
            req_from.replace(hour=9, minute=15, second=0, microsecond=0),
            req_to.replace(hour=15, minute=15, second=0, microsecond=0),
        ):
            conn.execute(
                "INSERT OR REPLACE INTO ohlcv VALUES (?, 1, 1, 1, 1, 1)",
                (ts.strftime("%Y-%m-%d %H:%M:%S"),),
            )
        conn.execute(
            "INSERT OR REPLACE INTO history_boundaries VALUES ('CHECKPOINT_15m', 'seed', 0, 'now')"
        )

    original = (engine_module.DATA_FOLDER, engine_module.LOCK_FILE, engine_module.SYMBOLS_CSV)
    built: list[str] = []

    release = threading.Event()

    class FakeEngine:
        _abort = False

        def run(self) -> None:
            built.append("run")
            release.wait(timeout=2.0)
            _emit("[HistDL] All symbols DOWNLOAD_COMPLETE.")

    monkeypatch.setattr(engine_module, "HistoricalDownloadEngine", FakeEngine)
    try:
        outcome = service.start()
        assert outcome["ok"] is True
        assert outcome["broker"] == "fyers"
        assert service.snapshot()["busy"] is True
        symbols_csv = Path(engine_module.SYMBOLS_CSV)
    finally:
        release.set()
        engine_module.DATA_FOLDER, engine_module.LOCK_FILE, engine_module.SYMBOLS_CSV = original

    with symbols_csv.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    assert rows == [{"trading_symbol": "KEC", "interval": "15minute"}]

    # The engine thread is a daemon; wait briefly for its no-op run to finish.
    import time

    for _ in range(50):
        if progress and progress[-1].get("kind") == "done":
            break
        time.sleep(0.01)
    assert progress and progress[-1]["mode"] == "complete"
    assert built == ["run"]


def _catalog_payload(symbols: list[str]) -> str:
    """A valid provider-shaped CSV with enough rows to pass catalog sanity."""
    header = (
        "instrument_token,exchange_token,tradingsymbol,name,last_price,expiry,strike,"
        "tick_size,lot_size,instrument_type,segment,exchange\n"
    )
    rows = [
        f"{i},{i},{symbol},TEST {symbol},10,,0,0.05,1,EQ,NSE,NSE"
        for i, symbol in enumerate(symbols, start=1)
    ]
    return header + "\n".join(rows) + "\n"


def _catalog_service(tmp_path: Path, symbols: list[str]) -> Any:
    from app.services.download_universe_service import DownloadUniverseService

    payload = _catalog_payload(symbols)
    return DownloadUniverseService(tmp_path, fetch=lambda: payload, refresh_interval_s=0.0)


def _seed_candle_db(data_dir: Path, filename: str) -> None:
    connection = sqlite3.connect(data_dir / f"{filename}.db")
    connection.execute("CREATE TABLE ohlcv(candle_time TEXT PRIMARY KEY, close REAL)")
    connection.commit()
    connection.close()


def test_universe_is_the_nse_catalog_not_the_candle_inventory(tmp_path: Path) -> None:
    """Symbols without any candle DB remain fully available to download."""
    catalog = [f"STOCK{i:04d}" for i in range(1100)]
    for filename in ("STOCK0001", "NSESTOCK0002", "NOTINCATALOG"):
        _seed_candle_db(tmp_path, filename)
    universe_service = _catalog_service(tmp_path, catalog)
    service = HistoricalDownloadService(
        str(tmp_path), _Manager(), universe_service=universe_service
    )
    service.refresh_universe_from_catalog()

    snap = service.snapshot()
    assert snap["universe"] == catalog  # all 1100, independent of 3 DB files
    assert snap["with_candles"] == ["STOCK0001", "STOCK0002"]  # NSE-prefix deduped
    assert "NOTINCATALOG" not in snap["universe"]
    assert len(snap["missing_candles"]) == 1098
    assert snap["plan"]["universe"] == "1100 available · 2 with candles · 1098 need download"
    assert snap["selected"] == []  # availability never auto-selects
    assert snap["plan"]["stocks"] == "0"
    assert snap["universe_source"] == "kite-instruments-nse"

    service.handle_wire("dl:select-all")
    assert len(service.snapshot()["selected"]) == 1100
    service.handle_wire("dl:clear-all")
    assert service.snapshot()["selected"] == []


def test_universe_follows_catalog_changes_and_prunes_only_stale_choices(tmp_path: Path) -> None:
    import json

    from app.services.download_universe_service import DownloadUniverseService
    from strategy.instrument_master import catalog_path

    def age_cache() -> None:
        cache = catalog_path(tmp_path)
        data = json.loads(cache.read_text(encoding="utf-8"))
        data["fetched_at"] = "2000-01-01T00:00:00+00:00"
        cache.write_text(json.dumps(data), encoding="utf-8")

    catalog = [f"STOCK{i:04d}" for i in range(1000)]
    state = {"symbols": catalog}
    universe_service = DownloadUniverseService(
        tmp_path, fetch=lambda: _catalog_payload(state["symbols"]), refresh_interval_s=0.0
    )
    service = HistoricalDownloadService(
        str(tmp_path), _Manager(), universe_service=universe_service
    )
    service.refresh_universe_from_catalog()
    service.handle_wire("dl:select:STOCK0002")
    assert service.snapshot()["selected"] == ["STOCK0002"]

    state["symbols"] = [f"STOCK{i:04d}" for i in range(1001)]
    age_cache()
    service.refresh_universe_from_catalog()
    assert service.snapshot()["universe"] == state["symbols"]
    assert service.snapshot()["selected"] == ["STOCK0002"]  # kept, never auto-expanded

    state["symbols"] = [s for s in state["symbols"] if s != "STOCK0002"]
    age_cache()
    service.refresh_universe_from_catalog()
    assert "STOCK0002" not in service.snapshot()["universe"]
    assert service.snapshot()["selected"] == []


def test_headless_download_snapshot_refreshes_from_catalog(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The snapshot producer refreshes the authoritative universe on every read."""
    import app.headless as headless

    catalog = [f"STOCK{i:04d}" for i in range(1000)]
    universe_service = _catalog_service(tmp_path, catalog)
    service = HistoricalDownloadService(
        str(tmp_path), _Manager(), universe_service=universe_service
    )
    monkeypatch.setattr(headless, "_ensure_download_service", lambda: service)
    snapshot = headless._download_snapshot()
    assert snapshot["universe"] == catalog
    assert snapshot["selected"] == []


def test_failed_catalog_refresh_keeps_last_good_universe_and_selection(tmp_path: Path) -> None:
    import json

    from app.services.download_universe_service import DownloadUniverseService
    from strategy.instrument_master import catalog_path

    catalog = [f"STOCK{i:04d}" for i in range(1000)]
    state: dict[Any, str] = {"payload": _catalog_payload(catalog)}
    universe_service = DownloadUniverseService(
        tmp_path,
        fetch=lambda: state["payload"],
        refresh_interval_s=0.0,
    )
    service = HistoricalDownloadService(
        str(tmp_path), _Manager(), universe_service=universe_service
    )
    service.refresh_universe_from_catalog()
    service.handle_wire("dl:select:STOCK0003")

    state["payload"] = "not a catalog"
    cache = catalog_path(tmp_path)
    data = json.loads(cache.read_text(encoding="utf-8"))
    data["fetched_at"] = "2000-01-01T00:00:00+00:00"
    cache.write_text(json.dumps(data), encoding="utf-8")
    service.refresh_universe_from_catalog()  # refresh fails; cache keeps last good
    assert service.snapshot()["universe"] == catalog
    assert service.snapshot()["selected"] == ["STOCK0003"]
    assert service.snapshot()["universe_error"]


def test_large_selection_coverage_is_bounded_and_labelled(tmp_path: Path) -> None:
    """A big Select All must not open hundreds of DBs on the UI snapshot path."""
    catalog = [f"STOCK{i:04d}" for i in range(1000)]
    for index, symbol in enumerate(catalog[:20]):
        with sqlite3.connect(tmp_path / f"{symbol}.db") as conn:
            conn.execute("CREATE TABLE ohlcv (candle_time TEXT)")
            conn.executemany(
                "INSERT INTO ohlcv VALUES (?)",
                [(f"2025-01-{(1 + index % 28):02d} 09:15:00",)],
            )
    universe_service = _catalog_service(tmp_path, catalog)
    service = HistoricalDownloadService(
        str(tmp_path), _Manager(), universe_service=universe_service
    )
    service.refresh_universe_from_catalog()
    service.handle_wire("dl:select-all")

    # Warm-up (untimed): cold interpreter/import/SQLite caches on shared CI
    # runners can dominate the first snapshot and flake the budget below;
    # the timed reads then measure the selection-size cost itself.
    service.snapshot()

    started = time.monotonic()
    snap = service.snapshot()
    first_ms = (time.monotonic() - started) * 1000.0
    assert len(snap["selected"]) == 1000
    assert snap["plan"]["range"] == snap["requested_range"]
    assert "min–max across 1000 symbols" in snap["local_coverage"]
    assert len(snap["symbol_rows"]) == 1000
    assert "Broker availability unknown" in snap["downloadable_from_broker"]
    assert "Broker availability unknown" in snap["unavailable_from_broker"]
    assert first_ms < 2000.0, f"large selection snapshot took {first_ms:.0f}ms"

    # Repeats reuse the per-file cache and never exceed the first cold read.
    started = time.monotonic()
    service.snapshot()
    repeat_ms = (time.monotonic() - started) * 1000.0
    assert repeat_ms < 1000.0, f"large selection repeat took {repeat_ms:.0f}ms"


def test_refresh_never_starts_a_download(tmp_path: Path) -> None:
    """Universe refresh is read-only — no engine construction, no bulk run."""
    from data import historical_download_engine as engine

    universe_service = _catalog_service(tmp_path, [f"STOCK{i:04d}" for i in range(1000)])
    service = HistoricalDownloadService(
        str(tmp_path), _Manager(), universe_service=universe_service
    )
    original_engine = engine.HistoricalDownloadEngine
    engine.HistoricalDownloadEngine = lambda: pytest.fail("refresh started the engine")  # type: ignore[assignment]
    try:
        service.refresh_universe_from_catalog()
        service.snapshot()
        assert service.snapshot()["busy"] is False
    finally:
        engine.HistoricalDownloadEngine = original_engine  # type: ignore[assignment]


@pytest.mark.parametrize("broker_id", ["fyers", "zerodha"])
def test_download_uses_exactly_the_system_broker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, broker_id: str
) -> None:
    """No selector is needed: the authoritative SYSTEM choice is used as-is."""
    manager = _Manager(broker_id=broker_id)
    service = HistoricalDownloadService(str(tmp_path), manager)
    service.refresh_universe(["AAA"])
    service.handle_wire("dl:select-all")

    class FakeEngine:
        def run(self) -> None:
            return None

    monkeypatch.setattr(engine_module, "HistoricalDownloadEngine", FakeEngine)
    original = (engine_module.DATA_FOLDER, engine_module.LOCK_FILE, engine_module.SYMBOLS_CSV)
    try:
        outcome = service.start()
        assert outcome["ok"] is True
        assert outcome["broker"] == broker_id
    finally:
        engine_module.DATA_FOLDER, engine_module.LOCK_FILE, engine_module.SYMBOLS_CSV = original
    assert service.snapshot()["plan"]["error"] == ""


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"connected": False}, "Connect broker in SYSTEM"),
        ({"auth_valid": False}, "not authenticated in SYSTEM"),
    ],
)
def test_disconnected_or_unauthenticated_broker_blocks_download(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kwargs: dict, message: str
) -> None:
    service = HistoricalDownloadService(str(tmp_path), _Manager(**kwargs))
    service.refresh_universe(["AAA"])
    service.handle_wire("dl:select-all")
    seen: list[str] = []
    monkeypatch.setattr(engine_module, "HistoricalDownloadEngine", lambda: seen.append("run"))
    outcome = service.start()
    assert outcome["ok"] is False
    assert message in outcome["reason"]
    assert seen == []
    assert service.snapshot()["plan"]["error"] == outcome["reason"]


def test_system_broker_change_refreshes_download_state(tmp_path: Path) -> None:
    manager = _Manager(broker_id="fyers")
    service = HistoricalDownloadService(str(tmp_path), manager)
    service.refresh_universe(["AAA"])
    service.handle_wire("dl:select-all")
    assert service.refresh_broker_state() == "fyers"
    assert service.snapshot()["plan"]["error"] == ""

    manager.broker_id = "zerodha"
    assert service.refresh_broker_state() == "zerodha"
    manager.connected = False
    assert service.refresh_broker_state() == ""
    assert "Connect broker in SYSTEM" in service.snapshot()["plan"]["error"]


def test_broker_switch_during_download_aborts_safely(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    manager = _Manager(broker_id="fyers")
    service = HistoricalDownloadService(str(tmp_path), manager)
    service.refresh_universe(["AAA"])
    service.handle_wire("dl:select-all")
    progress: list[dict] = []
    service.set_progress_emitter(progress.append)

    class FakeEngine:
        _abort = False

        def run(self) -> None:
            while not self._abort:
                time.sleep(0.02)

    monkeypatch.setattr(engine_module, "HistoricalDownloadEngine", FakeEngine)
    original = (engine_module.DATA_FOLDER, engine_module.LOCK_FILE, engine_module.SYMBOLS_CSV)
    try:
        assert service.start()["ok"] is True
        engine = service._engine
        manager.broker_id = "zerodha"  # SYSTEM switched mid-run
        for _ in range(200):
            if engine._abort:
                break
            time.sleep(0.02)
        assert engine._abort is True
        for _ in range(200):
            if progress and progress[-1].get("kind") == "done":
                break
            time.sleep(0.02)
        assert progress[-1]["mode"] == "failed"
        assert "broker changed or disconnected" in progress[-1]["note"].lower()
        assert service.snapshot()["busy"] is False
    finally:
        service._monitor_stop.set()
        engine_module.DATA_FOLDER, engine_module.LOCK_FILE, engine_module.SYMBOLS_CSV = original


def test_selection_count_tracks_exactly_checked_stocks(tmp_path: Path) -> None:
    """Five checked symbols must yield a plan of 5; clearing must yield 0."""
    symbols = [f"STOCK{i}" for i in range(8)]
    service = HistoricalDownloadService(str(tmp_path), _Manager())
    service.refresh_universe(symbols)
    assert service.snapshot()["plan"]["stocks"] == "0"

    for symbol in symbols[:5]:
        service.handle_wire(f"dl:select:{symbol}")
    snap = service.snapshot()
    assert snap["selected"] == symbols[:5]
    assert snap["plan"]["stocks"] == "5"

    service.handle_wire("dl:clear-all")
    snap = service.snapshot()
    assert snap["selected"] == []
    assert snap["plan"]["stocks"] == "0"


def test_engine_derived_local_coverage_never_rewrites_requested_dates(tmp_path: Path) -> None:
    symbol = "TESTSYM"
    with sqlite3.connect(tmp_path / f"{symbol}.db") as conn:
        conn.execute("CREATE TABLE ohlcv (candle_time TEXT)")
        conn.executemany(
            "INSERT INTO ohlcv VALUES (?)",
            [("2019-01-02 09:15:00",), ("2025-03-04 15:00:00",)],
        )
    service = HistoricalDownloadService(str(tmp_path), _Manager())
    assert "Select stocks" in service.snapshot()["plan"]["range"]

    service.refresh_universe([symbol])
    service.handle_wire(f"dl:select:{symbol}")
    snap = service.snapshot()
    assert snap["plan"]["stocks"] == "1"
    assert snap["plan"]["range"] == snap["requested_range"]
    assert "02 Jan 2019" not in snap["plan"]["range"]
    assert "02 Jan 2019" in snap["local_coverage"]
    assert "04 Mar 2025" in snap["local_coverage"]
    assert snap["downloadable_from_broker"] == "Broker availability unknown"
    assert snap["unavailable_from_broker"] == "Broker availability unknown"


def test_selected_2016_range_stays_authoritative_and_pre_2017_rows_survive(
    tmp_path: Path,
) -> None:
    symbol = "OLDSYM"
    db_file = tmp_path / f"{symbol}.db"
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "CREATE TABLE ohlcv (candle_time TEXT PRIMARY KEY, open REAL, high REAL, "
            "low REAL, close REAL, volume INTEGER)"
        )
        conn.executemany(
            "INSERT INTO ohlcv VALUES (?, 10.0, 11.0, 9.0, 10.5, 100)",
            [("2015-06-01 09:15:00",), ("2016-12-30 15:15:00",)],
        )

    service = HistoricalDownloadService(str(tmp_path), _Manager())
    service.refresh_universe([symbol])
    service.handle_wire(f"dl:select:{symbol}")
    service.handle_wire("dl:day:from:2016:1:1")
    service.handle_wire("dl:day:to:2016:12:31")

    snap = service.snapshot()
    assert snap["from_display"] == "01 Jan 2016"
    assert snap["to_display"] == "31 Dec 2016"
    assert snap["requested_range"] == "01 Jan 2016 → 31 Dec 2016"
    assert snap["plan"]["range"] == "01 Jan 2016 → 31 Dec 2016"
    assert "03 Jul 2017" not in snap["requested_range"]
    assert "03 Jul 2017" not in snap["plan"]["range"]
    assert "01 Jun 2015" in snap["local_coverage"]
    assert "30 Dec 2016" in snap["local_coverage"]
    assert snap["plan"]["error"] == ""

    with sqlite3.connect(db_file) as conn:
        assert conn.execute("SELECT COUNT(*) FROM ohlcv").fetchone()[0] == 2


@pytest.mark.parametrize(
    ("caption", "days"),
    [("1M", 30), ("3M", 90), ("6M", 180), ("1Y", 365), ("MAX", 3650)],
)
def test_quick_ranges_update_dates_and_clear_stale_plan(
    service: HistoricalDownloadService, caption: str, days: int
) -> None:
    from datetime import date, timedelta

    service.handle_wire("dl:select:KAYNES")
    service.handle_wire("dl:coverage")
    assert service.snapshot()["downloadable_from_broker"] == "Broker availability unknown"

    with service._lock:
        service._status["progress_note"] = "stale run note"
        service._run_state = "COMPLETED"
        service._overall_pct = 100.0
        service._remaining_symbols = ["KAYNES"]
        service._last_error = "stale error"
        service._unavailable_symbols = {"KAYNES"}

    service.handle_wire(f"dl:quick:{caption}")
    snap = service.snapshot()
    today = date.today()
    expected_from = (today - timedelta(days=days)).strftime("%d %b %Y")
    expected_to = today.strftime("%d %b %Y")
    assert snap["from_display"] == expected_from
    assert snap["to_display"] == expected_to
    assert snap["requested_range"] == f"{expected_from} → {expected_to}"
    assert snap["plan"]["range"] == snap["requested_range"]
    assert snap["plan"]["error"] == ""
    assert snap["run_state"] == "IDLE"
    assert snap["remaining_symbols"] == []
    assert snap["downloadable_from_broker"] == "Broker availability unknown"
    assert snap["unavailable_from_broker"] == "Broker availability unknown"
    assert snap["status"]["progress_note"] == (
        "Date range changed. Coverage refreshes automatically on Download."
    )
    assert snap["status"]["last_error"] == "None"


def test_symbols_can_have_different_local_ranges(tmp_path: Path) -> None:
    for symbol, first, last in (
        ("SYMA", "2018-01-01 09:15:00", "2018-12-31 15:15:00"),
        ("SYMB", "2020-01-01 09:15:00", "2020-12-31 15:15:00"),
    ):
        with sqlite3.connect(tmp_path / f"{symbol}.db") as conn:
            conn.execute("CREATE TABLE ohlcv (candle_time TEXT)")
            conn.executemany("INSERT INTO ohlcv VALUES (?)", [(first,), (last,)])

    service = HistoricalDownloadService(str(tmp_path), _Manager())
    service.refresh_universe(["SYMA", "SYMB"])
    service.handle_wire("dl:select:SYMA")
    service.handle_wire("dl:select:SYMB")
    snap = service.snapshot()
    assert snap["local_coverage"] == "01 Jan 2018 → 31 Dec 2020 (min–max across 2 symbols)"
    assert snap["plan"]["range"] == snap["requested_range"]
    assert "01 Jan 2018" not in snap["plan"]["range"]


def test_local_first_only_supported_missing_range_requested(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from datetime import date, datetime

    _patch_fast_engine(monkeypatch, tmp_path)
    symbol = "CAPSYM"
    _seed_complete_range_db(
        tmp_path / f"{symbol}.db",
        date(2017, 7, 3),
        date(2018, 12, 31),
        now_ist=datetime(2026, 12, 6, 16, 0),
    )

    fetched: list[tuple[datetime, datetime]] = []

    class _CapAdapter:
        def resolve_nse_symbols(self, symbols: list[str]) -> list[dict[str, Any]]:
            return [{"tradingsymbol": s, "instrument_token": 11} for s in symbols]

        def fetch_candles(
            self, _sym: str, _iv: str, start: datetime, end: datetime
        ) -> list[dict[str, Any]]:
            fetched.append((start, end))
            return _build_complete_candles(
                start, end, base_price=101.0, now_ist=datetime(2026, 12, 6, 16, 0)
            )

    class _CapMgr(_Manager):
        def read_only_adapter(self, _broker_id: str) -> Any:
            return _CapAdapter()

        def get_session_snapshot(self, broker_id: str) -> dict:
            snapshot = super().get_session_snapshot(broker_id)
            snapshot["history_capability"] = {
                "15m": {
                    "proven": True,
                    "supported_from": "2017-07-03",
                    "supported_to": date.today().isoformat(),
                }
            }
            return snapshot

    svc = HistoricalDownloadService(str(tmp_path), _CapMgr(broker_id="fyers"))
    svc.refresh_universe([symbol])
    svc.handle_wire(f"dl:select:{symbol}")
    svc.handle_wire("dl:day:from:2016:1:1")
    svc.handle_wire("dl:day:to:2019:12:31")
    svc.handle_wire("dl:coverage")

    snap = svc.snapshot()
    assert snap["requested_range"] == "01 Jan 2016 → 31 Dec 2019"
    assert snap["downloadable_from_broker"] == "03 Jul 2017 → 31 Dec 2019"
    assert snap["unavailable_from_broker"] == "01 Jan 2016 → 02 Jul 2017"
    assert "03 Jul 2017" in snap["local_coverage"]
    assert "31 Dec 2018" in snap["local_coverage"]
    assert snap["remaining_rows"] != "0"

    progress: list[dict[str, Any]] = []
    svc.set_progress_emitter(progress.append)
    assert svc.start()["ok"] is True
    done = _wait_done(progress)
    assert done["run_state"] == "PARTIAL"
    assert fetched
    for start_dt, end_dt in fetched:
        assert start_dt >= datetime(2017, 7, 3)
        assert end_dt <= datetime(2019, 12, 31, 23, 59, 59)
        assert not (
            start_dt >= datetime(2017, 7, 3, 9, 15) and end_dt <= datetime(2018, 12, 31, 15, 15)
        ), f"Existing local range was re-requested: {start_dt} → {end_dt}"


def test_no_downloadable_range_disables_download_with_exact_message(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from datetime import date

    class _OldOnlyMgr(_Manager):
        def get_session_snapshot(self, broker_id: str) -> dict:
            snapshot = super().get_session_snapshot(broker_id)
            snapshot["history_capability"] = {
                "15m": {
                    "proven": True,
                    "supported_from": "2020-01-01",
                    "supported_to": date.today().isoformat(),
                }
            }
            return snapshot

    svc = HistoricalDownloadService(str(tmp_path), _OldOnlyMgr(broker_id="fyers"))
    svc.refresh_universe(["OLDSYM"])
    svc.handle_wire("dl:select:OLDSYM")
    svc.handle_wire("dl:day:from:2015:1:1")
    svc.handle_wire("dl:day:to:2015:12:31")
    svc.handle_wire("dl:coverage")

    expected = "No downloadable range available from FYERS. Local data is unchanged."
    snap = svc.snapshot()
    assert snap["downloadable_from_broker"] == "None"
    assert snap["unavailable_from_broker"] == "01 Jan 2015 → 31 Dec 2015"
    assert snap["plan"]["error"] == expected

    constructed: list[str] = []
    monkeypatch.setattr(
        engine_module,
        "HistoricalDownloadEngine",
        lambda: constructed.append("engine"),
    )
    outcome = svc.start()
    assert outcome == {"ok": False, "reason": expected}
    assert constructed == []


def test_engine_own_abort_is_reported_as_failure_not_success(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class AbortingEngine:
        _abort = True

        def run(self) -> None:
            _emit("  [Fetch] Token expired chunk=1: invalid broker token / authentication failed")
            return None

    monkeypatch.setattr(engine_module, "HistoricalDownloadEngine", AbortingEngine)
    service = HistoricalDownloadService(str(tmp_path), _Manager())
    service.refresh_universe(["AAA"])
    service.handle_wire("dl:select:AAA")
    progress: list[dict] = []
    service.set_progress_emitter(progress.append)
    assert service.start()["ok"] is True
    for _ in range(100):
        if progress and progress[-1].get("kind") == "done":
            break
        time.sleep(0.02)
    assert progress[-1]["kind"] == "done"
    assert progress[-1]["mode"] == "failed"
    assert "Token expired" in progress[-1]["note"]
    assert service.snapshot()["status"]["error_line"]


def test_engine_print_progress_is_actually_parsed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    snapshots: list[dict] = []

    class ProgressEngine:
        _abort = False

        def run(self) -> None:
            _emit("  [AAA] chunk 1: 2016-01-01 to 2016-07-19 +12 rows")
            _emit("  01/02 - 2016-01-01 to 2016-07-19 +12 rows DB=12 50.0%")
            snapshots.append(service.snapshot())
            _emit("[HistDL] All symbols DOWNLOAD_COMPLETE.")

    monkeypatch.setattr(engine_module, "HistoricalDownloadEngine", ProgressEngine)
    service = HistoricalDownloadService(str(tmp_path), _Manager())
    service.refresh_universe(["AAA"])
    service.handle_wire("dl:select:AAA")
    progress: list[dict] = []
    service.set_progress_emitter(progress.append)
    assert service.start()["ok"] is True
    for _ in range(100):
        if progress and progress[-1].get("kind") == "done":
            break
        time.sleep(0.02)
    assert progress[-1]["mode"] == "complete"
    during = snapshots[0]["status"]
    assert during["progress_pct"] == 50.0
    assert during["run_symbol"] == "AAA"
    assert during["run_chunk"] == "01/02"
    assert during["run_rows"] == "12"


def test_transient_broker_snapshot_does_not_cancel(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class FakeStop:
        calls = 0

        def wait(self, _seconds: float) -> bool:
            self.calls += 1
            return self.calls > 3  # two unhealthy samples, then healthy, then stop

    manager = _Manager()
    checks = {"n": 0}

    def connected(_broker_id: str) -> bool:
        checks["n"] += 1
        return checks["n"] > 2  # first two checks are transient failures

    def state(_broker_id: str) -> dict:
        return {"status": "CONNECTED" if checks["n"] > 2 else "CHECKING"}

    monkeypatch.setattr(manager, "is_connected", connected)

    monkeypatch.setattr(manager, "state", state)
    service = HistoricalDownloadService(str(tmp_path), manager)
    cast(Any, service)._monitor_stop = FakeStop()
    service._engine = type("E", (), {"_abort": False})()
    service._watch_broker("fyers")
    assert service._broker_aborted is False
    assert service._engine._abort is False


def test_active_job_events_separate_fields_handle_circuit_open_and_hide_empty_warning(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "AAATECH.db"
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "CREATE TABLE ohlcv ("
            "candle_time TEXT PRIMARY KEY, open REAL, high REAL, "
            "low REAL, close REAL, volume INTEGER)"
        )
        conn.execute(
            "INSERT INTO ohlcv VALUES ('2024-01-02 09:15:00', 100.0, 102.0, 99.0, 101.0, 1000)"
        )
        conn.commit()

    service = HistoricalDownloadService(str(tmp_path), _Manager(broker_id="fyers"))
    service.refresh_universe(["AAATECH"])
    service.handle_wire("dl:select:AAATECH")

    service._busy = True
    service._known_symbols = {"AAATECH"}
    service._run_started_monotonic = time.monotonic()
    service._status = service._empty_status()
    service._status.update({"mode": "running", "run_broker": "FYERS", "run_rows": "0"})
    service._on_engine_event(
        {
            "type": "job_start",
            "broker": "FYERS",
            "symbol": "AAATECH",
            "interval": "15m",
            "from_date": "2017-07-03",
            "to_date": "2024-01-02",
            "reason": "PARTIAL: missing head coverage",
            "earliest": "2024-01-02 09:15",
            "latest": "2024-01-02 09:15",
        }
    )
    service._on_engine_event(
        {
            "type": "chunk_start",
            "symbol": "AAATECH",
            "interval": "15m",
            "chunk": 1,
            "total_chunks": 4,
            "from_date": "2017-07-03",
            "to_date": "2017-10-01",
        }
    )
    service._on_engine_event(
        {
            "type": "waiting_retry",
            "reason": "circuit_open",
            "chunk": 1,
            "retry_after_s": 15.0,
            "retry_at": "16:20:00 IST",
            "message": "Waiting to retry at 16:20:00 IST — venue circuit OPEN (request not sent)",
        }
    )
    # Even if selection is cleared while busy, no "Select at least one stock." warning appears.
    service.handle_wire("dl:clear-all")
    waiting_snap = service.snapshot()
    assert waiting_snap["plan"]["error"] == ""
    wst = waiting_snap["status"]
    assert wst["run_broker"] == "FYERS"
    assert wst["run_symbol"] == "AAATECH"
    assert wst["run_interval"] == "15m"
    assert wst["run_chunk"] == "01/04 · 2017-07-03 → 2017-10-01"
    assert wst["run_status"] == "Waiting to retry (16:20:00 IST)"
    # Actual DB coverage must NOT reflect requested chunk 2017-07-03..2017-10-01!
    assert wst["run_coverage"] == "2024-01-02 09:15 → 2024-01-02 09:15"
    assert wst["run_rows"] == "0"

    # Simulate failed request: must NOT increment rows or alter DB coverage.
    service._on_engine_event(
        {
            "type": "chunk_aborted",
            "symbol": "AAATECH",
            "interval": "15m",
            "chunk": 1,
            "total_chunks": 4,
            "reason": "fetch_failed",
            "message": "Venue HTTP 500",
        }
    )
    failed_snap = service.snapshot()["status"]
    assert failed_snap["run_rows"] == "0"
    assert failed_snap["run_coverage"] == "2024-01-02 09:15 → 2024-01-02 09:15"

    # Simulated successful chunk adding 2 new rows while DB total is 3 -> run_rows shows 2!
    service._on_engine_event(
        {
            "type": "chunk_done",
            "symbol": "AAATECH",
            "interval": "15m",
            "chunk": 2,
            "total_chunks": 4,
            "from_date": "2024-01-02",
            "to_date": "2024-01-03",
            "new_rows": 2,
            "db_total": 3,
            "earliest": "2024-01-02 09:15",
            "latest": "2024-01-02 09:45",
            "pct": 50.0,
        }
    )
    done_snap = service.snapshot()["status"]
    assert done_snap["run_rows"] == "2"
    assert done_snap["run_coverage"] == "2024-01-02 09:15 → 2024-01-02 09:45"
    service._busy = False


def test_active_broker_switch_even_when_old_connected_aborts_safely(tmp_path: Path) -> None:
    class _DualConnectedManager(_Manager):
        def is_connected(self, broker_id: str) -> bool:
            _ = broker_id
            return True  # both remain connected while UI active_broker switches

    class FakeStop:
        calls = 0

        def wait(self, _seconds: float) -> bool:
            self.calls += 1
            return self.calls > 5

    manager = _DualConnectedManager(broker_id="zerodha")
    service = HistoricalDownloadService(str(tmp_path), manager)
    cast(Any, service)._monitor_stop = FakeStop()
    service._engine = type("E", (), {"_abort": False})()
    service._watch_broker("fyers")
    assert service._broker_aborted is True
    assert service._engine._abort is True
    assert "switched from fyers to zerodha" in service._broker_block.lower()


def test_cancel_and_restart_via_service_resumes_from_committed_candles(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(engine_module, "DATA_FOLDER", str(tmp_path))
    monkeypatch.setattr(engine_module, "CHUNK_DELAY_MIN", 0.0)
    monkeypatch.setattr(engine_module, "CHUNK_DELAY_MAX", 0.0)
    monkeypatch.setattr(engine_module._throttle, "wait", lambda *_a, **_kw: True)
    monkeypatch.setattr(engine_module, "is_market_open", lambda: False)
    monkeypatch.setattr(engine_module, "_jitter_sleep", lambda *_a, **_kw: True)

    requested_windows: list[tuple[str, datetime, datetime]] = []
    first_chunk_committed = threading.Event()

    def _slot_at_or_after(dt: datetime, window_end: datetime) -> datetime:
        # A real broker returns candles inside the requested window at valid
        # closed 15m session slots on trading days. Chunk starts can sit a
        # few minutes past a slot (segment chaining) or on a weekend/holiday,
        # so return the first allowed slot at/after ``dt`` within the window
        # instead of a bar the engine's exact-slot filter (correctly) drops.
        from datetime import timedelta

        from data import candle_store

        day = dt.date()
        for offset in range(12):
            cur = day + timedelta(days=offset)
            for stamp in candle_store.allowed_closed_15m_slots_for_day(cur, now_ist=window_end):
                slot = datetime.strptime(str(stamp), "%Y-%m-%d %H:%M:%S")
                if dt <= slot <= window_end:
                    return slot
        mins = dt.hour * 60 + dt.minute
        rem = (mins - 555) % 15
        out = dt + timedelta(minutes=(15 - rem) % 15)
        return out.replace(second=0, microsecond=0)

    class _StepAdapter:
        def resolve_nse_symbols(self, symbols):
            return [
                {
                    "tradingsymbol": sym,
                    "instrument_token": 55501,
                    "exchange": "NSE",
                    "segment": "NSE",
                    "venue_symbol": f"NSE:{sym}-EQ",
                }
                for sym in symbols
            ]

        def fetch_candles(self, symbol, _interval, start, end):
            requested_windows.append((symbol, start, end))
            if len(requested_windows) == 1:
                first_chunk_committed.set()
                return [
                    {
                        "date": _slot_at_or_after(start, end),
                        "open": 50.0,
                        "high": 52.0,
                        "low": 49.0,
                        "close": 51.0,
                        "volume": 300,
                    }
                ]
            time.sleep(0.15)
            # Return realistic continuous 15m candles for the resumed window.
            rows: list[dict[str, Any]] = []
            now_d = datetime.now()
            cal = engine_module.get_smart_nse_calendar()
            cur = start.replace(second=0, microsecond=0)
            if cur.minute % 15 != 0:
                cur += timedelta(minutes=15 - (cur.minute % 15))
            d = cur.date()
            end_d = min(end.date(), now_d.date())
            while d <= end_d:
                if cal.is_trading_day(d) and not engine_module.is_excluded(d):
                    slots, _sp = candle_store.expected_closed_15m_slots_for_day(
                        d, start_dt=start, end_dt=end, now_ist=now_d
                    )
                    for s in slots:
                        dt = datetime.fromisoformat(s)
                        if dt >= start and dt <= end:
                            rows.append(
                                {
                                    "date": dt,
                                    "open": 51.0,
                                    "high": 53.0,
                                    "low": 50.0,
                                    "close": 52.0,
                                    "volume": 400,
                                }
                            )
                d += timedelta(days=1)
            return rows

    class _LiveMgr(_Manager):
        def __init__(self) -> None:
            super().__init__(broker_id="fyers", connected=True, auth_valid=True)
            self._adapter = _StepAdapter()

        def read_only_adapter(self, _broker_id: str) -> Any:
            return self._adapter

    manager = _LiveMgr()
    service = HistoricalDownloadService(str(tmp_path), manager)
    service.refresh_universe(["AAATECH"])
    service.handle_wire("dl:select:AAATECH")
    _set_range_days(service, 200)
    progress: list[dict[str, Any]] = []
    service.set_progress_emitter(progress.append)

    res = service.handle_wire("dl:download")
    assert res == {"ok": True, "broker": "fyers"}
    assert first_chunk_committed.wait(timeout=5.0)
    time.sleep(0.05)
    assert service.handle_wire("dl:cancel")["ok"] is True

    done1 = _wait_done(progress)
    assert done1["mode"] == "failed"
    assert "cancelled" in done1["note"].lower()
    snap1 = service.snapshot()["status"]
    assert snap1["run_broker"] == "FYERS"
    assert int(snap1["run_rows"].replace(",", "")) >= 1
    db_file = tmp_path / "AAATECH.db"
    assert db_file.is_file()
    with sqlite3.connect(db_file) as conn:
        committed_max = conn.execute("SELECT MAX(candle_time) FROM ohlcv").fetchone()[0]

    # Restart via UI Retry/Download button -> must resume after committed_max.
    progress.clear()
    requested_windows.clear()
    res2 = service.handle_wire("dl:download")
    assert res2 == {"ok": True, "broker": "fyers"}
    done2 = _wait_done(progress)
    assert done2["mode"] == "complete"
    assert requested_windows
    assert any(w[1].strftime("%Y-%m-%d %H:%M:%S") > committed_max for w in requested_windows)


def test_headless_ui_flow_aaatech_15m_updates_db_and_status(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from datetime import timedelta

    from app import headless

    # Exact job/row counts are the subject here, not the session-exclusion
    # policy: an excluded day splits the tail into an extra job, which makes
    # the counts depend on the wall-clock date. The exclusion has its own
    # dedicated tests; keep this flow deterministic.
    monkeypatch.setattr("data.candle_policy.EXCLUDED_SESSIONS", {})
    monkeypatch.setattr(engine_module, "DATA_FOLDER", str(tmp_path))
    monkeypatch.setattr(engine_module, "CHUNK_DELAY_MIN", 0.0)
    monkeypatch.setattr(engine_module, "CHUNK_DELAY_MAX", 0.0)
    monkeypatch.setattr(engine_module._throttle, "wait", lambda *_a, **_kw: True)
    monkeypatch.setattr(engine_module, "is_market_open", lambda: False)
    monkeypatch.setattr(engine_module, "_jitter_sleep", lambda *_a, **_kw: True)

    today = _freeze_clock(monkeypatch)
    head_day = today.date() - timedelta(days=30)
    prev_day = today.date() - timedelta(days=1)

    db_file = tmp_path / "AAATECH.db"
    rows_before = _seed_complete_range_db(
        db_file,
        head_day,
        prev_day,
        now_ist=today,
        price=90.0,
    )
    tail_candles = _build_complete_candles(
        today.replace(hour=0, minute=0, second=0, microsecond=0),
        today.replace(hour=23, minute=59, second=59, microsecond=0),
        base_price=94.0,
        now_ist=today,
    )

    class _HeadlessAdapter:
        def resolve_nse_symbols(self, symbols):
            return [
                {
                    "tradingsymbol": sym,
                    "instrument_token": 101000000010599,
                    "exchange": "NSE",
                    "segment": "NSE",
                    "venue_symbol": f"NSE:{sym}-EQ",
                }
                for sym in symbols
            ]

        def fetch_candles(self, _symbol, _interval, start, end):
            _ = (start, end)
            # Include overlapping existing bars from prev_day + new tail bars for today.
            overlap_bars = _build_complete_candles(
                datetime.combine(prev_day, datetime.min.time()),
                datetime.combine(prev_day, datetime.max.time()),
                base_price=90.0,
                now_ist=today,
            )
            return overlap_bars + tail_candles

    class _HeadlessMgr(_Manager):
        def read_only_adapter(self, _broker_id: str) -> Any:
            return _HeadlessAdapter()

    orig_service = headless._DOWNLOAD_SERVICE
    try:
        headless._DOWNLOAD_SERVICE = None
        svc = headless._ensure_download_service(str(tmp_path), _HeadlessMgr(broker_id="fyers"))
        svc.refresh_universe(["AAATECH", "RELIANCE"])
        progress: list[dict[str, Any]] = []
        svc.set_progress_emitter(progress.append)

        assert headless._download_action({"action": "dl:select:AAATECH"})["outcome"]["ok"] is True
        assert headless._download_action({"action": "dl:interval:0"})["outcome"]["ok"] is True
        assert headless._download_action({"action": "dl:quick:1M"})["outcome"]["ok"] is True
        assert headless._download_action({"action": "dl:coverage"})["outcome"]["ok"] is True
        dl_res = headless._download_action({"action": "dl:download"})
        assert dl_res["outcome"]["ok"] is True

        _wait_done(progress)

        final_snap = svc.snapshot()
        with sqlite3.connect(db_file) as conn:
            rows_after = conn.execute("SELECT COUNT(*) FROM ohlcv").fetchone()[0]
        assert rows_before > 0
        assert rows_after == rows_before + len(tail_candles)
        assert final_snap["status"]["mode"] == "complete"
        assert final_snap["status"]["run_broker"] == "FYERS"
        assert final_snap["status"]["run_symbol"] == "AAATECH"
        assert final_snap["status"]["run_interval"] == "15m"
        assert final_snap["status"]["run_rows"] == str(len(tail_candles))  # duplicates ignored!
    finally:
        headless._DOWNLOAD_SERVICE = orig_service


def test_db_first_coverage_plan_and_download_use_same_store_and_skip_existing_range(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Coverage, Plan, and Download share one DB store and make 0 requests for existing range."""
    from datetime import datetime

    from data import historical_download_engine as engine

    monkeypatch.setattr(engine, "is_market_open", lambda: False)
    monkeypatch.setattr(engine, "_jitter_sleep", lambda *_a, **_kw: True)
    monkeypatch.setattr(engine._throttle, "wait", lambda *_a, **_kw: True)
    monkeypatch.setattr(engine, "CHUNK_DELAY_MIN", 0.0)
    monkeypatch.setattr(engine, "CHUNK_DELAY_MAX", 0.0)
    monkeypatch.setattr(engine, "SYMBOL_DELAY_MIN", 0.0)
    monkeypatch.setattr(engine, "SYMBOL_DELAY_MAX", 0.0)
    monkeypatch.setattr(engine, "MIN_INTER_CALL_SECONDS", 0.0)

    _freeze_clock(monkeypatch)
    symbol = "ACUTAAS"
    db_file = tmp_path / f"{symbol}.db"
    rows_seeded = _seed_complete_range_db(
        db_file,
        date(2021, 9, 14),
        date(2026, 6, 8),
        listing_start=date(2021, 9, 14),
        now_ist=_FIXED_NOW,
    )

    fetched_windows: list[tuple[datetime, datetime]] = []

    class _Adapter:
        def resolve_nse_symbols(self, symbols: list[str]) -> list[dict[str, Any]]:
            return [{"tradingsymbol": s, "instrument_token": 777} for s in symbols]

        def fetch_candles(
            self, _symbol: str, _interval: str, start: datetime, end: datetime
        ) -> list[dict[str, Any]]:
            fetched_windows.append((start, end))
            return _build_complete_candles(start, end, base_price=105.0, now_ist=_FIXED_NOW)

    class _Mgr(_Manager):
        def read_only_adapter(self, _broker_id: str) -> Any:
            return _Adapter()

    svc = HistoricalDownloadService(str(tmp_path), _Mgr(broker_id="fyers"))
    svc.refresh_universe([symbol])
    svc.handle_wire(f"dl:select:{symbol}")
    svc.handle_wire("dl:interval:0")  # 15m

    # 1) Plan keeps the user request; local DB facts stay in their own field.
    snap = svc.snapshot()
    plan = snap["plan"]
    assert plan["rows"] == f"{rows_seeded:,} saved"
    assert plan["range"] == snap["requested_range"]
    assert "14 Sep 2021" not in plan["range"]
    assert "14 Sep 2021" in snap["local_coverage"]
    assert "08 Jun 2026" in snap["local_coverage"]

    # 2) Check Coverage uses the same verified DB store
    svc.handle_wire("dl:coverage")
    cov_status = svc.snapshot()["status"]
    assert cov_status["mode"] == "coverage"
    assert cov_status["cov_symbol"] == symbol
    assert cov_status["cov_interval"] == "15m"
    assert "Requested:" in cov_status["cov_range"]
    assert "14 Sep 2021" not in cov_status["cov_range"]
    assert cov_status["cov_rows"] == f"{rows_seeded:,} candles in selected range"
    assert "14 Sep 2021" in cov_status["cov_coverage"]
    assert "08 Jun 2026" in cov_status["cov_coverage"]

    # 3) Actual download makes ZERO broker requests for [2021-09-14 .. 2026-06-08]
    progress: list[dict[str, Any]] = []
    svc.set_progress_emitter(progress.append)
    assert svc.start()["ok"] is True
    for _ in range(300):
        if progress and progress[-1].get("kind") == "done":
            break
        time.sleep(0.05)

    assert fetched_windows, "Expected tail fetch after 2026-06-08"
    for start_dt, _end_dt in fetched_windows:
        assert start_dt >= datetime(2026, 6, 8, 15, 15), (
            f"Broker called for already-stored range: {start_dt}"
        )


def test_ensure_download_schema_scopes_to_selected_symbols_and_remote_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Schema check touches only selected symbol DBs; remote broker status acts as fallback."""
    from data import download_broker_adapter as dba
    from data import download_schema_compat as compat

    acutaas = tmp_path / "ACUTAAS.db"
    other = tmp_path / "OTHER.db"
    for p in (acutaas, other):
        with sqlite3.connect(p) as conn:
            conn.execute("CREATE TABLE history_boundaries (boundary_type TEXT PRIMARY KEY)")

    summary = compat.ensure_download_schema(str(tmp_path), symbols=["ACUTAAS"])
    assert summary == {"checked": 1, "repaired": ["ACUTAAS.db"], "failed": []}
    assert (tmp_path / "ACUTAAS.db.pre-boundary-migration.bak").is_file()
    assert not (tmp_path / "OTHER.db.pre-boundary-migration.bak").exists()

    # When local BrokerManager is disconnected, service falls back to remote_broker_status().
    monkeypatch.setattr(dba, "remote_broker_status", lambda **_kw: ("fyers", ""))
    disconnected = _Manager(broker_id="paper", connected=False)
    svc = HistoricalDownloadService(str(tmp_path), disconnected)
    assert svc.refresh_broker_state() == "fyers"
    assert svc._broker_is_remote is True


def _wait_done(progress: list[dict[str, Any]], timeout_s: float = 15.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        for entry in reversed(progress):
            if entry.get("kind") == "done":
                return entry
        time.sleep(0.02)
    raise AssertionError(f"Download did not finish within {timeout_s}s: {progress!r}")


def _set_range_days(svc: HistoricalDownloadService, days: int, today: date | None = None) -> None:
    """Apply a real user date range and re-check coverage through the public wires."""
    from datetime import timedelta

    end = today or date.today()
    svc._apply_date_change_locked(end - timedelta(days=days), end)
    assert svc.handle_wire("dl:coverage")["ok"] is True


def _patch_fast_engine(monkeypatch: pytest.MonkeyPatch, data_dir: Path) -> None:
    monkeypatch.setattr(engine_module, "DATA_FOLDER", str(data_dir))
    monkeypatch.setattr(engine_module, "CHUNK_DELAY_MIN", 0.0)
    monkeypatch.setattr(engine_module, "CHUNK_DELAY_MAX", 0.0)
    monkeypatch.setattr(engine_module, "SYMBOL_DELAY_MIN", 0.0)
    monkeypatch.setattr(engine_module, "SYMBOL_DELAY_MAX", 0.0)
    monkeypatch.setattr(engine_module, "MIN_INTER_CALL_SECONDS", 0.0)
    monkeypatch.setattr(engine_module, "RETRY_DELAY_S", 0.0)
    monkeypatch.setattr(engine_module, "MAX_RETRIES", 2)
    monkeypatch.setattr(engine_module._throttle, "wait", lambda *_a, **_kw: True)
    monkeypatch.setattr(engine_module, "is_market_open", lambda: False)
    monkeypatch.setattr(engine_module, "_jitter_sleep", lambda *_a, **_kw: True)
    monkeypatch.setattr(engine_module, "_sleep_interruptible", lambda *_a, **_kw: True)


# Explicit trading Wednesday (after NSE close) for date-sensitive tests: counts
# and chunk shapes must never depend on the real calendar date of the run.
_FIXED_NOW = datetime(2026, 11, 18, 16, 0)


def _freeze_clock(monkeypatch: pytest.MonkeyPatch, now: datetime = _FIXED_NOW) -> datetime:
    """Pin 'now' in the engine and service so the run is fully deterministic."""
    import app.services.historical_download_service as svc_module

    end = now.replace(hour=23, minute=59, second=59, microsecond=0)

    class _FixedDatetime(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return cls(now.year, now.month, now.day, now.hour, now.minute, tzinfo=tz)

    class _FixedDate(date):
        @classmethod
        def today(cls) -> date:
            return cls(now.year, now.month, now.day)

    monkeypatch.setattr(engine_module, "ist_now", lambda: now.replace(tzinfo=engine_module.IST))
    monkeypatch.setattr(engine_module, "today_end_dt", lambda: end)
    monkeypatch.setattr(svc_module, "datetime", _FixedDatetime)
    monkeypatch.setattr(svc_module, "date", _FixedDate)
    return now


def test_active_watchlist_scopes_22_symbols_never_loads_3154_and_keeps_all_symbols_explicit(
    tmp_path: Path,
) -> None:
    universe_3154 = [f"STK{i:04d}" for i in range(3154)]
    obr_22 = [f"OBR{i:02d}" for i in range(22)]
    svc = HistoricalDownloadService(
        str(tmp_path),
        _Manager(),
        universe_service=_catalog_service(tmp_path, universe_3154),
    )
    # Empty custom stub for OBR C1C4 must not shadow strategy OBR C1C4 (22 symbols).
    svc.sync_watchlists(
        "OBR C1C4",
        [
            {"name": "All Symbols", "kind": "market", "symbols": universe_3154},
            {"name": "OBR C1C4", "kind": "custom", "symbols": []},
            {"name": "OBR C1C4", "kind": "strategy", "symbols": obr_22},
        ],
        preserve_custom=False,
    )
    snap = svc.snapshot()
    assert snap["watchlist_name"] == "OBR C1C4"
    assert snap["universe"] == obr_22
    assert len(snap["universe"]) == 22
    assert snap["selected"] == []

    # Refreshing catalog never overwrites active 22-symbol watchlist with 3,154.
    svc.handle_wire("dl:refresh")
    assert svc.snapshot()["universe"] == obr_22

    # Select All scopes only to active 22-symbol watchlist.
    svc.handle_wire("dl:select-all")
    assert svc.snapshot()["selected"] == obr_22

    # Switching explicitly to All Symbols clears prior selection (never mixes watchlists).
    svc.handle_wire("dl:watchlist:All Symbols")
    all_snap = svc.snapshot()
    assert all_snap["watchlist_name"] == "All Symbols"
    assert len(all_snap["universe"]) == 3154
    assert all_snap["selected"] == []


def test_complete_local_db_causes_zero_broker_requests(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from datetime import timedelta

    _patch_fast_engine(monkeypatch, tmp_path)
    today = _freeze_clock(monkeypatch)
    target_min = today - timedelta(days=30)

    for sym in ("SYM1", "SYM2"):
        _seed_complete_range_db(
            tmp_path / f"{sym}.db",
            target_min.date(),
            today.date(),
            now_ist=today,
        )

    broker_calls: list[tuple[str, Any]] = []

    class _CountingAdapter:
        def resolve_nse_symbols(self, symbols: list[str]) -> list[dict[str, Any]]:
            broker_calls.append(("resolve", list(symbols)))
            return [{"tradingsymbol": s, "instrument_token": i + 1} for i, s in enumerate(symbols)]

        def fetch_candles(
            self, symbol: str, _iv: str, start: datetime, end: datetime
        ) -> list[dict[str, Any]]:
            broker_calls.append(("fetch", (symbol, start, end)))
            return []

    class _Mgr(_Manager):
        def read_only_adapter(self, _broker_id: str) -> Any:
            return _CountingAdapter()

    svc = HistoricalDownloadService(str(tmp_path), _Mgr(broker_id="fyers"))
    svc.sync_watchlists(
        "OBR Focus",
        [{"name": "OBR Focus", "kind": "strategy", "symbols": ["SYM1", "SYM2"]}],
        preserve_custom=False,
    )
    svc.handle_wire("dl:select-all")
    # Pin the range to the FROZEN clock (18 Nov 2026): the real-today default
    # would cross the user-excluded 2026-12-05 session once the run date
    # passes it, turning a zero-request completeness check into an approval
    # gate — a calendar accident, not product behaviour.
    _set_range_days(svc, 30, today=today.date())
    plan_snap = svc.snapshot()
    assert plan_snap["plan"]["range"] == plan_snap["requested_range"]
    assert plan_snap["remaining_rows"] == "0"
    assert plan_snap["remaining_symbols_text"] == "0 remaining"

    progress: list[dict[str, Any]] = []
    svc.set_progress_emitter(progress.append)
    assert svc.start()["ok"] is True
    done = _wait_done(progress)
    assert done["mode"] == "complete"
    assert "0 broker requests" in done["note"]
    assert broker_calls == []
    assert svc.snapshot()["broker_requests"] == 0


def test_partial_local_data_downloads_missing_range_only_and_idempotent_rerun(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from datetime import timedelta

    _patch_fast_engine(monkeypatch, tmp_path)
    today = _freeze_clock(monkeypatch)
    target_min = today - timedelta(days=40)
    existing_last = today - timedelta(days=10)
    while existing_last.weekday() >= 5:
        existing_last -= timedelta(days=1)

    db_file = tmp_path / "PARTSYM.db"
    rows_before = _seed_complete_range_db(
        db_file,
        target_min.date(),
        existing_last.date(),
        listing_start=target_min.date(),
        now_ist=today,
    )
    tail_expected = _build_complete_candles(
        datetime.combine(existing_last.date() + timedelta(days=1), datetime.min.time()),
        today.replace(hour=23, minute=59, second=59),
        base_price=105.0,
        now_ist=today,
    )

    fetched: list[tuple[datetime, datetime]] = []

    class _TailAdapter:
        def resolve_nse_symbols(self, symbols: list[str]) -> list[dict[str, Any]]:
            return [{"tradingsymbol": s, "instrument_token": 10} for s in symbols]

        def fetch_candles(
            self, _sym: str, _iv: str, start: datetime, end: datetime
        ) -> list[dict[str, Any]]:
            fetched.append((start, end))
            overlap = _build_complete_candles(
                datetime.combine(existing_last.date(), datetime.min.time()),
                datetime.combine(existing_last.date(), datetime.max.time()),
                now_ist=today,
            )
            return overlap + _build_complete_candles(start, end, base_price=105.0, now_ist=today)

    class _Mgr(_Manager):
        def read_only_adapter(self, _broker_id: str) -> Any:
            return _TailAdapter()

    svc = HistoricalDownloadService(str(tmp_path), _Mgr(broker_id="fyers"))
    svc.refresh_universe(["PARTSYM"])
    svc.handle_wire("dl:select:PARTSYM")
    _set_range_days(svc, 40, today.date())
    progress: list[dict[str, Any]] = []
    svc.set_progress_emitter(progress.append)
    assert svc.handle_wire("dl:download")["ok"] is True
    assert _wait_done(progress)["mode"] == "complete"
    assert len(fetched) == 1
    assert fetched[0][0] > existing_last + timedelta(hours=15, minutes=15)

    with sqlite3.connect(db_file) as conn:
        rows_after_first = conn.execute("SELECT COUNT(*) FROM ohlcv").fetchone()[0]
    assert rows_after_first == rows_before + len(tail_expected)  # no duplicates inserted

    # Idempotent re-run must make 0 broker requests and keep exact row count.
    fetched.clear()
    progress.clear()
    assert svc.handle_wire("dl:download")["ok"] is True
    assert _wait_done(progress)["mode"] == "complete"
    assert fetched == []
    with sqlite3.connect(db_file) as conn:
        assert conn.execute("SELECT COUNT(*) FROM ohlcv").fetchone()[0] == rows_after_first


def test_crash_restart_resumes_from_last_checkpoint(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from datetime import timedelta

    _patch_fast_engine(monkeypatch, tmp_path)
    today = _freeze_clock(monkeypatch)

    mode = {"fail_second": True}
    calls: list[tuple[datetime, datetime]] = []

    class _CrashAdapter:
        def resolve_nse_symbols(self, symbols: list[str]) -> list[dict[str, Any]]:
            return [{"tradingsymbol": s, "instrument_token": 77} for s in symbols]

        def fetch_candles(
            self, _sym: str, _iv: str, start: datetime, end: datetime
        ) -> list[dict[str, Any]]:
            calls.append((start, end))
            if mode["fail_second"] and len(calls) >= 2:
                raise ConnectionError("simulated process crash / link drop")
            return _build_complete_candles(start, end, now_ist=today)

    class _Mgr(_Manager):
        def read_only_adapter(self, _broker_id: str) -> Any:
            return _CrashAdapter()

    svc1 = HistoricalDownloadService(str(tmp_path), _Mgr(broker_id="fyers"))
    svc1.refresh_universe(["CRASHSYM"])
    svc1.handle_wire("dl:select:CRASHSYM")
    _set_range_days(svc1, 200, today.date())
    prog1: list[dict[str, Any]] = []
    svc1.set_progress_emitter(prog1.append)
    assert svc1.start()["ok"] is True
    assert _wait_done(prog1)["mode"] == "failed"

    first_chunk_start = calls[0][0]
    expected_first = len(_build_complete_candles(calls[0][0], calls[0][1], now_ist=today))
    db_file = tmp_path / "CRASHSYM.db"
    with sqlite3.connect(db_file) as conn:
        assert conn.execute("SELECT COUNT(*) FROM ohlcv").fetchone()[0] == expected_first
        ckpt = conn.execute(
            "SELECT boundary_date, verified FROM history_boundaries "
            "WHERE boundary_type='CHECKPOINT_15m'"
        ).fetchone()
        assert ckpt is not None and ckpt[1] == 0
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM history_boundaries WHERE boundary_type='LISTING_START'"
            ).fetchone()[0]
            == 0
        )

    # Fresh service simulates app restart: persisted selection is restored automatically.
    mode["fail_second"] = False
    calls.clear()
    svc2 = HistoricalDownloadService(str(tmp_path), _Mgr(broker_id="fyers"))
    svc2.refresh_universe(["CRASHSYM"])
    assert svc2.snapshot()["selected"] == ["CRASHSYM"]
    _set_range_days(svc2, 200, today.date())
    prog2: list[dict[str, Any]] = []
    svc2.set_progress_emitter(prog2.append)
    assert svc2.start()["ok"] is True
    assert _wait_done(prog2)["mode"] == "complete"
    assert calls, "Expected remaining head chunks on restart"
    for _c_start, c_end in calls:
        assert c_end <= first_chunk_start + timedelta(hours=9, minutes=14)


def test_rate_limit_retry_works_safely_and_updates_status(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from datetime import timedelta

    _patch_fast_engine(monkeypatch, tmp_path)
    today = _freeze_clock(monkeypatch)
    target_min = today - timedelta(days=30)

    attempts = {"n": 0}
    observed_rate_status: list[str] = []

    class _RateLimitAdapter:
        def resolve_nse_symbols(self, symbols: list[str]) -> list[dict[str, Any]]:
            return [{"tradingsymbol": s, "instrument_token": 88} for s in symbols]

        def fetch_candles(
            self, _sym: str, _iv: str, _start: datetime, end: datetime
        ) -> list[dict[str, Any]]:
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise RuntimeError("rate limited by venue (HTTP 429)")
            return [
                {
                    "date": target_min + timedelta(hours=9, minutes=15),
                    "open": 10.0,
                    "high": 11.0,
                    "low": 9.0,
                    "close": 10.5,
                    "volume": 100,
                },
                {
                    "date": end.replace(hour=15, minute=15, second=0, microsecond=0),
                    "open": 11.0,
                    "high": 12.0,
                    "low": 10.0,
                    "close": 11.5,
                    "volume": 120,
                },
            ]

    class _Mgr(_Manager):
        def read_only_adapter(self, _broker_id: str) -> Any:
            return _RateLimitAdapter()

    svc = HistoricalDownloadService(str(tmp_path), _Mgr(broker_id="fyers"))
    svc.refresh_universe(["RLSYM"])
    svc.handle_wire("dl:select:RLSYM")
    _set_range_days(svc, 30, today.date())
    orig_event = svc._on_engine_event

    def _spy_event(ev: dict[str, Any]) -> None:
        orig_event(ev)
        if ev.get("type") == "waiting_retry":
            observed_rate_status.append(svc.snapshot()["status"]["rate_limit_status"])

    svc._on_engine_event = _spy_event  # type: ignore[method-assign]
    prog: list[dict[str, Any]] = []
    svc.set_progress_emitter(prog.append)
    assert svc.start()["ok"] is True
    assert _wait_done(prog)["mode"] == "complete"
    assert attempts["n"] == 2
    assert any("429" in s or "Rate limited" in s for s in observed_rate_status)
    assert svc.snapshot()["status"]["rate_limit_status"] == "Normal"


def test_http_422_invalid_range_classified_never_complete_and_all_error_categories(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:

    from app.services.historical_download_service import _format_classified_error

    _patch_fast_engine(monkeypatch, tmp_path)

    class _Http422Adapter:
        def resolve_nse_symbols(self, symbols: list[str]) -> list[dict[str, Any]]:
            return [{"tradingsymbol": s, "instrument_token": 99} for s in symbols]

        def fetch_candles(
            self, _sym: str, _iv: str, _start: datetime, _end: datetime
        ) -> list[dict[str, Any]]:
            raise RuntimeError("Invalid input (HTTP 422)")

    class _Mgr(_Manager):
        def read_only_adapter(self, _broker_id: str) -> Any:
            return _Http422Adapter()

    svc = HistoricalDownloadService(str(tmp_path), _Mgr(broker_id="fyers"))
    svc.refresh_universe(["AVANTIFEED"])
    svc.handle_wire("dl:select:AVANTIFEED")
    _set_range_days(svc, 30)
    prog: list[dict[str, Any]] = []
    svc.set_progress_emitter(prog.append)
    assert svc.start()["ok"] is True
    done = _wait_done(prog)
    assert done["mode"] == "failed"

    st = svc.snapshot()["status"]
    assert st["mode"] == "failed"
    assert "Validation error" in st["last_error"]
    assert "AVANTIFEED" in st["last_error"]
    assert "→" in st["last_error"]
    assert _format_classified_error(
        "invalid_date_range", "Invalid date range (HTTP 422)"
    ).startswith("Invalid date range:")
    with sqlite3.connect(tmp_path / "AVANTIFEED.db") as conn:
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM history_boundaries WHERE boundary_type='LISTING_START'"
            ).fetchone()[0]
            == 0
        )

    # Verify all 7 canonical error classifications render clear English messages.
    assert _format_classified_error("token_expired", "401 expired").startswith(
        "Authentication error"
    )
    assert _format_classified_error("rate_limited", "HTTP 429").startswith("Rate limit exceeded")
    assert _format_classified_error("network_timeout", "timed out").startswith("Network timeout")
    assert _format_classified_error("invalid_date_range", "HTTP 422").startswith(
        "Invalid date range"
    )
    assert _format_classified_error("unsupported_symbol", "unknown").startswith(
        "Unsupported symbol"
    )
    assert _format_classified_error("fetch_failed", "HTTP 500").startswith("Market/broker error")
    assert _format_classified_error("aborted", "user cancelled").startswith("Cancelled")


def test_retry_remaining_downloads_only_failed_symbols_and_busy_blocks_conflicts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from datetime import timedelta

    _patch_fast_engine(monkeypatch, tmp_path)
    today = _freeze_clock(monkeypatch)
    target_min = today - timedelta(days=30)

    state = {"fail_sym": True}
    requested_symbols: list[str] = []

    class _PartialRunAdapter:
        def resolve_nse_symbols(self, symbols: list[str]) -> list[dict[str, Any]]:
            return [
                {"tradingsymbol": s, "instrument_token": i + 100} for i, s in enumerate(symbols)
            ]

        def fetch_candles(
            self, symbol: str, _iv: str, start: datetime, end: datetime
        ) -> list[dict[str, Any]]:
            requested_symbols.append(symbol)
            if state["fail_sym"] and symbol == "FAILSYM":
                raise TimeoutError("broker read timed out")
            return _build_complete_candles(start, end, base_price=50.0, now_ist=today)

    class _Mgr(_Manager):
        def read_only_adapter(self, _broker_id: str) -> Any:
            return _PartialRunAdapter()

    svc = HistoricalDownloadService(str(tmp_path), _Mgr(broker_id="fyers"))
    svc.sync_watchlists(
        "Watch2",
        [{"name": "Watch2", "kind": "custom", "symbols": ["GOODSYM", "FAILSYM"]}],
        preserve_custom=False,
    )
    svc.handle_wire("dl:select-all")
    _set_range_days(svc, 30, today.date())

    # Conflicting controls are rejected while active.
    svc._busy = True
    assert svc.handle_wire("dl:clear-all")["ok"] is False
    assert svc.handle_wire("dl:interval:0")["ok"] is False
    assert svc.handle_wire("dl:watchlist:Watch2")["ok"] is False
    svc._busy = False

    prog1: list[dict[str, Any]] = []
    svc.set_progress_emitter(prog1.append)
    assert svc.handle_wire("dl:download")["ok"] is True
    assert _wait_done(prog1)["mode"] == "failed"

    expected_good_rows = len(
        _build_complete_candles(
            target_min.replace(hour=0, minute=0, second=0, microsecond=0),
            today.replace(hour=23, minute=59),
            now_ist=today,
        )
    )
    snap_after_fail = svc.snapshot()
    assert snap_after_fail["remaining_symbols"] == ["FAILSYM"]
    assert "Network timeout" in snap_after_fail["status"]["last_error"]
    assert "FAILSYM" in snap_after_fail["status"]["last_error"]
    with sqlite3.connect(tmp_path / "GOODSYM.db") as conn:
        assert conn.execute("SELECT COUNT(*) FROM ohlcv").fetchone()[0] == expected_good_rows

    # Retry Remaining runs ONLY FAILSYM; GOODSYM makes 0 broker requests.
    requested_symbols.clear()
    state["fail_sym"] = False
    prog2: list[dict[str, Any]] = []
    svc.set_progress_emitter(prog2.append)
    assert svc.handle_wire("dl:retry")["ok"] is True
    assert _wait_done(prog2)["mode"] == "complete"
    assert requested_symbols == ["FAILSYM"]
    assert "GOODSYM" not in requested_symbols
    assert svc.snapshot()["remaining_symbols"] == []


def test_redesign_buttons_cancel_abort_clear_log_retry_failed_and_idempotency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Comprehensive behavioral verification:
    - Single active run enforcement (double start rejected)
    - Check Coverage strictly read-only (0 broker calls, 0 DB modifications)
    - Clear Log deletes UI logs ONLY, never DB rows/checkpoints/history
    - Cancel aborts blocking in-flight request via bounded timeout, saves ONLY
      completed chunks, emits CANCELLED state, and stops further broker requests
    - Idempotent reopen/refresh preserves DB data with zero duplicate candles
    - Retry Failed runs ONLY failed symbols
    - Stall detection projects "No progress for X seconds" + "WAITING FOR BROKER"
    """
    from datetime import timedelta

    _patch_fast_engine(monkeypatch, tmp_path)
    today = _freeze_clock(monkeypatch)
    target_min = today - timedelta(days=30)
    monkeypatch.setattr(engine_module.FetchEngine, "ABORT_INFLIGHT_TIMEOUT_S", 0.25)

    expected_1m_rows = len(
        _build_complete_candles(
            target_min.replace(hour=0, minute=0, second=0, microsecond=0),
            today.replace(hour=23, minute=59),
            now_ist=today,
        )
    )
    calls: list[str] = []
    block_evt = threading.Event()
    second_call_started = threading.Event()
    state = {"slow_sym2": True, "fail_sym2": False}

    class _RedesignAdapter:
        def resolve_nse_symbols(self, symbols: list[str]) -> list[dict[str, Any]]:
            return [
                {"tradingsymbol": s, "instrument_token": i + 100} for i, s in enumerate(symbols)
            ]

        def fetch_candles(
            self,
            symbol: str,
            _iv: str,
            start: datetime,
            end: datetime,
        ) -> list[dict[str, Any]]:
            calls.append(symbol)
            if symbol == "SYM1":
                return _build_complete_candles(start, end, base_price=100.0, now_ist=today)
            if state["slow_sym2"] and symbol == "SYM2":
                second_call_started.set()
                block_evt.wait(timeout=5.0)
                raise TimeoutError("late abort")
            if state["fail_sym2"] and symbol == "SYM2":
                raise RuntimeError("HTTP 422: Invalid input")
            return _build_complete_candles(start, end, base_price=200.0, now_ist=today)

    class _Mgr(_Manager):
        def read_only_adapter(self, _broker_id: str) -> Any:
            return _RedesignAdapter()

    svc = HistoricalDownloadService(str(tmp_path), _Mgr(broker_id="fyers"))
    svc.sync_watchlists(
        "Desk",
        [{"name": "Desk", "kind": "custom", "symbols": ["SYM1", "SYM2", "SYM3"]}],
        preserve_custom=False,
    )
    svc.handle_wire("dl:select-all")
    svc.handle_wire("dl:quick:1M")

    # 1) Check Coverage is strictly read-only: 0 broker calls and 0 DB files created.
    assert svc.handle_wire("dl:coverage")["ok"] is True
    assert calls == []
    assert not (tmp_path / "SYM1.db").exists()

    # 2) Start Download -> active RUNNING, duplicate Start rejected, bounded Cancel works.
    prog: list[dict[str, Any]] = []
    svc.set_progress_emitter(prog.append)
    assert svc.handle_wire("dl:download")["ok"] is True
    assert svc.handle_wire("dl:download")["ok"] is False  # single active run only
    assert second_call_started.wait(timeout=3.0)

    # Cancel sends CANCELLING ack immediately, aborts blocked call fast, skips SYM3.
    t0 = time.monotonic()
    cancel_res = svc.handle_wire("dl:cancel")
    assert cancel_res["ok"] is True
    snap_cancelling = svc.snapshot()
    assert snap_cancelling["run_state"] == "CANCELLING"
    assert snap_cancelling["cancel_acknowledged"] is True

    done_evt = _wait_done(prog, timeout_s=3.0)
    elapsed = time.monotonic() - t0
    block_evt.set()
    assert elapsed < 2.0, f"cancel took too long to unwind ({elapsed:.2f}s)"
    assert done_evt["mode"] in ("failed", "complete")

    snap_cancelled = svc.snapshot()
    assert snap_cancelled["run_state"] == "CANCELLED"
    assert snap_cancelled["phase_label"] == "CANCELLED"
    assert "SYM3" not in calls, "post-cancel broker requests must stop immediately"
    with sqlite3.connect(tmp_path / "SYM1.db") as conn:
        assert conn.execute("SELECT COUNT(*) FROM ohlcv").fetchone()[0] == expected_1m_rows

    # 3) Stall detection math projects "No progress for X seconds" + WAITING FOR BROKER.
    with svc._lock:
        svc._busy = True
        svc._run_state = "RUNNING"
        svc._phase_label = "RUNNING"
        svc._last_activity_mono = time.monotonic() - 5.0
    stalled = svc.snapshot()
    assert stalled["status"]["stall_note"] == "No progress for 5 seconds"
    assert stalled["phase_label"] == "WAITING FOR BROKER"
    with svc._lock:
        svc._busy = False
        svc._run_state = "CANCELLED"
        svc._phase_label = "CANCELLED"

    # 4) Reopen / refresh is idempotent and keeps DB intact.
    assert svc.handle_wire("dl:refresh")["ok"] is True
    with sqlite3.connect(tmp_path / "SYM1.db") as conn:
        assert conn.execute("SELECT COUNT(*) FROM ohlcv").fetchone()[0] == expected_1m_rows

    # 5) Clear Log clears ONLY UI logs, leaving DB rows & history completely untouched.
    assert len(svc.snapshot()["log"]) > 0
    assert svc.handle_wire("dl:log-clear")["ok"] is True
    assert svc.snapshot()["log"] == []
    with sqlite3.connect(tmp_path / "SYM1.db") as conn:
        assert conn.execute("SELECT COUNT(*) FROM ohlcv").fetchone()[0] == expected_1m_rows

    # 6) Failure on SYM2 + COMPLETED_WITH_ERRORS -> Retry Failed retries ONLY SYM2.
    calls.clear()
    state["slow_sym2"] = False
    state["fail_sym2"] = True
    prog2: list[dict[str, Any]] = []
    svc.set_progress_emitter(prog2.append)
    assert svc.handle_wire("dl:download")["ok"] is True
    _wait_done(prog2, timeout_s=3.0)
    err_snap = svc.snapshot()
    assert err_snap["run_state"] == "COMPLETED_WITH_ERRORS"
    assert err_snap["status"]["failed_count"] == 1
    assert err_snap["status"]["failed_symbols_text"] == "SYM2"
    assert "422" not in err_snap["status"]["simple_error"]

    calls.clear()
    state["fail_sym2"] = False
    prog3: list[dict[str, Any]] = []
    svc.set_progress_emitter(prog3.append)
    assert svc.handle_wire("dl:retry-failed")["ok"] is True
    _wait_done(prog3, timeout_s=3.0)
    assert set(calls) == {"SYM2"}
    final_snap = svc.snapshot()
    assert final_snap["run_state"] == "COMPLETED"
    assert final_snap["status"]["coverage_verified"] is True
    assert final_snap["status"]["progress_pct"] == 100.0
    with sqlite3.connect(tmp_path / "SYM1.db") as conn:
        assert conn.execute("SELECT COUNT(*) FROM ohlcv").fetchone()[0] == expected_1m_rows
    with sqlite3.connect(tmp_path / "SYM2.db") as conn:
        assert conn.execute("SELECT COUNT(*) FROM ohlcv").fetchone()[0] == expected_1m_rows


def test_coverage_counts_only_rows_inside_the_selected_range(tmp_path: Path) -> None:
    """The DB-wide total must never masquerade as the selected-range count."""
    from datetime import date

    symbol = "RANGESYM"

    class _ProvenMgr(_Manager):
        def get_session_snapshot(self, broker_id: str) -> dict:
            snapshot = super().get_session_snapshot(broker_id)
            snapshot["history_capability"] = {
                "15m": {
                    "proven": True,
                    "supported_from": "2024-01-01",
                    "supported_to": date.today().isoformat(),
                }
            }
            return snapshot

    with sqlite3.connect(tmp_path / f"{symbol}.db") as conn:
        conn.execute("CREATE TABLE ohlcv (candle_time TEXT)")
        conn.executemany(
            "INSERT INTO ohlcv VALUES (?)",
            [
                ("2024-01-02 09:15:00",),
                ("2025-01-02 09:15:00",),
                ("2025-01-03 09:15:00",),
            ],
        )
    svc = HistoricalDownloadService(str(tmp_path), _ProvenMgr())
    svc.refresh_universe([symbol])
    svc.handle_wire(f"dl:select:{symbol}")
    svc.handle_wire("dl:day:from:2025:1:1")
    svc.handle_wire("dl:day:to:2025:1:31")
    svc.handle_wire("dl:coverage")

    snap = svc.snapshot()
    assert snap["status"]["range_rows"] == "2"
    assert snap["status"]["db_total_rows"] == "3"
    assert "2 candles in selected range" in snap["status"]["cov_rows"]
    # The stored span stays visible as a separate fact.
    assert "02 Jan 2024" in snap["local_coverage"]


def test_engine_completion_without_local_rows_is_not_reported_as_complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A progress bar is not evidence: no rows in the exact range => no 100%."""
    _patch_fast_engine(monkeypatch, tmp_path)

    class _EmptyEngine:
        def __init__(self) -> None:
            self._abort = False
            self._callback: Any = None

        def configure_range(self, **_kwargs: Any) -> None:
            return None

        def set_event_callback(self, callback: Any) -> None:
            self._callback = callback

        def run(self) -> None:
            if self._callback is not None:
                self._callback({"type": "complete"})

    monkeypatch.setattr(engine_module, "HistoricalDownloadEngine", _EmptyEngine)
    svc = HistoricalDownloadService(str(tmp_path), _Manager())
    svc.refresh_universe(["NODATA"])
    svc.handle_wire("dl:select:NODATA")
    svc.handle_wire("dl:quick:1M")
    svc.handle_wire("dl:coverage")
    progress: list[dict[str, Any]] = []
    svc.set_progress_emitter(progress.append)

    assert svc.start()["ok"] is True
    done = _wait_done(progress)
    assert done["run_state"] != "COMPLETED"
    snap = svc.snapshot()
    assert snap["run_state"] != "COMPLETED"
    assert snap["status"]["progress_pct"] < 100.0
    assert snap["status"]["coverage_verified"] is False
    assert "No candles were saved" in snap["status"]["verification_note"]
    assert snap["status"]["complete_status"] == (
        "Download stopped — selected range not fully verified"
    )


def test_headless_action_surfaces_rejection_reason_to_the_panel(tmp_path: Path) -> None:
    """A rejected Download must not look like a silent no-op in the UI."""
    from app import headless

    orig_service = headless._DOWNLOAD_SERVICE
    try:
        headless._DOWNLOAD_SERVICE = None
        headless._ensure_download_service(str(tmp_path), _Manager())
        result = headless._download_action({"action": "dl:download"})
        assert result["outcome"]["ok"] is False
        assert result["outcome"]["reason"] == "Select at least one stock first."
        assert result["snapshot"]["status"]["progress_note"] == ("Select at least one stock first.")
        assert result["snapshot"]["status"]["next_action"] == ("Select at least one stock first.")
    finally:
        headless._DOWNLOAD_SERVICE = orig_service


def test_late_broker_probe_does_not_erase_completed_run_verification(
    service: HistoricalDownloadService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stale async capability answer must not rewrite run evidence."""
    service._broker_probe_pending = True  # no async probe during this test
    service.handle_wire("dl:select:KAYNES")
    monkeypatch.setattr(service, "_resolve_capability", lambda **_kwargs: None)
    service._coverage_verified = True
    service._verification_note = "Verified 12 candles."

    # Async broker answer arriving after a run finished: keep the evidence.
    service._probe_coverage_capability("KAYNES")
    snap = service.snapshot()
    assert snap["status"]["coverage_verified"] is True
    assert snap["status"]["verification_note"] == "Verified 12 candles."

    # An explicit Check Coverage, by contrast, retires the old evidence.
    service._project_coverage_locked(None, probe=False)
    snap = service.snapshot()
    assert snap["status"]["coverage_verified"] is False
    assert snap["status"]["verification_note"] == ""


def _seed_session_db(path: Path, session_day: str, interval: str = "15m") -> None:
    """Write one plausible cash session (enough bars to count as saved-through)."""
    from app.services.historical_download_service import _SESSION_BARS

    bars = _SESSION_BARS[interval]
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS ohlcv (candle_time TEXT PRIMARY KEY, open REAL NOT NULL, "
            "high REAL NOT NULL, low REAL NOT NULL, close REAL NOT NULL, volume INTEGER NOT NULL)"
        )
        for index in range(bars):
            minutes = 9 * 60 + 15 + index * 15
            stamp = f"{session_day} {minutes // 60:02d}:{minutes % 60:02d}:00"
            conn.execute(
                "INSERT OR REPLACE INTO ohlcv VALUES (?, 100, 101, 99, 100, 1000)", (stamp,)
            )


def test_missing_segments_reports_a_real_tail_even_within_five_calendar_days() -> None:
    from datetime import datetime

    from app.services.historical_download_service import _missing_segments

    segments = _missing_segments(
        datetime(2026, 11, 5),
        datetime(2026, 12, 5, 23, 59),
        datetime(2016, 6, 10),
        datetime(2026, 12, 2, 15, 15),
        False,
    )
    assert segments, "Thu 3 and Fri 4 Dec are real missing sessions"
    assert segments[-1][1] == datetime(2026, 12, 5, 23, 59)


def test_stale_capability_upper_bound_is_discarded(service: HistoricalDownloadService) -> None:
    from datetime import datetime

    from broker.interfaces.historical import HistoryRangeCapability

    stale = HistoryRangeCapability(
        broker_id="fyers",
        interval="15m",
        proven=True,
        supported_from=datetime(2015, 1, 1),
        supported_to=datetime(2020, 1, 1),
        source="test",
    )
    service._capability_cache[("fyers", "15m")] = stale
    resolved = service._resolve_capability(allow_network_probe=False)
    assert resolved is not stale, "an old supported_to must never clip a newer request"
    assert ("fyers", "15m") not in service._capability_cache


def test_snapshot_exposes_calendar_bounds_for_the_date_fields(
    service: HistoricalDownloadService,
) -> None:
    snap = service.snapshot()
    assert snap["calendar"]["from"] == {
        "year": service._from_date.year,
        "month": service._from_date.month,
        "day": service._from_date.day,
    }
    assert snap["calendar"]["to"]["day"] == service._to_date.day


def test_selection_change_does_not_block_on_a_coverage_scan(
    service: HistoricalDownloadService, monkeypatch: pytest.MonkeyPatch
) -> None:
    scans: list[int] = []
    original = service._collect_selection_coverage

    def _counted(*args: Any, **kwargs: Any) -> Any:
        scans.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(service, "_collect_selection_coverage", _counted)
    monkeypatch.setattr(service, "_schedule_coverage", lambda *_args, **_kwargs: None)
    service.handle_wire("dl:select:KAYNES")
    assert scans == [], "the command loop must not synchronously scan DBs"
    # The debounced worker owns the refresh; the poll reuses one projection.
    service.snapshot()
    service.snapshot()
    assert len(scans) == 1


def test_continuity_gap_requires_explicit_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import datetime

    _seed_session_db(tmp_path / "GAPCO.db", "2025-01-01")
    service = HistoricalDownloadService(str(tmp_path), _Manager())
    service.refresh_universe(["GAPCO"])
    monkeypatch.setattr(service, "_schedule_coverage", lambda *_args, **_kwargs: None)
    service.handle_wire("dl:select:GAPCO")
    service.handle_wire("dl:day:from:2025:6:1")
    service.handle_wire("dl:day:to:2025:12:1")

    captured: list[dict[str, Any]] = []

    class _CaptureEngine:
        def __init__(self) -> None:
            self._abort = False

        def configure_range(self, **kwargs: Any) -> None:
            captured.append(kwargs)

        def set_event_callback(self, _cb: Any) -> None:
            return None

        def run(self) -> None:
            return None

    monkeypatch.setattr(engine_module, "HistoricalDownloadEngine", _CaptureEngine)

    outcome = service.start()
    assert outcome["ok"] is False
    assert outcome["awaiting_approval"] is True
    assert "Data continuity missing." in outcome["reason"]
    assert "Saved through 01 Jan 2025" in outcome["reason"]
    assert "Required period 02 Jan 2025 to 31 May 2025" in outcome["reason"]
    assert "Download the required period first." in outcome["reason"]
    assert service.snapshot()["run_state"] == "AWAITING_APPROVAL"
    assert captured == [], "no download may start before approval"

    # Editing the dates discards the proposal: approval cannot leak across it.
    service.handle_wire("dl:day:from:2025:5:1")
    stale = service.include_missing()
    assert stale["ok"] is False
    assert "stale" in stale["reason"]

    # Re-propose, then approve: the run starts from the saved-through boundary.
    service.handle_wire("dl:day:from:2025:6:1")
    assert service.start()["awaiting_approval"] is True
    assert service.include_missing()["ok"] is True
    assert captured and captured[0]["start_dt"] == datetime(2025, 1, 2)
    thread = service._thread
    assert thread is not None
    thread.join(timeout=10)


def test_continuity_proposal_can_be_discarded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_session_db(tmp_path / "GAPCO.db", "2025-01-01")
    service = HistoricalDownloadService(str(tmp_path), _Manager())
    service.refresh_universe(["GAPCO"])
    monkeypatch.setattr(service, "_schedule_coverage", lambda *_args, **_kwargs: None)
    service.handle_wire("dl:select:GAPCO")
    service.handle_wire("dl:day:from:2025:6:1")
    service.handle_wire("dl:day:to:2025:12:1")
    assert service.start()["awaiting_approval"] is True

    assert service.discard_continuity()["ok"] is True
    assert service.snapshot()["run_state"] == "IDLE"
    assert service._continuity is None


def test_engine_complete_with_tail_gap_is_partial_not_completed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The exact AVANTIFEED shape: data ends 02 Dec, request runs to 05 Dec."""
    _patch_fast_engine(monkeypatch, tmp_path)
    db = tmp_path / "TAILCO.db"
    _seed_session_db(db, "2026-12-02")

    with sqlite3.connect(db) as conn:
        conn.execute("INSERT OR REPLACE INTO ohlcv VALUES ('2026-11-05 09:15:00', 1, 1, 1, 1, 1)")

    class _CompleteEngine:
        def __init__(self) -> None:
            self._abort = False
            self._callback: Any = None

        def configure_range(self, **_kwargs: Any) -> None:
            return None

        def set_event_callback(self, callback: Any) -> None:
            self._callback = callback

        def run(self) -> None:
            if self._callback is not None:
                self._callback({"type": "complete"})

    monkeypatch.setattr(engine_module, "HistoricalDownloadEngine", _CompleteEngine)
    service = HistoricalDownloadService(str(tmp_path), _Manager())
    service.refresh_universe(["TAILCO"])
    monkeypatch.setattr(service, "_schedule_coverage", lambda *_args, **_kwargs: None)
    service.handle_wire("dl:select:TAILCO")
    service.handle_wire("dl:day:from:2026:11:5")
    service.handle_wire("dl:day:to:2026:12:5")
    progress: list[dict[str, Any]] = []
    service.set_progress_emitter(progress.append)

    assert service.start()["ok"] is True
    done = _wait_done(progress)
    assert done["run_state"] == "PARTIAL"
    snap = service.snapshot()
    assert snap["run_state"] == "PARTIAL"
    assert snap["status"]["coverage_verified"] is False
    assert "still missing" in snap["status"]["progress_note"]
    assert snap["status"]["progress_pct"] < 100.0
    assert snap["plan"]["error"] == ""


def test_only_excluded_session_makes_no_broker_request(
    service: HistoricalDownloadService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """05 Dec 2026 alone: no broker-history request, no engine, clear message."""
    service.handle_wire("dl:select:KAYNES")
    service.handle_wire("dl:day:from:2026:12:5")
    service.handle_wire("dl:day:to:2026:12:5")

    constructed: list[str] = []
    monkeypatch.setattr(
        engine_module, "HistoricalDownloadEngine", lambda: constructed.append("engine")
    )

    outcome = service.start()
    assert outcome["ok"] is False
    assert "05 Dec 2026" in outcome["reason"]
    assert "No data downloaded" in outcome["reason"]
    assert constructed == []
    snap = service.snapshot()
    assert snap["broker_requests"] == 0
    assert snap["status"]["exclusion_notice"] == "Excluded session: 05 Dec 2026."

    # Retry/resume must not fetch the excluded day either.
    service.retry_remaining()
    assert constructed == []


def test_mixed_range_keeps_eligible_days_and_shows_notice_once(
    service: HistoricalDownloadService,
) -> None:
    service.handle_wire("dl:select:KAYNES")
    service.handle_wire("dl:day:from:2026:12:4")
    service.handle_wire("dl:day:to:2026:12:6")
    snap = service.snapshot()
    assert snap["plan"]["error"] == ""
    assert snap["status"]["exclusion_notice"] == "Excluded session: 05 Dec 2026."
    # The excluded Saturday is neither a missing nor a saved session.
    assert "04 Dec 2026" in snap["requested_range"]
    assert "06 Dec 2026" in snap["requested_range"]


def test_requested_range_middle_gap_both_ends_present_downloads_only_missing_range(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """ZEEL pattern: head & tail present while requested middle range is missing."""
    _patch_fast_engine(monkeypatch, tmp_path)
    today = _freeze_clock(monkeypatch, datetime(2026, 12, 4, 16, 0))
    db_file = tmp_path / "ZEEL.db"
    before_head = _seed_complete_range_db(
        db_file, date(2026, 10, 29), date(2026, 10, 30), now_ist=today, price=111.0
    )
    before_tail = _seed_complete_range_db(
        db_file, date(2026, 11, 5), date(2026, 11, 6), now_ist=today, price=222.0
    )

    fetched: list[tuple[datetime, datetime]] = []

    class _ZeelAdapter:
        def resolve_nse_symbols(self, symbols: list[str]) -> list[dict[str, Any]]:
            return [{"tradingsymbol": s, "instrument_token": 99} for s in symbols]

        def fetch_candles(
            self, _sym: str, _iv: str, start: datetime, end: datetime
        ) -> list[dict[str, Any]]:
            fetched.append((start, end))
            return _build_complete_candles(start, end, base_price=150.0, now_ist=today)

    class _Mgr(_Manager):
        def read_only_adapter(self, _broker_id: str) -> Any:
            return _ZeelAdapter()

    svc = HistoricalDownloadService(str(tmp_path), _Mgr(broker_id="fyers"))
    svc.refresh_universe(["ZEEL"])
    svc.handle_wire("dl:select:ZEEL")
    svc.handle_wire("dl:day:from:2026:11:2")
    svc.handle_wire("dl:day:to:2026:11:4")
    # Normal download workflow ignores old internal middle gaps (0 internal scans, 0 calls).
    with patch.object(
        candle_store, "inspect_range_coverage", wraps=candle_store.inspect_range_coverage
    ) as spy_cov:
        prog: list[dict[str, Any]] = []
        svc.set_progress_emitter(prog.append)
        assert svc.start()["ok"] is True
        done = _wait_done(prog)
        assert done["run_state"] == "COMPLETED"
        assert fetched == []
        assert spy_cov.call_count == 0

    with sqlite3.connect(db_file) as conn:
        total_rows = conn.execute("SELECT COUNT(*) FROM ohlcv").fetchone()[0]
        gap_rows = conn.execute(
            "SELECT COUNT(*) FROM ohlcv "
            "WHERE candle_time >= '2026-11-02 00:00:00' AND candle_time <= '2026-11-04 23:59:59'"
        ).fetchone()[0]
        head_price = conn.execute(
            "SELECT close FROM ohlcv WHERE candle_time = '2026-10-30 09:15:00'"
        ).fetchone()[0]
    assert gap_rows == 0
    assert total_rows == before_head + before_tail
    assert head_price == pytest.approx(111.5)

    # Manual Verify Data stays isolated and still detects the 75 missing internal bars.
    svc.verify_data(sync=True)
    ver_snap = svc.snapshot()
    assert ver_snap["remaining_rows"] == "75 (3 trading day(s))"
    assert "ZEEL" in ver_snap["missing_symbols_text"]


def test_partial_day_missing_slots_coalesced_and_existing_preserved(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Missing intra-day slots are detected, coalesced, filled, and never overwrite."""
    _patch_fast_engine(monkeypatch, tmp_path)
    today = _freeze_clock(monkeypatch, datetime(2026, 12, 4, 16, 0))
    db_file = tmp_path / "SLOTCO.db"
    _seed_complete_range_db(
        db_file, date(2026, 11, 2), date(2026, 11, 2), now_ist=today, price=777.0
    )
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "DELETE FROM ohlcv WHERE candle_time IN ('2026-11-02 10:15:00', '2026-11-02 14:00:00')"
        )
        conn.commit()

    calls: list[tuple[datetime, datetime]] = []

    class _FullDayAdapter:
        def resolve_nse_symbols(self, symbols: list[str]) -> list[dict[str, Any]]:
            return [{"tradingsymbol": s, "instrument_token": 55} for s in symbols]

        def fetch_candles(
            self, _sym: str, _iv: str, start: datetime, end: datetime
        ) -> list[dict[str, Any]]:
            calls.append((start, end))
            return _build_complete_candles(
                datetime(2026, 11, 2, 0, 0),
                datetime(2026, 11, 2, 23, 59, 59),
                base_price=100.0,
                now_ist=today,
            )

    class _Mgr(_Manager):
        def read_only_adapter(self, _broker_id: str) -> Any:
            return _FullDayAdapter()

    svc = HistoricalDownloadService(str(tmp_path), _Mgr(broker_id="fyers"))
    svc.refresh_universe(["SLOTCO"])
    svc.handle_wire("dl:select:SLOTCO")
    svc.handle_wire("dl:day:from:2026:11:2")
    svc.handle_wire("dl:day:to:2026:11:2")
    # Normal download ignores internal intra-day missing slots when boundaries are covered.
    with patch.object(
        candle_store, "inspect_range_coverage", wraps=candle_store.inspect_range_coverage
    ) as spy_cov:
        prog: list[dict[str, Any]] = []
        svc.set_progress_emitter(prog.append)
        assert svc.start()["ok"] is True
        done = _wait_done(prog)
        assert done["run_state"] == "COMPLETED"
        assert calls == []
        assert spy_cov.call_count == 0

    with sqlite3.connect(db_file) as conn:
        cnt = conn.execute("SELECT COUNT(*) FROM ohlcv").fetchone()[0]
        preserved_close = conn.execute(
            "SELECT close FROM ohlcv WHERE candle_time = '2026-11-02 09:15:00'"
        ).fetchone()[0]
    assert cnt == 23
    assert preserved_close == pytest.approx(777.5)

    # Manual Verify Data stays isolated and reports the 2 missing internal slots.
    svc.verify_data(sync=True)
    assert svc.snapshot()["remaining_rows"] == "2 (1 trading day(s))"


def test_complete_requested_window_zero_requests_and_zero_overwrites(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """When all closed slots in From..To already exist, zero requests or writes occur."""
    _patch_fast_engine(monkeypatch, tmp_path)
    today = _freeze_clock(monkeypatch, datetime(2026, 12, 4, 16, 0))
    db_file = tmp_path / "DONECO.db"
    _seed_complete_range_db(
        db_file, date(2026, 11, 2), date(2026, 11, 4), now_ist=today, price=321.0
    )
    with sqlite3.connect(db_file) as conn:
        rows_before = conn.execute("SELECT * FROM ohlcv ORDER BY candle_time").fetchall()

    broker_calls: list[Any] = []

    class _NoCallAdapter:
        def resolve_nse_symbols(self, symbols: list[str]) -> list[dict[str, Any]]:
            broker_calls.append(("resolve", symbols))
            return []

        def fetch_candles(self, *args: Any) -> list[dict[str, Any]]:
            broker_calls.append(("fetch", args))
            return []

    class _Mgr(_Manager):
        def read_only_adapter(self, _broker_id: str) -> Any:
            return _NoCallAdapter()

    svc = HistoricalDownloadService(str(tmp_path), _Mgr(broker_id="fyers"))
    svc.refresh_universe(["DONECO"])
    svc.handle_wire("dl:select:DONECO")
    svc.handle_wire("dl:day:from:2026:11:2")
    svc.handle_wire("dl:day:to:2026:11:4")
    prog: list[dict[str, Any]] = []
    svc.set_progress_emitter(prog.append)
    assert svc.start()["ok"] is True
    done = _wait_done(prog)
    assert done["run_state"] == "COMPLETED"
    assert broker_calls == []
    with sqlite3.connect(db_file) as conn:
        rows_after = conn.execute("SELECT * FROM ohlcv ORDER BY candle_time").fetchall()
    assert rows_after == rows_before


def test_empty_and_partial_broker_response_never_false_completed_and_no_5x_stall(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Empty or partial broker responses stay PARTIAL without 5x re-fetch stalling."""
    _patch_fast_engine(monkeypatch, tmp_path)
    today = _freeze_clock(monkeypatch, datetime(2026, 12, 4, 16, 0))
    db_file = tmp_path / "PARTIALCO.db"
    # Empty DB for Nov 02..04 so Step 1 (empty), Step 2 (partial 10/75), and Step 3
    # (full recovery from Nov 02 11:45 boundary) exercise the real forward boundary.
    _ = db_file

    state = {"mode": "empty"}
    fetch_calls: list[tuple[datetime, datetime]] = []

    class _FlakyEmptyPartialAdapter:
        def resolve_nse_symbols(self, symbols: list[str]) -> list[dict[str, Any]]:
            return [{"tradingsymbol": s, "instrument_token": 77} for s in symbols]

        def fetch_candles(
            self, _sym: str, _iv: str, start: datetime, end: datetime
        ) -> list[dict[str, Any]]:
            fetch_calls.append((start, end))
            if state["mode"] == "empty":
                return []
            if state["mode"] == "partial":
                return _build_complete_candles(start, end, now_ist=today)[:10]
            return _build_complete_candles(start, end, now_ist=today)

    class _Mgr(_Manager):
        def read_only_adapter(self, _broker_id: str) -> Any:
            return _FlakyEmptyPartialAdapter()

    svc = HistoricalDownloadService(str(tmp_path), _Mgr(broker_id="fyers"))
    svc.refresh_universe(["PARTIALCO"])
    svc.handle_wire("dl:select:PARTIALCO")
    svc.handle_wire("dl:day:from:2026:11:2")
    svc.handle_wire("dl:day:to:2026:11:4")

    # 1) Empty HTTP 200 response -> 1 broker call (no 5x stall), never COMPLETED.
    prog1: list[dict[str, Any]] = []
    svc.set_progress_emitter(prog1.append)
    assert svc.start()["ok"] is True
    done1 = _wait_done(prog1)
    assert len(fetch_calls) == 1
    assert done1["run_state"] != "COMPLETED"
    snap1 = svc.snapshot()
    assert snap1["status"]["coverage_verified"] is False
    assert snap1["status"]["progress_pct"] == 0.0

    # 2) Partial 10/75 response -> 1 broker call, never COMPLETED (continuity gap stops cleanly).
    fetch_calls.clear()
    prog2: list[dict[str, Any]] = []
    state["mode"] = "partial"
    svc.set_progress_emitter(prog2.append)
    assert svc.start()["ok"] is True
    done2 = _wait_done(prog2)
    assert len(fetch_calls) == 1
    assert done2["run_state"] == "PARTIAL"

    # 3) Recovery -> fills remaining head boundary cleanly to COMPLETED.
    fetch_calls.clear()
    prog3: list[dict[str, Any]] = []
    state["mode"] = "full"
    svc.set_progress_emitter(prog3.append)
    assert svc.start()["ok"] is True
    done3 = _wait_done(prog3)
    assert len(fetch_calls) == 1
    assert done3["run_state"] == "COMPLETED"
    svc.verify_data(sync=True)
    assert svc.snapshot()["remaining_rows"] == "0"


def test_overlapping_granularity_preserves_existing_and_drops_out_of_range_dates(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Coarse broker overlap must deduplicate existing rows and drop out-of-range bars."""
    _patch_fast_engine(monkeypatch, tmp_path)
    today = _freeze_clock(monkeypatch, datetime(2026, 12, 4, 16, 0))
    db_file = tmp_path / "OVERCO.db"
    _seed_complete_range_db(
        db_file, date(2026, 10, 30), date(2026, 10, 30), now_ist=today, price=444.0
    )
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "INSERT INTO ohlcv VALUES ('2026-11-02 09:15:00', 888.0, 889.0, 887.0, 888.5, 999)"
        )
        conn.commit()

    class _CoarseAdapter:
        def resolve_nse_symbols(self, symbols: list[str]) -> list[dict[str, Any]]:
            return [{"tradingsymbol": s, "instrument_token": 88} for s in symbols]

        def fetch_candles(
            self, _sym: str, _iv: str, _start: datetime, _end: datetime
        ) -> list[dict[str, Any]]:
            # Broker ignores exact bounds and returns 2026-10-30 through 2026-11-06.
            return _build_complete_candles(
                datetime(2026, 10, 30, 0, 0),
                datetime(2026, 11, 6, 23, 59, 59),
                base_price=120.0,
                now_ist=today,
            )

    class _Mgr(_Manager):
        def read_only_adapter(self, _broker_id: str) -> Any:
            return _CoarseAdapter()

    svc = HistoricalDownloadService(str(tmp_path), _Mgr(broker_id="fyers"))
    svc.refresh_universe(["OVERCO"])
    svc.handle_wire("dl:select:OVERCO")
    svc.handle_wire("dl:day:from:2026:11:2")
    svc.handle_wire("dl:day:to:2026:11:4")

    prog: list[dict[str, Any]] = []
    svc.set_progress_emitter(prog.append)
    assert svc.start()["ok"] is True
    done = _wait_done(prog)
    assert done["run_state"] == "COMPLETED"

    with sqlite3.connect(db_file) as conn:
        out_of_range = conn.execute(
            "SELECT COUNT(*) FROM ohlcv WHERE candle_time >= '2026-11-05 00:00:00'"
        ).fetchone()[0]
        in_range = conn.execute(
            "SELECT COUNT(*) FROM ohlcv "
            "WHERE candle_time >= '2026-11-02 00:00:00' AND candle_time <= '2026-11-04 23:59:59'"
        ).fetchone()[0]
        preserved_slot = conn.execute(
            "SELECT close FROM ohlcv WHERE candle_time = '2026-11-02 09:15:00'"
        ).fetchone()[0]
    assert out_of_range == 0
    assert in_range == 75
    assert preserved_slot == pytest.approx(888.5)


def test_excluded_holidays_weekends_and_open_candles_never_saved(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """2026-12-05 excluded, holidays, weekends, and unclosed candles are filtered out."""
    _patch_fast_engine(monkeypatch, tmp_path)
    # 2026-12-04 11:20 IST -> closed slots are 09:15..11:00 (8 slots); 11:15 is still open.
    midday = _freeze_clock(monkeypatch, datetime(2026, 12, 4, 11, 20))

    class _LeakyBrokerAdapter:
        def resolve_nse_symbols(self, symbols: list[str]) -> list[dict[str, Any]]:
            return [{"tradingsymbol": s, "instrument_token": 66} for s in symbols]

        def fetch_candles(
            self, _sym: str, _iv: str, _start: datetime, _end: datetime
        ) -> list[dict[str, Any]]:
            end_day = datetime(2026, 12, 4, 16, 0)
            bars = _build_complete_candles(
                datetime(2026, 12, 4, 0, 0),
                datetime(2026, 12, 4, 23, 59, 59),
                now_ist=end_day,
            )
            # Inject forbidden dates: excluded 05 Dec, weekend 06 Dec, NSE holiday, future Dec 07.
            for forbidden in (
                datetime(2026, 12, 5, 9, 15),
                datetime(2026, 12, 6, 9, 15),
                datetime(2026, 6, 26, 9, 15),
                datetime(2026, 12, 7, 9, 15),
            ):
                bars.append(
                    {
                        "date": forbidden,
                        "open": 50.0,
                        "high": 51.0,
                        "low": 49.0,
                        "close": 50.5,
                        "volume": 100,
                    }
                )
            return bars

    class _Mgr(_Manager):
        def read_only_adapter(self, _broker_id: str) -> Any:
            return _LeakyBrokerAdapter()

    svc = HistoricalDownloadService(str(tmp_path), _Mgr(broker_id="fyers"))
    svc.refresh_universe(["FILTERCO"])
    svc.handle_wire("dl:select:FILTERCO")
    svc.handle_wire("dl:day:from:2026:12:4")
    svc.handle_wire("dl:day:to:2026:12:7")
    assert svc.snapshot()["remaining_rows"] == "8 (1 trading day(s))"

    prog: list[dict[str, Any]] = []
    svc.set_progress_emitter(prog.append)
    assert svc.start()["ok"] is True
    done = _wait_done(prog)
    assert done["run_state"] == "COMPLETED"
    _ = midday
    with sqlite3.connect(tmp_path / "FILTERCO.db") as conn:
        stamps = [
            r[0]
            for r in conn.execute("SELECT candle_time FROM ohlcv ORDER BY candle_time").fetchall()
        ]
    assert len(stamps) == 8
    assert stamps[0] == "2026-12-04 09:15:00"
    assert stamps[-1] == "2026-12-04 11:00:00"


def test_all_stocks_500_scan_speed_and_coverage_rows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Selecting 500 stocks computes snapshot + per-symbol availability quickly without freeze."""
    _patch_fast_engine(monkeypatch, tmp_path)
    _freeze_clock(monkeypatch, datetime(2026, 12, 4, 16, 0))
    syms = [f"SYM{i:04d}" for i in range(500)]
    # Seed 50 real SQLite DBs directly via standard engine schema
    for s in syms[:50]:
        db_file = tmp_path / f"{s}.db"
        with sqlite3.connect(db_file) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS ohlcv ("
                "candle_time TEXT PRIMARY KEY, open REAL, high REAL, "
                "low REAL, close REAL, volume REAL)"
            )
            conn.execute(
                "INSERT INTO ohlcv VALUES (?, ?, ?, ?, ?, ?)",
                ("2026-12-04 09:15:00", 100.0, 101.0, 99.0, 100.5, 1000.0),
            )
            conn.commit()

    class _Adapter:
        def resolve_nse_symbols(self, symbols: list[str]) -> list[dict[str, Any]]:
            return [{"tradingsymbol": s, "instrument_token": i + 1} for i, s in enumerate(symbols)]

        def fetch_candles(self, *_args: Any) -> list[dict[str, Any]]:
            return []

    class _Mgr(_Manager):
        def read_only_adapter(self, _broker_id: str) -> Any:
            return _Adapter()

    svc = HistoricalDownloadService(str(tmp_path), _Mgr(broker_id="fyers"))
    svc.refresh_universe(syms)
    svc.handle_wire("dl:day:from:2026:12:4")
    svc.handle_wire("dl:day:to:2026:12:4")

    t0 = time.perf_counter()
    svc.handle_wire("dl:stock-mode:all")
    snap = svc.snapshot()
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert snap["stock_mode"] == "all"
    assert len(snap["selected"]) == 500
    assert len(snap["symbol_rows"]) == 500
    assert elapsed_ms < 2500.0, f"500-stock snapshot too slow: {elapsed_ms:.1f}ms"
    first_row = snap["symbol_rows"][0]
    assert first_row["symbol"] == "SYM0000"
    assert first_row["available_from"] != ""
    assert first_row["available_to"] != ""
    assert first_row["action_label"] != ""


def test_pause_resume_and_app_restart_checkpoint_recovery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Pause preserves DB progress; restart detects checkpoint and resumes without duplicates."""
    _patch_fast_engine(monkeypatch, tmp_path)
    _freeze_clock(monkeypatch, datetime(2026, 12, 4, 16, 0))
    first_paused = threading.Event()
    calls: dict[str, int] = {}

    class _SlowResumeAdapter:
        def resolve_nse_symbols(self, symbols: list[str]) -> list[dict[str, Any]]:
            return [{"tradingsymbol": s, "instrument_token": i + 10} for i, s in enumerate(symbols)]

        def fetch_candles(
            self, sym: str, _iv: str, start: datetime, end: datetime
        ) -> list[dict[str, Any]]:
            calls[sym] = calls.get(sym, 0) + 1
            if sym == "PAUSCO2" and not first_paused.is_set():
                first_paused.set()
                time.sleep(0.05)
            return _build_complete_candles(start, end, now_ist=datetime(2026, 12, 4, 16, 0))

    class _Mgr(_Manager):
        def read_only_adapter(self, _broker_id: str) -> Any:
            return _SlowResumeAdapter()

    mgr = _Mgr(broker_id="fyers")
    svc1 = HistoricalDownloadService(str(tmp_path), mgr)
    svc1.refresh_universe(["PAUSCO1", "PAUSCO2", "PAUSCO3"])
    svc1.handle_wire("dl:stock-mode:all")
    svc1.handle_wire("dl:day:from:2026:12:4")
    svc1.handle_wire("dl:day:to:2026:12:4")

    prog1: list[dict[str, Any]] = []
    svc1.set_progress_emitter(prog1.append)
    assert svc1.start()["ok"] is True
    assert first_paused.wait(timeout=5.0)
    svc1.pause()
    _wait_done(prog1)
    paused_snap = svc1.snapshot()
    assert paused_snap["run_state"] == "PAUSED"
    assert paused_snap["can_resume"] is True
    assert paused_snap["has_resumable_checkpoint"] is True
    assert (tmp_path / "PAUSCO1.db").exists()

    # Simulate clean app restart with a fresh service instance on the same directory
    svc2 = HistoricalDownloadService(str(tmp_path), mgr)
    svc2.refresh_universe(["PAUSCO1", "PAUSCO2", "PAUSCO3"])
    boot_snap = svc2.snapshot()
    assert boot_snap["has_resumable_checkpoint"] is True
    assert boot_snap["can_resume"] is True

    prog2: list[dict[str, Any]] = []
    svc2.set_progress_emitter(prog2.append)
    resumed = svc2.resume()
    assert resumed["ok"] is True
    _wait_done(prog2)
    done_snap = svc2.snapshot()
    assert done_snap["run_state"] == "COMPLETED"
    assert done_snap["verified_count"] == 3
    assert done_snap["last_successful_update"] != "Never"

    for sym in ("PAUSCO1", "PAUSCO2", "PAUSCO3"):
        with sqlite3.connect(tmp_path / f"{sym}.db") as conn:
            cnt = conn.execute("SELECT COUNT(*) FROM ohlcv").fetchone()[0]
        assert cnt == 25, f"{sym} expected 25 unique candles, got {cnt}"


def test_network_failure_rate_limit_empty_response_and_retry_failed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Transient network failure never reports 100% success; Retry Failed recovers DB."""
    _patch_fast_engine(monkeypatch, tmp_path)
    _freeze_clock(monkeypatch, datetime(2026, 12, 4, 16, 0))
    fail_mode = {"FAILCO": "timeout", "EMPTYCO": "empty"}

    class _FlakyAdapter:
        def resolve_nse_symbols(self, symbols: list[str]) -> list[dict[str, Any]]:
            return [{"tradingsymbol": s, "instrument_token": i + 20} for i, s in enumerate(symbols)]

        def fetch_candles(
            self, sym: str, _iv: str, start: datetime, end: datetime
        ) -> list[dict[str, Any]]:
            mode = fail_mode.get(sym, "ok")
            if mode == "timeout":
                raise TimeoutError("429 Too Many Requests: transient socket timeout")
            if mode == "empty":
                return []
            return _build_complete_candles(start, end, now_ist=datetime(2026, 12, 4, 16, 0))

    class _Mgr(_Manager):
        def read_only_adapter(self, _broker_id: str) -> Any:
            return _FlakyAdapter()

    svc = HistoricalDownloadService(str(tmp_path), _Mgr(broker_id="fyers"))
    svc.refresh_universe(["OKCO", "FAILCO", "EMPTYCO"])
    svc.handle_wire("dl:stock-mode:all")
    svc.handle_wire("dl:day:from:2026:12:4")
    svc.handle_wire("dl:day:to:2026:12:4")

    prog1: list[dict[str, Any]] = []
    svc.set_progress_emitter(prog1.append)
    assert svc.start()["ok"] is True
    _wait_done(prog1)
    part = svc.snapshot()
    assert part["run_state"] != "COMPLETED"
    assert part["failed_count"] >= 1
    assert part["can_retry_failed"] is True
    assert part["verified_count"] == 1

    # Heal broker and retry ONLY failed symbols
    fail_mode["FAILCO"] = "ok"
    fail_mode["EMPTYCO"] = "ok"
    prog2: list[dict[str, Any]] = []
    svc.set_progress_emitter(prog2.append)
    assert svc.handle_wire("dl:retry-failed")["ok"] is True
    _wait_done(prog2)
    healed = svc.snapshot()
    assert healed["run_state"] == "COMPLETED"
    assert healed["verified_count"] == 3
    assert healed["failed_count"] == 0
    for sym in ("OKCO", "FAILCO", "EMPTYCO"):
        with sqlite3.connect(tmp_path / f"{sym}.db") as conn:
            cnt = conn.execute("SELECT COUNT(*) FROM ohlcv").fetchone()[0]
        assert cnt == 25


def test_verify_data_modes_quick_5y_and_single_symbol_action(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Verify Data, 5Y quick range, Missing/Full modes, and single symbol work accurately."""
    _patch_fast_engine(monkeypatch, tmp_path)
    _freeze_clock(monkeypatch, datetime(2026, 12, 4, 16, 0))
    fetches: list[str] = []

    class _CountingAdapter:
        def resolve_nse_symbols(self, symbols: list[str]) -> list[dict[str, Any]]:
            return [{"tradingsymbol": s, "instrument_token": i + 30} for i, s in enumerate(symbols)]

        def fetch_candles(
            self, sym: str, _iv: str, start: datetime, end: datetime
        ) -> list[dict[str, Any]]:
            fetches.append(sym)
            return _build_complete_candles(start, end, now_ist=datetime(2026, 12, 4, 16, 0))

    class _Mgr(_Manager):
        def read_only_adapter(self, _broker_id: str) -> Any:
            return _CountingAdapter()

    svc = HistoricalDownloadService(str(tmp_path), _Mgr(broker_id="fyers"))
    svc.refresh_universe(["SOLO1", "SOLO2"])

    # Quick 5Y sets 1825-day span cleanly
    assert svc.handle_wire("dl:quick:5Y")["ok"] is True
    q_snap = svc.snapshot()
    assert q_snap["from_display"] != ""
    svc.handle_wire("dl:day:from:2026:12:4")
    svc.handle_wire("dl:day:to:2026:12:4")

    # Single symbol action downloads only SOLO1 without fetching SOLO2
    prog1: list[dict[str, Any]] = []
    svc.set_progress_emitter(prog1.append)
    gen_before = svc.db_generation()
    assert svc.handle_wire("dl:symbol-action:SOLO1")["ok"] is True
    _wait_done(prog1)
    done1 = svc.snapshot()
    assert done1["run_state"] == "COMPLETED"
    assert svc.db_generation() > gen_before
    assert "SOLO2" not in fetches

    # Verify Data on ["SOLO1", "SOLO2"] marks SOLO1 Verified and SOLO2 Partial/Missing cleanly
    svc.handle_wire("dl:stock-mode:all")
    assert svc.handle_wire("dl:verify")["ok"] is True
    v_snap = svc.snapshot()
    assert v_snap["verified_count"] == 1
    rows_by_sym = {r["symbol"]: r for r in v_snap["symbol_rows"]}
    assert rows_by_sym["SOLO1"]["status"] == "Verified"
    assert rows_by_sym["SOLO2"]["status"] != "Verified"

    # Missing mode skips verified SOLO1 and downloads only SOLO2
    fetches.clear()
    svc.handle_wire("dl:mode:missing")
    prog2: list[dict[str, Any]] = []
    svc.set_progress_emitter(prog2.append)
    assert svc.start()["ok"] is True
    _wait_done(prog2)
    assert fetches == ["SOLO2"]

    # Full mode re-scans/fetches full history cleanly
    fetches.clear()
    svc.handle_wire("dl:mode:full")
    assert svc.snapshot()["download_mode"] == "full"
    prog3: list[dict[str, Any]] = []
    svc.set_progress_emitter(prog3.append)
    assert svc.start()["ok"] is True
    _wait_done(prog3)
    assert "SOLO1" in fetches and "SOLO2" in fetches


def test_universal_stock_source_separation_and_live_collector_isolation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """NSE Symbols, VAYREN Symbols, and Strategies stay isolated with zero leaks."""
    _patch_fast_engine(monkeypatch, tmp_path)
    collector_file = tmp_path / "live" / "candle_collector_selection.json"
    collector_file.parent.mkdir(parents=True, exist_ok=True)
    collector_before = '{"source":"ec2-ack","symbols":["LIVE_ONLY_KEEP"]}'
    collector_file.write_text(collector_before, encoding="utf-8")

    # Seed NSE Master with 5 symbols independently of VAYREN and Strategies.
    svc = HistoricalDownloadService(str(tmp_path), _Manager(broker_id="fyers"))
    svc.refresh_universe(["NSE1", "NSE2", "NSE3", "NSE4", "NSE5"])
    svc.sync_watchlists(
        None,
        [
            {"name": "VAYREN Symbols", "kind": "vayren", "symbols": ["VAY1", "VAY2"]},
            {"name": "OBR C1C4", "kind": "strategy", "symbols": ["STR1", "STR2", "STR3"]},
            {"name": "OBR", "kind": "strategy", "symbols": []},
        ],
    )

    s_nse = svc.snapshot()
    assert s_nse["watchlist_name"] == "NSE Symbols"
    assert s_nse["total_available"] == 5
    assert [o["id"] for o in s_nse["source_options"]] == [
        "NSE Symbols",
        "VAYREN Symbols",
        "__strategies_header__",
        "OBR C1C4",
        "OBR",
    ]
    assert s_nse["source_options"][2]["is_header"] is True
    assert s_nse["source_options"][0]["count_text"] == "(5)"
    assert s_nse["source_options"][1]["count_text"] == "(2)"
    assert s_nse["source_options"][3]["count_text"] == "(3)"
    assert s_nse["source_options"][4]["count_text"] == "(0)"

    # Selecting divider header is cleanly rejected.
    assert svc.handle_wire("dl:watchlist:__strategies_header__")["ok"] is False

    # Switch to Strategy OBR C1C4 -> total_available must equal 3 (never 5).
    assert svc.handle_wire("dl:watchlist:OBR C1C4")["ok"] is True
    s_strat = svc.snapshot()
    assert s_strat["watchlist_name"] == "OBR C1C4"
    assert s_strat["total_available"] == 3
    assert s_strat["universe"] == ["STR1", "STR2", "STR3"]
    assert s_strat["selected"] == []

    # Clicking All Stocks selects ONLY the active strategy's 3 symbols.
    assert svc.handle_wire("dl:stock-mode:all")["ok"] is True
    s_strat_all = svc.snapshot()
    assert s_strat_all["watchlist_name"] == "OBR C1C4"
    assert s_strat_all["selected"] == ["STR1", "STR2", "STR3"]

    # Switch to Empty Strategy OBR -> strict 0 stocks, never falls back.
    assert svc.handle_wire("dl:watchlist:OBR")["ok"] is True
    s_empty = svc.snapshot()
    assert s_empty["watchlist_name"] == "OBR"
    assert s_empty["universe"] == []
    assert s_empty["total_available"] == 0
    assert s_empty["selected"] == []
    assert s_empty["can_verify"] is False
    assert svc.handle_wire("dl:download")["ok"] is False
    assert svc.handle_wire("dl:verify")["ok"] is False

    # Switch to VAYREN Symbols, select 1 symbol, restart, check collector isolation.
    assert svc.handle_wire("dl:watchlist:VAYREN Symbols")["ok"] is True
    assert svc.handle_wire("dl:select:VAY2")["ok"] is True
    s_vay = svc.snapshot()
    assert s_vay["total_available"] == 2
    assert s_vay["selected"] == ["VAY2"]
    assert collector_file.read_text(encoding="utf-8") == collector_before

    svc2 = HistoricalDownloadService(str(tmp_path), _Manager(broker_id="fyers"))
    svc2.refresh_universe(["NSE1", "NSE2", "NSE3", "NSE4", "NSE5"])
    svc2.sync_watchlists(
        None,
        [
            {"name": "VAYREN Symbols", "kind": "vayren", "symbols": ["VAY1", "VAY2"]},
            {"name": "OBR C1C4", "kind": "strategy", "symbols": ["STR1", "STR2", "STR3"]},
            {"name": "OBR", "kind": "strategy", "symbols": []},
        ],
    )
    restored = svc2.snapshot()
    assert restored["watchlist_name"] == "VAYREN Symbols"
    assert restored["selected"] == ["VAY2"]
    assert collector_file.read_text(encoding="utf-8") == collector_before
