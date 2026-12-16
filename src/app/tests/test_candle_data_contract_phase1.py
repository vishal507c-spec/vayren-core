"""Phase 1 canonical historical + live candle data contract tests (tmp fixtures only).

Covers all 8 Phase 1 verification rules without touching production DBs,
live broker subscriptions, orders, EC2, or GitHub:
1. Prefixed/plain supported symbol mapping.
2. Exchange/segment collision and unknown symbol rejection.
3. Timezone (IST) and session-aligned interval boundaries + calendar parity.
4. Base -> derived interval aggregation (no relabeling or downsampling).
5. Duplicate keys, correction policy, and fail-closed OHLCV quality.
6. Open/forming candles excluded from closed history.
7. Exact 2026-12-05 exclusion vs special sessions and adjacent dates.
8. Local vs EC2 source clarity and stock-selection / draft isolation.
"""

from __future__ import annotations

import json
import math
import sqlite3
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from app.headless import _lab_store_symbol
from app.services.candle_sync_service import sync_candles
from app.services.historical_download_service import HistoricalDownloadService
from app.services.lab_universe_service import LabUniverseService
from app.services.live_trading_service import LiveTradingService
from app.services.market_data_service import MarketDataError, MarketDataService
from app.services.session_recovery import (
    HistoricalRecoveryError,
    expected_completed_session_intervals,
    fetch_and_validate_session_candles,
)
from app.services.session_recovery import (
    is_trading_day as recovery_is_trading_day,
)
from data import historical_download_engine
from data.candle_policy import EXCLUDED_SESSIONS, is_excluded
from data.candle_store import (
    detect_store_ambiguities,
    inspect_store_interval,
    latest_candle,
    normalize_store_symbol,
    store_path,
    write_candles,
)
from data.download_schema_compat import ensure_download_schema
from data.settings import NSE_HOLIDAYS, NSE_SPECIAL_SESSIONS, DownloadSettings
from execution.events import CandleEvent
from execution.market_data.broker_feed import BrokerFeedProvider, _normalize_venue_stamp
from execution.market_data.sqlite_tail import SqliteTailProvider
from execution.recovery import backfill_candle_gap
from execution.recovery import is_trading_day as exec_is_trading_day
from market import SymbolRepository
from strategy.instrument_master import MIN_PLAUSIBLE_EQUITIES, refresh_catalog
from strategy.instrument_registry import get_instrument_registry, reset_instrument_registry
from strategy.universe_store import StrategyUniverseStore

IST = ZoneInfo("Asia/Kolkata")


