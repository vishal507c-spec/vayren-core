"""Validation tests for the upgraded Historical Download Engine (Cases A-F,
boundary-only scanning, strict continuity, incoming candle validation,
HTTP 422 classification, multi-stock isolation, and false 95% progress fix).

All tests use isolated temporary SQLite databases and simulated brokers.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from data import historical_download_engine as eng
from data.download_broker_adapter import BrokerValidationError, classify_broker_error
from data.nse_calendar import get_smart_nse_calendar


def _create_db(
    path: Path,
    bars: list[tuple[str, float, float, float, float, int]],
    *,
    listing_start: str | None = None,
) -> None:
    conn = sqlite3.connect(str(path))
    conn.execute(
        "CREATE TABLE ohlcv (candle_time TEXT PRIMARY KEY, open REAL, high REAL, "
        "low REAL, close REAL, volume INTEGER)"
    )
    conn.execute(
        "CREATE TABLE non_trading (date_str TEXT NOT NULL, interval TEXT NOT NULL, "
        "confirmed_at TEXT NOT NULL, reason TEXT NOT NULL DEFAULT 'API_CONFIRMED_NO_DATA', "
        "before_count INTEGER, expected_count INTEGER, PRIMARY KEY (date_str, interval))"
    )
    conn.execute(
        "CREATE TABLE history_boundaries (boundary_type TEXT PRIMARY KEY, "
        "boundary_date TEXT NOT NULL, verified INTEGER NOT NULL DEFAULT 1, "
        "verified_at TEXT NOT NULL)"
    )
    if bars:
        conn.executemany("INSERT INTO ohlcv VALUES (?,?,?,?,?,?)", bars)
    if listing_start is not None:
        conn.execute(
            "INSERT INTO history_boundaries VALUES ('LISTING_START', ?, 1, '2026-12-20 00:00:00')",
            (listing_start,),
        )
    conn.commit()
    conn.close()


def _day_bars(
    day_iso: str, *, count: int = 25, start_hm: tuple[int, int] = (9, 15)
) -> list[tuple[str, float, float, float, float, int]]:
    rows: list[tuple[str, float, float, float, float, int]] = []
    start_min = start_hm[0] * 60 + start_hm[1]
    for i in range(count):
        m = start_min + 15 * i
        rows.append((f"{day_iso} {m // 60:02d}:{m % 60:02d}:00", 100.0, 102.0, 99.0, 101.0, 1000))
    return rows


def test_cases_a_through_f_boundary_scan_ignores_old_internal_gaps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(eng, "DATA_FOLDER", str(tmp_path))
    fixed_now = datetime(2026, 12, 20, 10, 0, tzinfo=eng.IST)
    monkeypatch.setattr(eng, "ist_now", lambda: fixed_now)
    scanner = eng.DatabaseScanner()

    # Case A: Empty / missing DB -> NOT_STARTED
    si_empty = scanner._scan_one(
        "EMPTY",
        "15minute",
        requested_start=datetime(2026, 12, 1),
        requested_end=datetime(2026, 12, 18, 23, 59, 59),
    )
    assert si_empty.state == eng.DLState.NOT_STARTED

    # Case B: Requested boundaries saved (even with old internal gap in 2017!) -> DOWNLOAD_COMPLETE
    bars_with_old_gap = (
        _day_bars("2016-12-22")
        + _day_bars("2017-07-10", count=12, start_hm=(12, 30))
        + _day_bars("2026-12-18")
    )
    _create_db(tmp_path / "COMPLETE.db", bars_with_old_gap)
    si_complete = scanner._scan_one(
        "COMPLETE",
        "15minute",
        requested_start=datetime(2016, 12, 22),
        requested_end=datetime(2026, 12, 18, 23, 59, 59),
    )
    assert si_complete.state == eng.DLState.DOWNLOAD_COMPLETE
    assert si_complete.missing_ranges == ()

    # Case C: Missing historical beginning (even 1 trading day -> no 5-day tolerance!)
    _create_db(
        tmp_path / "HEAD.db",
        _day_bars("2026-12-15")
        + _day_bars("2026-12-16")
        + _day_bars("2026-12-17")
        + _day_bars("2026-12-18"),
    )
    si_head = scanner._scan_one(
        "HEAD",
        "15minute",
        requested_start=datetime(2026, 12, 14),  # just 1 trading day earlier!
        requested_end=datetime(2026, 12, 18, 23, 59, 59),
    )
    assert si_head.state == eng.DLState.PARTIAL_DOWNLOAD
    assert si_head.missing_head is True
    assert si_head.missing_tail is False

    # Case C with verified LISTING_START skips head extension.
    _create_db(
        tmp_path / "LISTED.db",
        _day_bars("2026-12-15")
        + _day_bars("2026-12-16")
        + _day_bars("2026-12-17")
        + _day_bars("2026-12-18"),
        listing_start="2026-12-15",
    )
    si_listed = scanner._scan_one(
        "LISTED",
        "15minute",
        requested_start=datetime(2026, 12, 14),
        requested_end=datetime(2026, 12, 18, 23, 59, 59),
    )
    assert si_listed.state == eng.DLState.DOWNLOAD_COMPLETE
    assert si_listed.listing_start_verified is True

    # Case D + F: Old 2017/2019/2023 internal gaps ignored; only latest data after Dec 15 queued!
    bars_tail = _day_bars("2016-12-22") + _day_bars("2026-12-15")
    _create_db(tmp_path / "TAIL.db", bars_tail)
    si_tail = scanner._scan_one(
        "TAIL",
        "15minute",
        requested_start=datetime(2016, 12, 22),
        requested_end=datetime(2026, 12, 20, 23, 59, 59),
    )
    assert si_tail.state == eng.DLState.PARTIAL_DOWNLOAD
    assert si_tail.missing_head is False
    assert si_tail.missing_tail is True
    assert len(si_tail.missing_ranges) == 1
    assert si_tail.missing_ranges[0][0].date() == datetime(2026, 12, 16).date()

    # Case E: Both beginning and latest missing -> head queued first, then tail!
    _create_db(tmp_path / "BOTH.db", _day_bars("2026-12-15"))
    si_both = scanner._scan_one(
        "BOTH",
        "15minute",
        requested_start=datetime(2026, 12, 14),
        requested_end=datetime(2026, 12, 18, 23, 59, 59),
    )
    assert si_both.missing_head is True
    assert si_both.missing_tail is True
    assert si_both.missing_ranges[0][0].date() == datetime(2026, 12, 14).date()
    assert si_both.missing_ranges[1][0].date() == datetime(2026, 12, 16).date()


def test_single_eligible_candle_missing_at_latest_boundary_detected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(eng, "DATA_FOLDER", str(tmp_path))
    monkeypatch.setattr(eng, "ist_now", lambda: datetime(2026, 12, 20, 10, 0, tzinfo=eng.IST))
    # 24 of 25 bars saved on 2026-12-18 (missing only 15:15:00!)
    _create_db(tmp_path / "ONEBAR.db", _day_bars("2026-12-18", count=24))
    si = eng.DatabaseScanner()._scan_one(
        "ONEBAR",
        "15minute",
        requested_start=datetime(2026, 12, 18),
        requested_end=datetime(2026, 12, 18, 23, 59, 59),
    )
    assert si.state == eng.DLState.PARTIAL_DOWNLOAD
    assert si.missing_tail is True
    assert si.missing_ranges[0][0] == datetime(2026, 12, 18, 15, 15)


def test_validate_incoming_continuity_gap_order_dupes_ohlcv_and_holidays() -> None:
    # 1) Missing 09:45 -> commits only continuous prefix [09:15, 09:30], holds back [10:00, 10:15].
    raw = [
        {
            "date": datetime(2026, 12, 18, 10, 15),
            "open": 102.0,
            "high": 103.0,
            "low": 101.0,
            "close": 102.5,
            "volume": 100,
        },
        {
            "date": datetime(2026, 12, 18, 9, 15),
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.5,
            "volume": 100,
        },
        {
            "date": datetime(2026, 12, 18, 9, 30),
            "open": 100.5,
            "high": 102.0,
            "low": 100.0,
            "close": 101.5,
            "volume": 100,
        },
        {
            "date": datetime(2026, 12, 18, 9, 30),
            "open": 100.5,
            "high": 102.0,
            "low": 100.0,
            "close": 101.8,
            "volume": 150,
        },  # dupe (latest wins)
        {
            "date": datetime(2026, 12, 18, 10, 0),
            "open": 101.0,
            "high": 102.0,
            "low": 100.0,
            "close": 101.5,
            "volume": 100,
        },
        {
            "date": datetime(2026, 12, 18, 10, 30),
            "open": -1.0,
            "high": 10.0,
            "low": -2.0,
            "close": 5.0,
            "volume": 100,
        },  # invalid OHLCV
    ]
    prefix, held, gap = eng.validate_incoming_continuity(
        raw,
        expected_start=datetime(2026, 12, 18, 9, 15),
        expected_end=datetime(2026, 12, 18, 15, 30),
        now_ist=datetime(2026, 12, 20, 10, 0),
    )
    assert [c["date"] for c in prefix] == [
        datetime(2026, 12, 18, 9, 15),
        datetime(2026, 12, 18, 9, 30),
    ]
    assert prefix[1]["close"] == 101.8  # deduplicated: latest statement won
    assert [c["date"] for c in held] == [
        datetime(2026, 12, 18, 10, 0),
        datetime(2026, 12, 18, 10, 15),
    ]
    assert gap == "2026-12-18 09:45:00"

    # 2) Friday 15:15 -> Monday 09:15 (weekend skipped cleanly, NO false gap!).
    fri_mon = [
        {
            "date": datetime(2026, 12, 11, 15, 15),
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.5,
            "volume": 100,
        },
        {
            "date": datetime(2026, 12, 14, 9, 15),
            "open": 100.5,
            "high": 102.0,
            "low": 100.0,
            "close": 101.0,
            "volume": 100,
        },
    ]
    p2, h2, g2 = eng.validate_incoming_continuity(fri_mon, now_ist=datetime(2026, 12, 20, 10, 0))
    assert len(p2) == 2 and h2 == [] and g2 is None

    # 3) Holiday spanning Thu 2026-12-24 15:15 -> Mon 2026-12-28 09:15 (Christmas Fri 25 skipped!).
    hol_span = [
        {
            "date": datetime(2026, 12, 24, 15, 15),
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.5,
            "volume": 100,
        },
        {
            "date": datetime(2026, 12, 28, 9, 15),
            "open": 100.5,
            "high": 102.0,
            "low": 100.0,
            "close": 101.0,
            "volume": 100,
        },
    ]
    p3, h3, g3 = eng.validate_incoming_continuity(hol_span, now_ist=datetime(2026, 12, 29, 10, 0))
    assert len(p3) == 2 and h3 == [] and g3 is None


def test_forward_sweep_commits_prefix_only_and_stops_on_unresolved_gap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(eng, "DATA_FOLDER", str(tmp_path))
    monkeypatch.setattr(eng, "CHUNK_DELAY_MIN", 0.0)
    monkeypatch.setattr(eng, "CHUNK_DELAY_MAX", 0.0)
    monkeypatch.setattr(eng._throttle, "wait", lambda *_a, **_kw: True)
    monkeypatch.setattr(eng, "ist_now", lambda: datetime(2026, 12, 20, 10, 0, tzinfo=eng.IST))

    db_file = tmp_path / "GAPSYM.db"
    cdb = eng.CandleDB(str(db_file))
    cdb.connect()

    class _GapKite:
        calls = 0

        def instruments(self, exchange: str = "NSE"):
            _ = exchange
            return []

        def historical_data(self, *_args: Any, **_kwargs: Any):
            self.calls += 1
            return [
                {
                    "date": datetime(2026, 12, 18, 9, 15),
                    "open": 100.0,
                    "high": 101.0,
                    "low": 99.0,
                    "close": 100.5,
                    "volume": 100,
                },
                {
                    "date": datetime(2026, 12, 18, 9, 30),
                    "open": 100.5,
                    "high": 101.5,
                    "low": 100.0,
                    "close": 101.0,
                    "volume": 100,
                },
                # 09:45 missing!
                {
                    "date": datetime(2026, 12, 18, 10, 0),
                    "open": 101.0,
                    "high": 102.0,
                    "low": 100.5,
                    "close": 101.5,
                    "volume": 100,
                },
                {
                    "date": datetime(2026, 12, 18, 10, 15),
                    "open": 101.5,
                    "high": 102.5,
                    "low": 101.0,
                    "close": 102.0,
                    "volume": 100,
                },
            ]

    kite = _GapKite()
    fetcher = eng.FetchEngine(kite)
    ok, inserted, _all_zero = eng.forward_sweep(
        fetcher,
        cdb,
        1,
        "GAPSYM",
        "15minute",
        datetime(2026, 12, 18, 9, 15),
        datetime(2026, 12, 18, 10, 30),
        is_head_sweep=False,
    )
    assert ok is False
    assert inserted == 2
    assert fetcher.last_failure_reason == "incoming_continuity_gap"
    assert kite.calls == 3  # initial + 2 bounded retries
    # Only continuous prefix [09:15, 09:30] exists; disconnected [10:00, 10:15] NOT saved!
    saved = cdb.boundary_day_slots("2026-12-18")
    assert saved == {"09:15:00", "09:30:00"}
    cdb.close()


def test_http_422_classification_distinguishes_validation_from_date_range() -> None:
    generic_422 = BrokerValidationError("Invalid input (HTTP 422)", http_status=422)
    cat_generic, *_ = classify_broker_error(RuntimeError("Invalid input (HTTP 422)"))
    assert cat_generic == "VALIDATION_ERROR"

    cat_range, *_ = classify_broker_error(RuntimeError("Invalid date range (HTTP 422)"))
    assert cat_range == "INVALID_DATE_RANGE"

    cat_sym, *_ = classify_broker_error(RuntimeError("Invalid symbol XYZ (HTTP 422)"))
    assert cat_sym == "UNSUPPORTED_SYMBOL"

    cat_auth, *_ = classify_broker_error(RuntimeError("Session expired (HTTP 401)"))
    assert cat_auth == "AUTHENTICATION"

    cat_429, *_ = classify_broker_error(RuntimeError("Rate limit exceeded (HTTP 429)"))
    assert cat_429 == "RATE_LIMIT"

    assert generic_422.http_status == 422


def test_no_false_95_progress_on_failed_symbol_and_continuity_approval_msg(
    tmp_path: Path,
) -> None:
    from app.services.historical_download_service import HistoricalDownloadService

    class _FakeBrokerMgr:
        def snapshot(self) -> dict[str, Any]:
            return {"active_broker": "fyers"}

        def is_connected(self, _bid: str) -> bool:
            return True

        def get_session_snapshot(self, _bid: str) -> dict[str, Any]:
            return {"state": "CONNECTED", "auth_valid": True}

    svc = HistoricalDownloadService(data_dir=str(tmp_path), broker_manager=_FakeBrokerMgr())
    svc._run_symbols = ["ADANIENSOL"]
    svc._run_state = "RUNNING"
    svc._completed_symbols = set()
    svc._failed_symbols = []
    svc._chunk_pct = 50.0
    svc._on_engine_event(
        {
            "type": "chunk_aborted",
            "symbol": "ADANIENSOL",
            "from_date": "2017-07-10",
            "to_date": "2017-07-10",
            "reason": "validation_error",
            "message": "Invalid input (HTTP 422)",
        }
    )
    assert "ADANIENSOL" in svc._failed_symbols
    assert svc._overall_pct == 0.0
    assert svc._status["progress_pct"] == 0.0
    assert svc._symbol_states["ADANIENSOL"]["progress"] == "0%"

    # Exact continuity approval message when Jan-Feb/Mar saved and Oct requested.
    db_file = tmp_path / "CONTSYM.db"
    bars = []
    cur = datetime(2026, 1, 1)
    cal = get_smart_nse_calendar()
    while cur.date() <= datetime(2026, 3, 1).date():
        if cal.is_trading_day(cur):
            bars.extend(_day_bars(cur.strftime("%Y-%m-%d")))
        cur += timedelta(days=1)
    _create_db(db_file, bars)

    svc._from_date = datetime(2026, 10, 1).date()
    svc._to_date = datetime(2026, 12, 20).date()
    svc._interval = "15m"
    proposal = svc._continuity_proposal(["CONTSYM"])
    assert proposal is not None
    assert "Data continuity missing." in proposal["summary"]
    assert "Saved through" in proposal["summary"]
    assert "Download the required period first." in proposal["summary"]
    assert proposal["proposed_from"] == "2026-02-28"


def test_healthy_existing_candles_never_overwritten_on_duplicate_commit(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "SAFE.db"
    _create_db(
        db_file,
        [
            ("2026-12-18 09:15:00", 100.0, 105.0, 99.0, 103.0, 5000),
            ("2026-12-18 09:30:00", 103.0, 106.0, 102.0, 104.0, 3000),
        ],
    )
    cdb = eng.CandleDB(str(db_file))
    cdb.connect()
    inserted = cdb.commit_chunk(
        [
            {
                "date": datetime(2026, 12, 18, 9, 15),
                "open": 999.0,
                "high": 999.0,
                "low": 999.0,
                "close": 999.0,
                "volume": 1,
            }
        ]
    )
    assert inserted == 0
    assert cdb._conn is not None
    row = cdb._conn.execute(
        "SELECT open, high, low, close, volume FROM ohlcv WHERE candle_time='2026-12-18 09:15:00'"
    ).fetchone()
    assert row is not None
    assert tuple(row) == (100.0, 105.0, 99.0, 103.0, 5000)
    cdb.close()


def test_probe_capability_exception_is_logged_not_silently_swallowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(eng, "DATA_FOLDER", str(tmp_path))
    monkeypatch.setattr(eng, "ist_now", lambda: datetime(2026, 12, 20, 10, 0, tzinfo=eng.IST))

    class _ProbeFailKite:
        broker_id = "FYERS"

        def history_capability(self, *_a: Any, **_kw: Any):
            raise RuntimeError("simulated probe failure")

        def instruments(self, exchange: str = "NSE"):
            _ = exchange
            return [{"tradingsymbol": "AAA", "instrument_token": 1, "exchange": "NSE"}]

        def historical_data(self, *_a: Any, **_kw: Any):
            return []

    class _FakeAuth:
        def get_kite(self, symbols=None):
            _ = symbols
            return _ProbeFailKite()

    import csv

    sym_csv = tmp_path / "symbols.csv"
    with sym_csv.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["trading_symbol", "interval"])
        w.writerow(["AAA", "15minute"])
    monkeypatch.setattr(eng, "SYMBOLS_CSV", str(sym_csv))
    monkeypatch.setattr(eng, "LOCK_FILE", str(tmp_path / "hist.lock"))
    monkeypatch.setattr(eng, "is_market_open", lambda: False)
    monkeypatch.setattr(eng, "CHUNK_DELAY_MIN", 0.0)
    monkeypatch.setattr(eng, "CHUNK_DELAY_MAX", 0.0)
    monkeypatch.setattr(eng._throttle, "wait", lambda *_a, **_kw: True)

    with caplog.at_level("WARNING"):
        engine = eng.HistoricalDownloadEngine()
        engine._auth = _FakeAuth()  # type: ignore[assignment]
        engine._requested_start_dt = datetime(2026, 12, 18)
        engine._requested_end_dt = datetime(2026, 12, 18, 23, 59, 59)
        with patch.object(eng, "cleanup_candle_dbs") as mock_cleanup:
            engine.run()
            assert mock_cleanup.call_count == 0
    assert any("capability probe failed" in r.message for r in caplog.records)


def test_normal_download_retry_and_restart_never_invoke_internal_gap_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Normal Start, Retry, and Restart paths must make 0 inspect_range_coverage calls."""
    from data import candle_store as cs

    monkeypatch.setattr(eng, "DATA_FOLDER", str(tmp_path))
    monkeypatch.setattr(eng, "ist_now", lambda: datetime(2026, 12, 20, 10, 0, tzinfo=eng.IST))
    monkeypatch.setattr(eng, "is_market_open", lambda: False)
    monkeypatch.setattr(eng, "CHUNK_DELAY_MIN", 0.0)
    monkeypatch.setattr(eng, "CHUNK_DELAY_MAX", 0.0)
    monkeypatch.setattr(eng._throttle, "wait", lambda *_a, **_kw: True)

    _create_db(tmp_path / "NOSCAN.db", _day_bars("2026-12-15") + _day_bars("2026-12-18"))
    # Delete an internal slot on 2026-12-15 — normal downloads must IGNORE it.
    conn = sqlite3.connect(str(tmp_path / "NOSCAN.db"))
    conn.execute("DELETE FROM ohlcv WHERE candle_time = '2026-12-15 10:15:00'")
    conn.commit()
    conn.close()

    import csv

    sym_csv = tmp_path / "symbols.csv"
    with sym_csv.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["trading_symbol", "interval"])
        w.writerow(["NOSCAN", "15minute"])
    monkeypatch.setattr(eng, "SYMBOLS_CSV", str(sym_csv))
    monkeypatch.setattr(eng, "LOCK_FILE", str(tmp_path / "hist.lock"))

    class _NoCallKite:
        broker_id = "FYERS"
        calls = 0

        def instruments(self, exchange: str = "NSE"):
            _ = exchange
            return [{"tradingsymbol": "NOSCAN", "instrument_token": 1, "exchange": "NSE"}]

        def historical_data(self, *_a: Any, **_kw: Any):
            self.calls += 1
            return []

    kite = _NoCallKite()

    class _FakeAuth:
        def get_kite(self, symbols=None):
            _ = symbols
            return kite

    with patch.object(cs, "inspect_range_coverage", wraps=cs.inspect_range_coverage) as spy:
        for _ in range(2):  # Initial run + Restart run
            engine = eng.HistoricalDownloadEngine()
            engine._auth = _FakeAuth()  # type: ignore[assignment]
            engine._requested_start_dt = datetime(2026, 12, 15)
            engine._requested_end_dt = datetime(2026, 12, 18, 23, 59, 59)
            engine.run()
        assert spy.call_count == 0
        assert kite.calls == 0