def _ist_epoch(stamp: str) -> int:
    return int(datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").replace(tzinfo=IST).timestamp())


def _seed_raw_db(db_path: Path, rows: list[tuple[Any, ...]]) -> None:
    con = sqlite3.connect(str(db_path))
    try:
        con.execute(
            "CREATE TABLE IF NOT EXISTS ohlcv ("
            "candle_time TEXT PRIMARY KEY, open REAL, high REAL,"
            " low REAL, close REAL, volume INTEGER)"
        )
        con.executemany(
            "INSERT OR REPLACE INTO ohlcv(candle_time, open, high, low, close, volume) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            rows,
        )
        con.commit()
    finally:
        con.close()


class _FakeSyncManager:
    def __init__(self, adapter: Any) -> None:
        self._adapter = adapter

    def snapshot(self) -> dict[str, str]:
        return {"active_broker": "fyers"}

    def read_only_adapter(self, _broker_id: str) -> Any:
        return self._adapter


class _RecordingHistoryAdapter:
    def __init__(self, rows_by_symbol: dict[str, list[tuple]]) -> None:
        self.rows_by_symbol = rows_by_symbol
        self.calls: list[tuple[str, str, int, int]] = []

    def history(self, symbol: str, resolution: str, start: int, end: int) -> list[tuple]:
        self.calls.append((symbol, str(resolution), int(start), int(end)))
        key = symbol.split(":")[-1].upper()
        return list(self.rows_by_symbol.get(symbol, self.rows_by_symbol.get(key, [])))


class _DummyQuoteFace:
    def __init__(self) -> None:
        self.subscribed: list[str] = []
        self.quotes: list[dict[str, Any]] = []

    def connect(self) -> None:
        pass

    def disconnect(self) -> None:
        pass

    def subscribe(self, symbols: tuple[str, ...]) -> None:
        self.subscribed.extend(symbols)

    def unsubscribe(self, symbols: tuple[str, ...]) -> None:
        for sym in symbols:
            if sym in self.subscribed:
                self.subscribed.remove(sym)

    def poll(self) -> list[dict[str, Any]]:
        out = list(self.quotes)
        self.quotes.clear()
        return out

    def health(self) -> tuple[bool, str]:
        return True, "ok"

    def close(self) -> None:
        pass


# ── 1. Prefixed / plain supported symbol mapping ─────────────────────────────


def test_prefixed_and_plain_nse_symbols_share_store_contract(tmp_path: Path) -> None:
    reset_instrument_registry()
    get_instrument_registry().register_display("NSE:KAYNES")

    assert normalize_store_symbol("KAYNES") == "KAYNES"
    assert normalize_store_symbol("nse:kaynes") == "KAYNES"
    assert normalize_store_symbol("NSE:EQUITY:KAYNES") == "KAYNES"
    assert normalize_store_symbol("BAJAJ-AUTO") == "BAJAJ-AUTO"
    assert normalize_store_symbol("M&M") == "M&M"
    assert normalize_store_symbol("ARE&M") == "ARE&M"
    assert store_path(tmp_path, "NSE:KAYNES") == tmp_path / "KAYNES.db"

    now_dt = datetime(2026, 10, 28, 10, 20, tzinfo=IST)
    ep_0915 = _ist_epoch("2026-10-28 09:15:00")
    ep_0930 = _ist_epoch("2026-10-28 09:30:00")
    ep_0945 = _ist_epoch("2026-10-28 09:45:00")
    ep_1000 = _ist_epoch("2026-10-28 10:00:00")
    adapter = _RecordingHistoryAdapter(
        {
            "NSE:KAYNES": [
                (ep_0915, 100.0, 105.0, 99.0, 102.0, 1500),
                (ep_0930, 102.0, 105.5, 100.0, 103.0, 1200),
                (ep_0945, 103.0, 106.0, 101.0, 104.0, 1800),
                (ep_1000, 104.0, 107.0, 102.0, 105.0, 1400),
            ]
        }
    )

    bars, report = fetch_and_validate_session_candles(
        adapter, "NSE:KAYNES", "30m", now_dt=now_dt, data_dir=tmp_path
    )
    assert report.status == "SUCCESS"
    assert adapter.calls[0][1] == "15"  # fetched 15m base, never 30m
    assert [b.timestamp for b in bars] == ["2026-10-28 09:15:00", "2026-10-28 09:45:00"]
    assert all(b.bar_size == "30m" for b in bars)
    assert (tmp_path / "KAYNES.db").is_file()
    assert not (tmp_path / "NSEKAYNES.db").exists()

    # Second call derives 30m from local 15m KAYNES.db with zero network requests.
    cached_bars, cached_report = fetch_and_validate_session_candles(
        adapter, "NSE:KAYNES", "30m", now_dt=now_dt, data_dir=tmp_path
    )
    assert cached_report.status == "SUCCESS"
    assert len(cached_bars) == 2
    assert len(adapter.calls) == 1

    repo = SymbolRepository(tmp_path)
    for ref in ("KAYNES", "NSE:KAYNES", "NSE:EQUITY:KAYNES", "NSE:KAYNES-EQ"):
        loaded_base = repo.get_candles(ref, None)
        assert [b.timestamp for b in loaded_base] == [
            "2026-10-28 09:15:00",
            "2026-10-28 09:30:00",
            "2026-10-28 09:45:00",
            "2026-10-28 10:00:00",
        ]
        loaded_30m = repo.get_candles_timeframe(ref, "30m", None)
        assert [b.timestamp for b in loaded_30m] == [
            "2026-10-28 09:15:00",
            "2026-10-28 09:45:00",
        ]

    bare, err = _lab_store_symbol("NSE:KAYNES", tmp_path)
    assert (bare, err) == ("KAYNES", "")


# ── 2. Exchange / segment collision and unknown symbol rejection ─────────────


def test_exchange_segment_collision_and_unknown_symbol_fail_closed(tmp_path: Path) -> None:
    reset_instrument_registry()
    write_candles(
        tmp_path,
        "RELIANCE",
        [
            (_ist_epoch("2026-10-28 09:15:00"), 100.0, 102.0, 99.0, 101.0, 100),
            (_ist_epoch("2026-10-29 09:15:00"), 101.0, 103.0, 100.0, 102.0, 120),
        ],
    )
    repo = SymbolRepository(tmp_path)
    mds = MarketDataService(tmp_path)

    for bad_ref in ("BSE:RELIANCE", "NFO:RELIANCE", "NSE:FNO:RELIANCE", "NSE:", ":::"):
        with pytest.raises(ValueError):
            store_path(tmp_path, bad_ref)
        with pytest.raises(ValueError):
            repo.get_candles(bad_ref, None)
        with pytest.raises(HistoricalRecoveryError):
            fetch_and_validate_session_candles(
                _RecordingHistoryAdapter({}),
                bad_ref,
                "30m",
                now_dt=datetime(2026, 10, 28, 10, 0, tzinfo=IST),
                data_dir=tmp_path,
            )
        assert mds.get_previous_close(bad_ref, as_of="2026-10-29") is None

    sync_report = sync_candles(
        str(tmp_path),
        ["BSE:RELIANCE", "NSE:FNO:RELIANCE"],
        _FakeSyncManager(_RecordingHistoryAdapter({})),
        now_epoch=_ist_epoch("2026-10-29 16:00:00"),
    )
    assert sync_report["written_total"] == 0
    assert all(r["status"] == "FAILED" for r in sync_report["results"])

    # Valid NSE previous close resolves without collision.
    assert mds.get_previous_close("NSE:RELIANCE", as_of="2026-10-29") == 101.0
    assert mds.get_previous_close("NSE:RELIANCE-EQ", as_of="2026-10-29") == 101.0

    # Unknown symbol fails cleanly in readers.
    with pytest.raises(MarketDataError, match="No database found"):
        mds.get_bars("UNKNOWNCO")
    assert repo.get_candles("UNKNOWNCO", None) == []

    # BrokerFeedProvider refuses cross-exchange RELIANCE quotes.
    face = _DummyQuoteFace()
    feed = BrokerFeedProvider(face, "30m", clock=lambda: float(_ist_epoch("2026-10-28 09:20:00")))
    feed.open(("NSE:RELIANCE",), "30m")
    face.quotes = [
        {"symbol": "BSE:RELIANCE", "price": 9999.0, "timestamp": _ist_epoch("2026-10-28 09:20:00")},
        {
            "symbol": "NSE:RELIANCE-EQ",
            "price": 100.0,
            "timestamp": _ist_epoch("2026-10-28 09:20:00"),
        },
        {
            "symbol": "NSE:RELIANCE-EQ",
            "price": 101.0,
            "timestamp": _ist_epoch("2026-10-28 09:46:00"),
        },
    ]
    emitted = feed.poll()
    assert len(emitted) == 1
    assert isinstance(emitted[0], CandleEvent)
    assert emitted[0].close == 100.0  # BSE tick never entered NSE bucket


# ── 3. Timezone and session-aligned boundaries ───────────────────────────────


def test_timezone_session_alignment_and_calendar_parity(tmp_path: Path) -> None:
    utc_open_epoch = int(datetime(2026, 10, 28, 3, 45, tzinfo=UTC).timestamp())
    write_candles(tmp_path, "TZCO", [(utc_open_epoch, 100.0, 102.0, 99.0, 101.0, 500)])
    latest = latest_candle(tmp_path, "TZCO")
    assert latest is not None
    assert latest["candle_time"] == "2026-10-28 09:15:00"
    assert _normalize_venue_stamp("2026-10-28T03:45:00Z") == "2026-10-28 09:15:00"

    settings = DownloadSettings(data_dir=tmp_path)
    assert (settings.market_open_h, settings.market_open_m) == (9, 15)
    assert (settings.market_close_h, settings.market_close_m) == (15, 40)
    assert set(NSE_HOLIDAYS) == historical_download_engine.NSE_HOLIDAYS
    assert "2026-11-10" in historical_download_engine.NSE_HOLIDAYS
    assert "2026-11-09" not in historical_download_engine.NSE_HOLIDAYS

    # Special Muhurat trading session (Sunday 2026-11-08, NSE/CMTR/76941):
    # Actual Normal CTS open: 14:20 IST (CAS close 15:15; Non-CAS close 15:30).
    assert "2026-11-08" in NSE_SPECIAL_SESSIONS
    nov08_spec = NSE_SPECIAL_SESSIONS["2026-11-08"][0]
    assert nov08_spec["start"] == "14:20"
    assert nov08_spec["end"] == "15:30"
    assert nov08_spec["cas_end"] == "15:15"
    assert "NSE/CMTR/76941" in nov08_spec["circular_ref"]
    assert recovery_is_trading_day(date(2026, 11, 8))
    assert exec_is_trading_day(
        date(2026, 11, 8), holidays=NSE_HOLIDAYS, special_sessions=NSE_SPECIAL_SESSIONS
    )
    assert not recovery_is_trading_day(date(2026, 11, 10))  # Balipratipada holiday
    assert recovery_is_trading_day(date(2026, 11, 9))  # regular Monday

    # Before 14:20 actual open -> 0 intervals (14:15 candle label never makes pre-open live).
    assert (
        expected_completed_session_intervals(datetime(2026, 11, 8, 14, 18, tzinfo=IST), "15m") == []
    )
    # Incomplete 14:15 candle at 14:25 -> still 0 completed intervals.
    assert (
        expected_completed_session_intervals(datetime(2026, 11, 8, 14, 25, tzinfo=IST), "15m") == []
    )
    # Completed 30m bucket at 14:50 IST -> clock-aligned (14:15, 14:45).
    muhurat_windows = expected_completed_session_intervals(
        datetime(2026, 11, 8, 14, 50, tzinfo=IST), "30m"
    )
    assert len(muhurat_windows) == 1
    assert muhurat_windows[0][0].strftime("%H:%M") == "14:15"
    assert muhurat_windows[0][1].strftime("%H:%M") == "14:45"
    # Post-session Non-CAS (5 slots) vs CAS (4 slots); other providers not assumed.
    assert [
        w[0].strftime("%H:%M")
        for w in expected_completed_session_intervals(
            datetime(2026, 11, 8, 15, 35, tzinfo=IST),
            "15m",
            security_category="NON_CAS",
        )
    ] == ["14:15", "14:30", "14:45", "15:00", "15:15"]
    assert [
        w[0].strftime("%H:%M")
        for w in expected_completed_session_intervals(
            datetime(2026, 11, 8, 15, 35, tzinfo=IST),
            "15m",
            security_category="CAS",
        )
    ] == ["14:15", "14:30", "14:45", "15:00"]
    assert (
        expected_completed_session_intervals(
            datetime(2026, 11, 8, 15, 35, tzinfo=IST), "15m", provider="OTHER"
        )
        == []
    )

    # Recovery accepts valid 14:15 candle at 14:31 IST and rejects pre/post/open bars.
    nov08_adapter = _RecordingHistoryAdapter(
        {
            "ZEEL": [
                (_ist_epoch("2026-11-08 14:00:00"), 67.0, 68.0, 66.5, 67.5, 100),
                (_ist_epoch("2026-11-08 14:15:00"), 68.0, 68.4, 67.03, 67.79, 4373200),
                (_ist_epoch("2026-11-08 14:30:00"), 67.76, 68.28, 67.76, 68.09, 2492845),
                (_ist_epoch("2026-11-08 15:30:00"), 69.0, 69.5, 68.5, 69.1, 100),
            ]
        }
    )
    rec_bars, rec_report = fetch_and_validate_session_candles(
        nov08_adapter,
        "ZEEL",
        "15m",
        now_dt=datetime(2026, 11, 8, 14, 31, tzinfo=IST),
        security_category="NON_CAS",
        fail_fast=True,
    )
    assert rec_report.status == "SUCCESS"
    assert [b.timestamp for b in rec_bars] == ["2026-11-08 14:15:00"]

    # Unverified / rolled-forward future special session must fail explicitly, not guess.
    fake_special = {
        **NSE_SPECIAL_SESSIONS,
        "2027-10-29": (dict(NSE_SPECIAL_SESSIONS["2026-11-08"][0]),),  # stale 2026-11-08 date
    }
    monkeypatch_mod = pytest.MonkeyPatch()
    try:
        monkeypatch_mod.setattr("data.settings.NSE_SPECIAL_SESSIONS", fake_special)
        _u_bars, u_report = fetch_and_validate_session_candles(
            nov08_adapter,
            "ZEEL",
            "15m",
            now_dt=datetime(2027, 10, 29, 14, 35, tzinfo=IST),
            fail_fast=False,
        )
        assert u_report.status == "FAILED"
        assert "Unverified special session" in u_report.detail
    finally:
        monkeypatch_mod.undo()

    # Official NSE holiday blocks backfill when calendar is passed.
    assert (
        backfill_candle_gap(
            _RecordingHistoryAdapter({}),
            "KAYNES",
            "30m",
            "2026-11-09 15:15:00",
            now_dt=datetime(2026, 11, 10, 11, 0, tzinfo=IST),
            holidays=NSE_HOLIDAYS,
        )
        == ()
    )


# ── 4. Base -> derived candle convention ─────────────────────────────────────


def test_base_to_derived_interval_aggregation_parity(tmp_path: Path) -> None:
    write_candles(
        tmp_path,
        "DERIV",
        [
            (_ist_epoch("2026-10-28 09:15:00"), 100.0, 103.0, 99.0, 101.0, 100),
            (_ist_epoch("2026-10-28 09:30:00"), 101.0, 106.0, 100.0, 105.0, 200),
            (_ist_epoch("2026-10-28 09:45:00"), 105.0, 108.0, 104.0, 107.0, 300),
            (_ist_epoch("2026-10-28 10:00:00"), 107.0, 109.0, 102.0, 103.0, 400),
        ],
    )
    mds = MarketDataService(tmp_path)
    repo = SymbolRepository(tmp_path)

    assert mds.base_timeframe("DERIV") == "15m"
    mds_30m = mds.get_bars("DERIV", "30m")
    repo_30m = repo.get_candles_timeframe("DERIV", "30m", None)

    assert (
        [b.timestamp for b in mds_30m]
        == [b.timestamp for b in repo_30m]
        == [
            "2026-10-28 09:15:00",
            "2026-10-28 09:45:00",
        ]
    )
    assert (mds_30m[0].open, mds_30m[0].high, mds_30m[0].low, mds_30m[0].close) == (
        100.0,
        106.0,
        99.0,
        105.0,
    )
    assert mds_30m[0].volume == 300
    assert (repo_30m[0].open, repo_30m[0].high, repo_30m[0].low, repo_30m[0].close) == (
        100.0,
        106.0,
        99.0,
        105.0,
    )

    with pytest.raises(MarketDataError, match="Unsupported timeframe"):
        mds.get_bars("DERIV", "5m")
    assert repo.get_candles_timeframe("DERIV", "5m", None) == []
    with pytest.raises(MarketDataError, match="Unsupported timeframe"):
        mds.get_bars("DERIV", "20m")
    assert repo.get_candles_timeframe("DERIV", "20m", None) == []


# ── 5. Duplicate key, correction policy, and fail-closed OHLCV quality ───────


def test_duplicate_correction_policy_and_strict_ohlcv_quality(tmp_path: Path) -> None:
    ep1 = _ist_epoch("2026-10-28 09:15:00")
    ep2 = _ist_epoch("2026-10-28 09:30:00")

    # candle_store keeps latest duplicate and rejects corrupt OHLC / negative volume,
    # while accepting zero volume and a large valid price move (+80%).
    report = write_candles(
        tmp_path,
        "QUALCO",
        [
            (ep1, 100.0, 105.0, 99.0, 102.0, 0),  # valid 0-volume
            (ep1, 100.0, 185.0, 99.0, 180.0, 0),  # duplicate: latest wins + big move
            (ep2, 100.0, 99.0, 95.0, 98.0, 10),  # corrupt: high < open
            (ep2, 100.0, 105.0, 95.0, 102.0, -5),  # corrupt: negative volume
        ],
    )
    assert report.written == 1
    assert report.duplicates == 1
    assert report.rejected == 2
    latest = latest_candle(tmp_path, "QUALCO")
    assert latest is not None and latest["close"] == 180.0 and latest["volume"] == 0

    # Legacy CandleDB: INSERT OR IGNORE (first wins), rejects corrupt OHLC & negative vol.
    cdb = historical_download_engine.CandleDB(str(tmp_path / "ENGINECO.db"))
    cdb.connect()
    try:
        rows = cdb._build_ohlcv_rows(
            [
                {
                    "date": datetime(2026, 10, 28, 9, 15),
                    "open": 100.0,
                    "high": 105.0,
                    "low": 99.0,
                    "close": 101.0,
                    "volume": 0,
                },
                {
                    "date": datetime(2026, 10, 28, 9, 30),
                    "open": 100.0,
                    "high": 98.0,
                    "low": 95.0,
                    "close": 96.0,
                    "volume": 10,
                },
                {
                    "date": datetime(2026, 10, 28, 9, 45),
                    "open": 100.0,
                    "high": 105.0,
                    "low": 95.0,
                    "close": 101.0,
                    "volume": -10,
                },
                {
                    "date": datetime(2026, 10, 28, 10, 0),
                    "open": math.nan,
                    "high": 105.0,
                    "low": 95.0,
                    "close": 101.0,
                    "volume": 10,
                },
            ]
        )
        assert len(rows) == 1
        assert (
            cdb.commit_chunk(
                [
                    {
                        "date": datetime(2026, 10, 28, 9, 15),
                        "open": 100.0,
                        "high": 105.0,
                        "low": 99.0,
                        "close": 101.0,
                        "volume": 0,
                    }
                ]
            )
            == 1
        )
        assert (
            cdb.commit_chunk(
                [
                    {
                        "date": datetime(2026, 10, 28, 9, 15),
                        "open": 999.0,
                        "high": 1000.0,
                        "low": 998.0,
                        "close": 999.0,
                        "volume": 10,
                    }
                ]
            )
            == 0
        )  # INSERT OR IGNORE preserves first
    finally:
        cdb.close()

    # Readers NEVER auto-correct high < close or negative volume in SQLite rows.
    _seed_raw_db(
        tmp_path / "RAWCO.db",
        [
            ("2026-10-28 09:15:00", 100.0, 185.0, 99.0, 180.0, 0),  # valid 0-vol & +80%
            ("2026-10-28 09:30:00", 180.0, 184.0, 178.0, 181.0, 10),  # valid 2nd 15m bar
            ("2026-10-28 09:45:00", 100.0, 102.0, 99.0, 105.0, 100),  # corrupt: high < close
            ("2026-10-28 10:00:00", 100.0, 105.0, 101.0, 103.0, 100),  # corrupt: low > open
            ("2026-10-28 10:15:00", 100.0, 105.0, 95.0, 102.0, -25),  # corrupt: neg vol
            ("2026-10-28 10:30:00", 100.0, math.inf, 95.0, 102.0, 10),  # corrupt: inf
        ],
    )
    mds = MarketDataService(tmp_path)
    repo = SymbolRepository(tmp_path)
    assert [b.timestamp for b in mds.get_bars("RAWCO")] == [
        "2026-10-28 09:15:00",
        "2026-10-28 09:30:00",
    ]
    assert [b.timestamp for b in repo.get_candles("RAWCO", None)] == [
        "2026-10-28 09:15:00",
        "2026-10-28 09:30:00",
    ]

    # Backfill ignores corrupt rows & deduplicates repeated timestamps.
    backfilled = backfill_candle_gap(
        _RecordingHistoryAdapter(
            {
                "KAYNES": [
                    (ep1, 100.0, 105.0, 99.0, 102.0, 50),
                    (ep1, 100.0, 106.0, 99.0, 103.0, 75),  # duplicate: latest wins
                    (ep2, 100.0, 98.0, 95.0, 96.0, 10),  # high < open
                    (ep2, 100.0, 105.0, 95.0, 102.0, -3),  # neg vol
                ]
            }
        ),
        "KAYNES",
        "15m",
        "2026-10-28 09:00:00",
        now_dt=datetime(2026, 10, 28, 10, 0, tzinfo=IST),
        holidays=NSE_HOLIDAYS,
    )
    assert len(backfilled) == 1
    assert backfilled[0].close == 103.0


# ── 6. Open candles never treated as closed history ──────────────────────────


def test_open_candles_never_leak_as_closed_history(tmp_path: Path) -> None:
    _seed_raw_db(
        tmp_path / "TAILCO.db",
        [
            ("2026-10-28 09:15:00", 100.0, 102.0, 99.0, 101.0, 10),
            ("2026-10-28 09:30:00", 101.0, 103.0, 100.0, 102.0, 10),
        ],
    )
    tail = SqliteTailProvider(tmp_path, "15m", clock=lambda: 1000.0)
    tail.open(("TAILCO",), "15m")
    assert tail.poll() == ()  # watermark at 09:30, nothing new yet

    _seed_raw_db(
        tmp_path / "TAILCO.db",
        [
            ("2026-10-28 09:45:00", 102.0, 104.0, 101.0, 103.0, 15),
            ("2026-10-28 10:00:00", 103.0, 105.0, 102.0, 104.0, 20),  # forming
        ],
    )
    emitted = tail.poll()
    assert [e.timestamp for e in emitted] == ["2026-10-28 09:45:00"]

    # sync_candles excludes open 15m candle whose close boundary > now_epoch
    # and rejects persistent 30m writes.
    sync_adapter = _RecordingHistoryAdapter(
        {
            "SYNCCO": [
                (_ist_epoch("2026-10-28 09:15:00"), 100.0, 102.0, 99.0, 101.0, 100),
                (_ist_epoch("2026-10-28 09:30:00"), 101.0, 103.0, 100.0, 102.0, 100),  # forming
            ]
        }
    )
    refused = sync_candles(
        str(tmp_path),
        ["NSE:SYNCCO"],
        _FakeSyncManager(sync_adapter),
        timeframe="30m",
        now_epoch=float(_ist_epoch("2026-10-28 09:35:00")),
    )
    assert refused["written_total"] == 0
    assert refused["results"][0]["status"] == "FAILED"
    rep = sync_candles(
        str(tmp_path),
        ["NSE:SYNCCO"],
        _FakeSyncManager(sync_adapter),
        timeframe="15m",
        now_epoch=float(_ist_epoch("2026-10-28 09:35:00")),
    )
    assert rep["written_total"] == 1
    latest_sync = latest_candle(tmp_path, "SYNCCO")
    assert latest_sync is not None and latest_sync["candle_time"] == "2026-10-28 09:15:00"


# ── 7. Mock / excluded date 2026-12-05 consistency ───────────────────────────


def test_excluded_2026_12_05_is_filtered_everywhere_without_broad_blocking(tmp_path: Path) -> None:
    assert date(2026, 12, 5) in EXCLUDED_SESSIONS
    assert is_excluded("2026-12-05")
    assert not is_excluded("2025-12-05")
    assert not is_excluded("2026-12-12")
    assert not is_excluded("2026-11-08")  # real Muhurat special session never excluded

    assert not historical_download_engine.is_trading_day(datetime(2026, 12, 5, 10, 0))
    assert not recovery_is_trading_day(date(2026, 12, 5))
    assert not exec_is_trading_day(date(2026, 12, 5), holidays=NSE_HOLIDAYS)
    assert historical_download_engine.is_trading_day(datetime(2025, 12, 5, 10, 0))

    # Even if an unpurged SQLite store has 2026-12-05 rows, readers filter them out.
    _seed_raw_db(
        tmp_path / "EXCLCO.db",
        [
            ("2026-12-04 15:15:00", 100.0, 102.0, 99.0, 101.0, 100),
            ("2026-12-05 09:15:00", 101.0, 103.0, 100.0, 102.0, 100),
            ("2026-12-07 09:15:00", 102.0, 104.0, 101.0, 103.0, 100),
        ],
    )
    mds = MarketDataService(tmp_path)
    repo = SymbolRepository(tmp_path)
    assert [b.timestamp for b in mds.get_bars("EXCLCO")] == [
        "2026-12-04 15:15:00",
        "2026-12-07 09:15:00",
    ]
    assert [b.timestamp for b in repo.get_candles("EXCLCO", None)] == [
        "2026-12-04 15:15:00",
        "2026-12-07 09:15:00",
    ]
    assert mds.get_previous_close("EXCLCO", as_of="2026-12-07") == 101.0

    # Live BrokerFeedProvider drops ticks stamped on 2026-12-05.
    face = _DummyQuoteFace()
    feed = BrokerFeedProvider(face, "30m", clock=lambda: float(_ist_epoch("2026-12-05 09:20:00")))
    feed.open(("NSE:EXCLCO",), "30m")
    face.quotes = [
        {"symbol": "NSE:EXCLCO", "price": 102.0, "timestamp": _ist_epoch("2026-12-05 09:20:00")},
        {"symbol": "NSE:EXCLCO", "price": 103.0, "timestamp": _ist_epoch("2026-12-07 09:20:00")},
    ]
    assert feed.poll() == ()
    assert feed.last_tick_time.get("NSE:EXCLCO", "").startswith("2026-12-07")


# ── 8. Stock selection isolation & no auto-download / auto-subscribe ─────────


def test_stock_selection_drafts_never_mutate_live_or_trigger_downloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reset_instrument_registry()
    data_dir = tmp_path / "data"
    strategy_dir = tmp_path / "strategies"
    data_dir.mkdir()
    strategy_dir.mkdir()
    (data_dir / "RELIANCE.db").touch()
    (data_dir / "TCS.db").touch()
    (strategy_dir / "Alpha.py").write_text(
        "class Alpha:\n"
        "    name = 'Alpha'\n"
        "    def on_bar(self, view, state):\n"
        "        return None\n",
        encoding="utf-8",
    )

    header = (
        "instrument_token,exchange_token,tradingsymbol,name,last_price,expiry,strike,"
        "tick_size,lot_size,instrument_type,segment,exchange"
    )
    filler = [
        f"{i},{i},EQ{i:05d},COMPANY {i},0,,0,0.05,1,EQ,NSE,NSE"
        for i in range(MIN_PLAUSIBLE_EQUITIES + 5)
    ]
    payload = "\n".join(
        [
            header,
            *filler,
            "1,1,RELIANCE,RELIANCE IND,0,,0,0.1,1,EQ,NSE,NSE",
            "2,2,TCS,TCS LTD,0,,0,0.1,1,EQ,NSE,NSE",
        ]
    )

    # Seed an explicit LIVE strategy universe first.
    live_universe_file = data_dir / "live" / "strategy_universes.json"
    StrategyUniverseStore(live_universe_file).save("Alpha", ("NSE:RELIANCE",))
    live_svc = LiveTradingService(data_dir=data_dir, strategy_dir=strategy_dir)
    live_svc.configure(strategy_name="Alpha")
    live_before = live_universe_file.read_text(encoding="utf-8")

    # Configure HistoricalDownloadService and mutate selections + watchlists.
    dl = HistoricalDownloadService(str(data_dir), None)
    dl.refresh_universe(["RELIANCE", "TCS"])
    monkeypatch.setattr(dl, "_schedule_coverage", lambda *_a, **_kw: None)

    starts: list[str] = []
    monkeypatch.setattr(
        historical_download_engine,
        "HistoricalDownloadEngine",
        lambda: starts.append("started"),
    )

    dl.handle_wire("dl:select:TCS")
    dl.handle_wire("dl:select-all")
    assert starts == []  # Selecting stocks never auto-downloads.
    snap = dl.snapshot()
    assert snap["universe"] == ["RELIANCE", "TCS"]
    assert snap["selected"] == ["RELIANCE", "TCS"]

    # Confirm LIVE universe on disk is untouched by Download selection.
    assert live_universe_file.read_text(encoding="utf-8") == live_before
    assert json.loads(live_before)["universes"]["Alpha"]["symbols"] == ["NSE:RELIANCE"]

    # Lab shared research universe stays separate from LIVE too.
    lab = LabUniverseService(str(data_dir))
    refresh_catalog(lab._catalog_path, fetch=lambda: payload)
    lab.shared_universe()
    lab.save("Alpha", ["TCS"])
    assert live_universe_file.read_text(encoding="utf-8") == live_before


# ── 9. Phase 1 15m-only base storage, legacy DB safety & ambiguity guard ────


def test_phase1_15m_only_base_guard_across_all_writers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows_15m = [
        (_ist_epoch("2026-10-28 09:15:00"), 100.0, 102.0, 99.0, 101.0, 100),
        (_ist_epoch("2026-10-28 09:30:00"), 101.0, 103.0, 100.0, 102.0, 150),
    ]
    report = write_candles(tmp_path, "GUARD15", rows_15m, interval="15m")
    assert report.written == 2

    for bad_iv in ("1m", "3m", "5m", "30m", "45m", "1h", "1d"):
        with pytest.raises(ValueError, match="only 15m intervals"):
            write_candles(tmp_path, "GUARD15", rows_15m, interval=bad_iv)
        with pytest.raises(ValueError, match="only 15m intervals"):
            historical_download_engine.db_path("GUARD15", bad_iv)
        sync_rep = sync_candles(
            str(tmp_path),
            ["NSE:GUARD15"],
            _FakeSyncManager(_RecordingHistoryAdapter({})),
            timeframe=bad_iv,
            now_epoch=float(_ist_epoch("2026-10-28 16:00:00")),
        )
        assert sync_rep["written_total"] == 0
        assert sync_rep["results"][0]["status"] == "FAILED"

    dl = HistoricalDownloadService(str(tmp_path), None)
    dl.refresh_universe(["GUARD15"])
    snap = dl.snapshot()
    assert snap["interval_items"] == ["15m"]
    assert dl.handle_wire("dl:interval:1")["ok"] is False
    dl._interval = "30m"
    dl.handle_wire("dl:select:GUARD15")
    assert dl.start()["ok"] is False

    cdb = historical_download_engine.CandleDB(str(tmp_path / "GUARD15.db"))
    cdb.connect()
    try:
        with pytest.raises(ValueError, match="only 15m intervals"):
            cdb.commit_chunk(
                [
                    {
                        "date": datetime(2026, 10, 28, 9, 45),
                        "open": 102.0,
                        "high": 104.0,
                        "low": 101.0,
                        "close": 103.0,
                        "volume": 200,
                    }
                ],
                checkpoint_type="CHECKPOINT_30m",
            )
        assert cdb.count() == 2
    finally:
        cdb.close()

    queue = historical_download_engine.DownloadQueue()
    with pytest.raises(ValueError, match="only 15m intervals"):
        queue.build_from_scan(
            [
                historical_download_engine.SymbolInfo(
                    symbol="GUARD15",
                    interval="30minute",
                    state=historical_download_engine.DLState.NOT_STARTED,
                    earliest=None,
                    latest=None,
                    row_count=0,
                    trading_days=0,
                )
            ],
            {"GUARD15": 1},
        )
    assert list(tmp_path.glob("*30m*")) == []
    monkeypatch.setattr(historical_download_engine, "DATA_FOLDER", str(tmp_path))
    assert historical_download_engine.db_path("GUARD15", "15minute").endswith("GUARD15.db")


def test_phase1_derived_charts_and_recovery_never_write_30m_to_base_store(
    tmp_path: Path,
) -> None:
    write_candles(
        tmp_path,
        "DERIVCH",
        [
            (_ist_epoch("2026-10-28 09:15:00"), 100.0, 103.0, 99.0, 101.0, 100),
            (_ist_epoch("2026-10-28 09:30:00"), 101.0, 106.0, 100.0, 105.0, 200),
            (_ist_epoch("2026-10-28 09:45:00"), 105.0, 108.0, 104.0, 107.0, 300),
            (_ist_epoch("2026-10-28 10:00:00"), 107.0, 110.0, 102.0, 108.0, 400),
        ],
    )
    mds = MarketDataService(tmp_path)
    bars_30m = mds.get_bars("DERIVCH", "30m")
    bars_45m = mds.get_bars("DERIVCH", "45m")
    bars_1h = mds.get_bars("DERIVCH", "1h")
    assert [b.timestamp for b in bars_30m] == ["2026-10-28 09:15:00", "2026-10-28 09:45:00"]
    assert (bars_30m[0].open, bars_30m[0].high, bars_30m[0].low, bars_30m[0].close) == (
        100.0,
        106.0,
        99.0,
        105.0,
    )
    assert bars_30m[0].volume == 300
    assert len(bars_45m) == 2 and bars_45m[0].volume == 600
    assert len(bars_1h) == 1 and bars_1h[0].volume == 1000
    with sqlite3.connect(f"file:{tmp_path / 'DERIVCH.db'}?mode=ro", uri=True) as con:
        stored = [r[0] for r in con.execute("SELECT candle_time FROM ohlcv ORDER BY 1")]
    assert stored == [
        "2026-10-28 09:15:00",
        "2026-10-28 09:30:00",
        "2026-10-28 09:45:00",
        "2026-10-28 10:00:00",
    ]

    # Recovery asking for 30m fetches 15m ("15"), saves 15m rows ONLY, and derives 30m Bars.
    rec_adapter = _RecordingHistoryAdapter(
        {
            "REC30": [
                (_ist_epoch("2026-10-28 09:15:00"), 200.0, 204.0, 198.0, 202.0, 50),
                (_ist_epoch("2026-10-28 09:30:00"), 202.0, 207.0, 201.0, 206.0, 75),
                (_ist_epoch("2026-10-28 09:45:00"), 206.0, 210.0, 205.0, 209.0, 60),
                (_ist_epoch("2026-10-28 10:00:00"), 209.0, 212.0, 207.0, 211.0, 80),
            ]
        }
    )
    rec_bars, rec_rep = fetch_and_validate_session_candles(
        rec_adapter,
        "NSE:REC30",
        "30m",
        now_dt=datetime(2026, 10, 28, 10, 20, tzinfo=IST),
        data_dir=tmp_path,
    )
    assert rec_rep.status == "SUCCESS"
    assert rec_adapter.calls[0][1] == "15"
    assert [(b.timestamp, b.open, b.close, b.volume) for b in rec_bars] == [
        ("2026-10-28 09:15:00", 200.0, 206.0, 125),
        ("2026-10-28 09:45:00", 206.0, 211.0, 140),
    ]
    with sqlite3.connect(f"file:{tmp_path / 'REC30.db'}?mode=ro", uri=True) as con:
        stored_rec = [r[0] for r in con.execute("SELECT candle_time FROM ohlcv ORDER BY 1")]
    assert len(stored_rec) == 4  # 15m base rows only, never 30m


def test_phase1_legacy_db_mixed_and_unknown_block_writes_safely(tmp_path: Path) -> None:
    # 1. Unknown DB (sparse cross-day rows, no CHECKPOINT_15m or 900s deltas)
    unk_path = tmp_path / "UNKDB.db"
    _seed_raw_db(
        unk_path,
        [
            ("2026-10-28 09:15:00", 10.0, 11.0, 9.0, 10.5, 10),
            ("2026-10-29 09:15:00", 10.5, 11.5, 9.5, 11.0, 20),
        ],
    )
    unk_rep = inspect_store_interval(unk_path)
    assert unk_rep.status == "UNKNOWN" and unk_rep.writable is False

    # 2. Non-15m 30m DB without metadata
    leg30_path = tmp_path / "LEG30.db"
    _seed_raw_db(
        leg30_path,
        [
            ("2026-10-28 09:15:00", 10.0, 11.0, 9.0, 10.5, 10),
            ("2026-10-28 09:45:00", 10.5, 11.5, 9.5, 11.0, 20),
            ("2026-10-28 10:15:00", 11.0, 12.0, 10.0, 11.5, 30),
        ],
    )
    leg30_rep = inspect_store_interval(leg30_path)
    assert leg30_rep.status == "NON_15M" and leg30_rep.interval == "30m"
    assert leg30_rep.writable is False

    # 3. Mixed DB where 900s is most common (10 deltas on day 1) + 30m session on day 2
    mix_path = tmp_path / "MIXDB.db"
    day1_rows = [
        (
            f"2026-10-28 {9 + (15 + 15 * i) // 60:02d}:{(15 + 15 * i) % 60:02d}:00",
            100.0,
            101.0,
            99.0,
            100.5,
            10,
        )
        for i in range(11)
    ]
    day2_30m_rows = [
        ("2026-10-29 09:15:00", 101.0, 102.0, 100.0, 101.5, 20),
        ("2026-10-29 09:45:00", 101.5, 102.5, 100.5, 102.0, 20),
        ("2026-10-29 10:15:00", 102.0, 103.0, 101.0, 102.5, 20),
        ("2026-10-29 10:45:00", 102.5, 103.5, 101.5, 103.0, 20),
    ]
    _seed_raw_db(mix_path, day1_rows + day2_30m_rows)
    mix_rep = inspect_store_interval(mix_path)
    assert mix_rep.status == "MIXED" and mix_rep.writable is False

    # 4. Metadata conflict: 15m bars paired with CHECKPOINT_30m metadata
    meta_path = tmp_path / "METACFL.db"
    _seed_raw_db(
        meta_path,
        [
            ("2026-10-28 09:15:00", 10.0, 11.0, 9.0, 10.5, 10),
            ("2026-10-28 09:30:00", 10.5, 11.5, 9.5, 11.0, 20),
        ],
    )
    with sqlite3.connect(meta_path) as conn:
        conn.execute("CREATE TABLE history_boundaries (boundary_type TEXT)")
        conn.execute("INSERT INTO history_boundaries VALUES ('CHECKPOINT_30m')")
        conn.commit()
    meta_rep = inspect_store_interval(meta_path)
    assert meta_rep.status == "MIXED" and meta_rep.writable is False
    assert "CHECKPOINT_30m" in meta_rep.checkpoints

    new_15m = [(_ist_epoch("2026-10-30 09:15:00"), 20.0, 22.0, 19.0, 21.0, 50)]
    for sym, path_obj, orig_count in (
        ("UNKDB", unk_path, 2),
        ("LEG30", leg30_path, 3),
        ("MIXDB", mix_path, 15),
        ("METACFL", meta_path, 2),
    ):
        with pytest.raises(ValueError, match="Write blocked"):
            write_candles(tmp_path, sym, new_15m, interval="15m")
        sync_rep = sync_candles(
            str(tmp_path),
            [sym],
            _FakeSyncManager(_RecordingHistoryAdapter({sym: new_15m})),
            timeframe="15m",
            now_epoch=float(_ist_epoch("2026-10-30 16:00:00")),
        )
        assert sync_rep["written_total"] == 0
        assert sync_rep["results"][0]["status"] == "FAILED"
        dl = HistoricalDownloadService(str(tmp_path), None)
        dl.refresh_universe([sym])
        dl.handle_wire(f"dl:select:{sym}")
        start_res = dl.start()
        assert start_res["ok"] is False
        with sqlite3.connect(f"file:{path_obj}?mode=ro", uri=True) as con:
            assert con.execute("SELECT COUNT(*) FROM ohlcv").fetchone()[0] == orig_count

    # 5. Legacy clean 15m DB with isolated gap and no CHECKPOINT_15m stays writable
    sparse_path = tmp_path / "SPARSE15.db"
    _seed_raw_db(
        sparse_path,
        [
            ("2026-10-28 09:15:00", 10.0, 11.0, 9.0, 10.5, 10),
            ("2026-10-28 09:30:00", 10.5, 11.5, 9.5, 11.0, 20),
            ("2026-10-28 10:00:00", 11.0, 12.0, 10.0, 11.5, 30),  # 1-bar gap (09:45 missing)
        ],
    )
    sparse_rep = inspect_store_interval(sparse_path)
    assert sparse_rep.status == "VERIFIED_15M" and sparse_rep.writable is True
    assert write_candles(tmp_path, "SPARSE15", new_15m, interval="15m").written == 1


def test_phase1_symbol_path_consistency_and_ambiguity_preservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reset_instrument_registry()
    monkeypatch.setattr(historical_download_engine, "DATA_FOLDER", str(tmp_path))
    canonical_file = tmp_path / "BAJAJ-AUTO.db"

    assert store_path(tmp_path, "BAJAJ-AUTO") == canonical_file
    assert store_path(tmp_path, "NSE:BAJAJ-AUTO") == canonical_file
    assert store_path(tmp_path, "NSE:EQUITY:BAJAJ-AUTO") == canonical_file
    assert Path(historical_download_engine.db_path("BAJAJ-AUTO", "15minute")) == canonical_file
    dl = HistoricalDownloadService(str(tmp_path), None)
    assert Path(dl._verified_db_path("NSE:BAJAJ-AUTO")) == canonical_file
    mds = MarketDataService(tmp_path)
    repo = SymbolRepository(tmp_path)
    assert mds._db_path("BAJAJ-AUTO") == canonical_file
    with pytest.raises(MarketDataError):
        mds._db_path("NSE:BAJAJ-AUTO")
    assert repo._path("NSE:EQUITY:BAJAJ-AUTO") == canonical_file

    # Seed canonical BAJAJ-AUTO.db cleanly first and confirm Lab/schema agreement.
    _seed_raw_db(canonical_file, [("2026-10-28 09:15:00", 100.0, 101.0, 99.0, 100.5, 10)])
    with sqlite3.connect(canonical_file) as con:
        con.execute("CREATE TABLE history_boundaries (boundary_type TEXT)")
    assert _lab_store_symbol("NSE:BAJAJ-AUTO", tmp_path) == ("BAJAJ-AUTO", "")

    # Seed ambiguous stripped legacy file BAJAJAUTO.db alongside BAJAJ-AUTO.db
    stripped_file = tmp_path / "BAJAJAUTO.db"
    _seed_raw_db(stripped_file, [("2026-10-28 09:15:00", 100.0, 101.0, 99.0, 100.5, 10)])
    schema_rep = ensure_download_schema(str(tmp_path), symbols=["NSE:BAJAJ-AUTO"])
    assert schema_rep["repaired"] == ["BAJAJ-AUTO.db"]

    ambiguities = detect_store_ambiguities(tmp_path)
    assert len(ambiguities) == 1
    assert "BAJAJ-AUTO.db" in ambiguities[0].reason and "BAJAJAUTO.db" in ambiguities[0].reason

    with pytest.raises(ValueError, match="Ambiguous"):
        write_candles(
            tmp_path,
            "BAJAJ-AUTO",
            [(_ist_epoch("2026-10-28 09:30:00"), 100.5, 102.0, 100.0, 101.5, 20)],
        )
    with pytest.raises(MarketDataError, match="Ambiguous"):
        mds.get_bars("BAJAJ-AUTO")
    with pytest.raises(ValueError, match="Ambiguous"):
        repo.get_candles("NSE:BAJAJ-AUTO", None)
    lab_sym, lab_err = _lab_store_symbol("NSE:BAJAJ-AUTO", tmp_path)
    assert lab_sym == "" and "Ambiguous" in lab_err
    dl.refresh_universe(["BAJAJ-AUTO"])
    dl.handle_wire("dl:select:BAJAJ-AUTO")
    assert dl.start()["ok"] is False

    # Neither file was renamed, deleted, or merged automatically.
    assert canonical_file.is_file() and stripped_file.is_file()
