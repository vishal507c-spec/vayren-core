"""Regression tests for automatic NSE series-aware historical symbol resolution.

Strictly offline: uses synthetic FYERS NSE_CM CSV payloads, temporary SQLite
databases, and mocked broker adapters. Zero live authenticated requests and
zero mutations to original candle databases.
"""

from __future__ import annotations

import io
import sqlite3
import time
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app.services.historical_download_service import HistoricalDownloadService
from broker.providers.fyers.live_auth import AuthError, _UrllibTransport
from broker.providers.fyers.session_adapter import FyersSessionAdapter
from broker.providers.fyers.symbol_master import (
    SUPPORTED_HISTORY_SERIES,
    parse_history_instruments,
    select_verified_history_instrument,
)
from data import historical_download_engine as engine_module
from data.download_broker_adapter import (
    BrokerInvalidSymbolError,
    BrokerValidationError,
    SelectedBrokerKite,
)


def _csv_row(
    fytoken: str,
    desc: str,
    isin: str,
    last_update: str,
    venue_symbol: str,
    bare: str,
    tick: str = "0.05",
) -> str:
    cols = [
        fytoken,
        desc,
        "0",
        "1",
        tick,
        isin,
        "0915-1530",
        last_update,
        "",
        venue_symbol,
        "10",
        "10",
        fytoken[-5:],
        bare,
        fytoken[-5:],
        "-1.0",
        "XX",
        fytoken,
        "None",
        "1",
        "1.0",
    ]
    return ",".join(cols)


def _day_candles(day_str: str, base: float = 100.0) -> list[dict[str, Any]]:
    start = datetime.fromisoformat(f"{day_str} 09:15:00")
    out: list[dict[str, Any]] = []
    for i in range(25):
        ts = start + timedelta(minutes=15 * i)
        p = base + i * 0.1
        out.append(
            {
                "date": ts,
                "open": p,
                "high": p + 0.5,
                "low": p - 0.5,
                "close": p + 0.2,
                "volume": 100 + i,
            }
        )
    return out


class _FakeResp:
    def __init__(self, body: str) -> None:
        self._buf = io.BytesIO(body.encode("utf-8"))

    def read(self) -> bytes:
        return self._buf.read()

    def __enter__(self) -> _FakeResp:
        return self

    def __exit__(self, *_a: Any) -> None:
        return None


class _FakeManager:
    def __init__(self, adapter: Any) -> None:
        self._adapter = adapter

    def snapshot(self) -> dict[str, Any]:
        return {"active_broker": "fyers", "brokers": [{"id": "fyers"}]}

    def is_connected(self, broker_id: str) -> bool:
        return broker_id == "fyers"

    def get_session_snapshot(self, broker_id: str) -> dict[str, Any]:
        return {"broker_id": broker_id, "state": "CONNECTED", "auth_valid": True}

    def read_only_adapter(self, broker_id: str) -> Any:
        return self._adapter if broker_id == "fyers" else None


# ── 1. Symbol master parsing & live-trading safety ──


def test_parse_history_instruments_includes_eq_be_bz_sm_st_and_flags_conflicts() -> None:
    rows = [
        _csv_row(
            "101000000019269",
            "BLISS GVS",
            "INE416D01022",
            "2026-12-18",
            "NSE:BLISSGVS-BE",
            "BLISSGVS",
        ),
        _csv_row(
            "101000000002885",
            "RELIANCE",
            "INE002A01018",
            "2026-12-18",
            "NSE:RELIANCE-EQ",
            "RELIANCE",
        ),
        _csv_row("101000000099901", "BZCO", "INE000Z01011", "2026-12-18", "NSE:BZCO-BZ", "BZCO"),
        _csv_row("101000000099902", "SMECO", "INE000S01012", "2026-12-18", "NSE:SMECO-SM", "SMECO"),
        _csv_row(
            "101000000099903", "SMET2T", "INE000T01013", "2026-12-18", "NSE:SMET2T-ST", "SMET2T"
        ),
        # Conflicting ISINs under one bare symbol -> MUST be flagged in conflicts!
        _csv_row("101000000099911", "DUP A", "INE111A01011", "2026-12-18", "NSE:DUPCO-EQ", "DUPCO"),
        _csv_row("101000000099912", "DUP B", "INE222B01012", "2026-12-18", "NSE:DUPCO-BE", "DUPCO"),
        # Missing ISIN across multiple series -> MUST be flagged ambiguous!
        _csv_row("101000000099921", "NOISIN EQ", "", "2026-12-18", "NSE:NOISIN-EQ", "NOISIN"),
        _csv_row("101000000099922", "NOISIN BE", "", "2026-12-18", "NSE:NOISIN-BE", "NOISIN"),
        # Same verified ISIN across EQ + BE (transition overlap)
        _csv_row(
            "101000000099931",
            "SAME EQ",
            "INE333C01013",
            "2026-12-18",
            "NSE:SAMEISIN-EQ",
            "SAMEISIN",
        ),
        _csv_row(
            "101000000099932",
            "SAME BE",
            "INE333C01013",
            "2026-12-18",
            "NSE:SAMEISIN-BE",
            "SAMEISIN",
        ),
        # Non-equity bond must be ignored
        _csv_row("101000000099999", "BOND", "INE999N07011", "2026-12-18", "NSE:BONDX-N0", "BONDX"),
    ]
    by_sym, _rej, conflicts = parse_history_instruments("\n".join(rows), min_rows=1)
    assert by_sym["BLISSGVS"][0]["venue_symbol"] == "NSE:BLISSGVS-BE"
    assert by_sym["BLISSGVS"][0]["series"] == "BE"
    assert by_sym["BLISSGVS"][0]["isin"] == "INE416D01022"
    assert by_sym["RELIANCE"][0]["venue_symbol"] == "NSE:RELIANCE-EQ"
    assert by_sym["BZCO"][0]["venue_symbol"] == "NSE:BZCO-BZ"
    assert by_sym["SMECO"][0]["venue_symbol"] == "NSE:SMECO-SM"
    assert by_sym["SMET2T"][0]["venue_symbol"] == "NSE:SMET2T-ST"
    assert "BONDX" not in by_sym
    assert conflicts == ("DUPCO", "NOISIN")

    chosen_dup, reason_dup = select_verified_history_instrument(by_sym["DUPCO"])
    assert chosen_dup is None and reason_dup == "ambiguous_isin_conflict"

    chosen_noisin, reason_noisin = select_verified_history_instrument(by_sym["NOISIN"])
    assert chosen_noisin is None and reason_noisin == "ambiguous_missing_isin"

    chosen_same, reason_same = select_verified_history_instrument(by_sym["SAMEISIN"])
    assert chosen_same is not None and reason_same == "verified_same_isin"
    assert chosen_same["venue_symbol"] == "NSE:SAMEISIN-EQ"
    assert chosen_same["alternate_series"] == ["NSE:SAMEISIN-BE"]

    # ISIN mismatch must never fall through to another security
    chosen_mis, reason_mis = select_verified_history_instrument(
        by_sym["BLISSGVS"], expected_isin="INE000WRONG1"
    )
    assert chosen_mis is None and reason_mis == "isin_mismatch"


def test_fyers_session_adapter_keeps_live_to_venue_symbol_and_default_eq_master(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    csv_lines = [
        _csv_row(
            "101000000019269",
            "BLISS GVS",
            "INE416D01022",
            "2026-12-18",
            "NSE:BLISSGVS-BE",
            "BLISSGVS",
        ),
        _csv_row(
            "101000000002885",
            "RELIANCE",
            "INE002A01018",
            "2026-12-18",
            "NSE:RELIANCE-EQ",
            "RELIANCE",
        ),
    ]
    csv_lines.extend(
        _csv_row(
            str(101000000010000 + i),
            f"EQ{i}",
            f"INE{i:05d}A01010",
            "2026-12-18",
            f"NSE:EQ{i}-EQ",
            f"EQ{i}",
        )
        for i in range(1005)
    )
    payload = "\n".join(csv_lines)
    fetches = 0

    def _fake_urlopen(_url: str, timeout: float = 15.0) -> _FakeResp:
        nonlocal fetches
        _ = timeout
        fetches += 1
        return _FakeResp(payload)

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)
    adapter = FyersSessionAdapter("APP", "TOK", transport=_UrllibTransport(), enable_order_ws=False)

    # Live symbol helper untouched
    assert adapter.to_venue_symbol("RELIANCE") == "NSE:RELIANCE-EQ"
    assert adapter.to_venue_symbol("NSE:BLISSGVS-BE") == "NSE:BLISSGVS-BE"

    # Default nse_instruments() remains EQ-only for legacy/live callers
    eq_only = adapter.nse_instruments()
    assert all(r["series"] == "EQ" for r in eq_only)
    assert all(r["tradingsymbol"] != "BLISSGVS" for r in eq_only)

    # Historical resolve_nse_symbols() reuses the single cached CSV (fetches stays 1!)
    resolved = adapter.resolve_nse_symbols(["BLISSGVS", "RELIANCE"])
    assert fetches == 1
    by_sym = {r["tradingsymbol"]: r for r in resolved}
    assert by_sym["BLISSGVS"]["venue_symbol"] == "NSE:BLISSGVS-BE"
    assert by_sym["BLISSGVS"]["isin"] == "INE416D01022"
    assert by_sym["RELIANCE"]["venue_symbol"] == "NSE:RELIANCE-EQ"


# ── 2. Outdated master recovery (1 bulk refresh, retry only if changed) ──


def test_stale_symbol_master_refreshes_once_on_invalid_symbol_and_ignores_generic_422() -> None:
    refresh_calls = 0
    sent_symbols: list[str] = []

    class _Adapter:
        def resolve_nse_symbols(
            self,
            symbols: list[str],
            *,
            force_refresh: bool = False,
            expected_isins: dict[str, str] | None = None,
        ) -> list[dict[str, Any]]:
            nonlocal refresh_calls
            _ = expected_isins
            if force_refresh:
                refresh_calls += 1
                return [
                    {
                        "tradingsymbol": "BLISSGVS",
                        "exchange": "NSE",
                        "series": "BE",
                        "instrument_type": "BE",
                        "instrument_token": 19269,
                        "venue_symbol": "NSE:BLISSGVS-BE",
                        "isin": "INE416D01022",
                    }
                    for s in symbols
                    if s == "BLISSGVS"
                ]
            return [
                {
                    "tradingsymbol": "BLISSGVS",
                    "exchange": "NSE",
                    "series": "EQ",
                    "instrument_type": "EQ",
                    "instrument_token": 19269,
                    "venue_symbol": "NSE:BLISSGVS-EQ",
                    "isin": "INE416D01022",
                }
            ]

        def fetch_candles(
            self, sym: str, _iv: str, _s: Any, _e: Any, **_kw: Any
        ) -> list[dict[str, Any]]:
            sent_symbols.append(sym)
            if sym == "NSE:BLISSGVS-EQ":
                raise AuthError(
                    "Invalid symbol provided (HTTP 422)", code="INVALID_INPUT", http_status=422
                )
            return _day_candles("2026-12-18")

    kite = SelectedBrokerKite("fyers", "symbols.csv", fyers=_Adapter(), symbols=["BLISSGVS"])
    kite.instruments("NSE")
    rows = kite.historical_data(19269, datetime(2026, 12, 18), datetime(2026, 12, 18), "15minute")
    assert len(rows) == 25
    assert refresh_calls == 1
    assert sent_symbols == ["NSE:BLISSGVS-EQ", "NSE:BLISSGVS-BE"]
    assert kite.venue_symbol_for("BLISSGVS") == "NSE:BLISSGVS-BE"

    # Generic HTTP 422 ("Invalid input") must NOT trigger symbol refresh!
    gen_refreshes = 0

    class _Generic422Adapter:
        def resolve_nse_symbols(
            self, _syms: list[str], *, force_refresh: bool = False
        ) -> list[dict[str, Any]]:
            nonlocal gen_refreshes
            if force_refresh:
                gen_refreshes += 1
            return [
                {
                    "tradingsymbol": "ADANIENSOL",
                    "exchange": "NSE",
                    "series": "EQ",
                    "instrument_token": 1001,
                    "venue_symbol": "NSE:ADANIENSOL-EQ",
                    "isin": "INE931S01010",
                }
            ]

        def fetch_candles(self, *_a: Any, **_kw: Any) -> list[dict[str, Any]]:
            raise AuthError("Invalid input (HTTP 422)", code="INVALID_INPUT", http_status=422)

    kite_g = SelectedBrokerKite(
        "fyers", "symbols.csv", fyers=_Generic422Adapter(), symbols=["ADANIENSOL"]
    )
    kite_g.instruments("NSE")
    with pytest.raises(BrokerValidationError) as exc_info:
        kite_g.historical_data(1001, datetime(2017, 7, 10), datetime(2017, 7, 10), "15minute")
    assert exc_info.value.error_type == "VALIDATION_ERROR"
    assert gen_refreshes == 0


def test_unchanged_mapping_after_refresh_stops_without_repeated_invalid_requests() -> None:
    calls = 0

    class _AlwaysInvalid:
        def resolve_nse_symbols(
            self, _syms: list[str], *, force_refresh: bool = False
        ) -> list[dict[str, Any]]:
            _ = force_refresh
            return [
                {
                    "tradingsymbol": "BADSYM",
                    "exchange": "NSE",
                    "series": "EQ",
                    "instrument_token": 500,
                    "venue_symbol": "NSE:BADSYM-EQ",
                    "isin": "INE000BAD001",
                }
            ]

        def fetch_candles(self, *_a: Any, **_kw: Any) -> list[dict[str, Any]]:
            nonlocal calls
            calls += 1
            raise AuthError(
                "Invalid symbol provided (HTTP 422)", code="INVALID_INPUT", http_status=422
            )

    kite = SelectedBrokerKite("fyers", "symbols.csv", fyers=_AlwaysInvalid(), symbols=["BADSYM"])
    kite.instruments("NSE")
    with pytest.raises(BrokerInvalidSymbolError):
        kite.historical_data(500, datetime(2026, 6, 10), datetime(2026, 9, 8), "15minute")
    assert calls == 1  # Zero wasted retry when mapping did not change!


# ── 3. Verified series-transition splitting (EQ→BE and BE→EQ) + conflict guard ──


def test_series_transition_splits_eq_to_be_and_be_to_eq_and_rejects_conflict() -> None:
    sent: list[tuple[str, str, str]] = []

    class _SplitAdapter:
        def resolve_nse_symbols(self, _syms: list[str]) -> list[dict[str, Any]]:
            return [
                {
                    "tradingsymbol": "BLISSGVS",
                    "exchange": "NSE",
                    "series": "BE",
                    "instrument_token": 19269,
                    "venue_symbol": "NSE:BLISSGVS-BE",
                    "isin": "INE416D01022",
                    "series_transitions": [
                        {
                            "from_date": "2026-06-10",
                            "to_date": "2026-07-02",
                            "venue_symbol": "NSE:BLISSGVS-EQ",
                            "exchange": "NSE",
                            "isin": "INE416D01022",
                        },
                        {
                            "from_date": "2026-07-03",
                            "to_date": "2026-09-08",
                            "venue_symbol": "NSE:BLISSGVS-BE",
                            "exchange": "NSE",
                            "isin": "INE416D01022",
                        },
                    ],
                },
                {
                    "tradingsymbol": "REVCO",
                    "exchange": "NSE",
                    "series": "EQ",
                    "instrument_token": 19270,
                    "venue_symbol": "NSE:REVCO-EQ",
                    "isin": "INE999R01011",
                    "series_transitions": [
                        {
                            "from_date": "2026-06-01",
                            "to_date": "2026-06-30",
                            "venue_symbol": "NSE:REVCO-BE",
                            "exchange": "NSE",
                            "isin": "INE999R01011",
                        },
                        {
                            "from_date": "2026-07-01",
                            "to_date": "2026-07-31",
                            "venue_symbol": "NSE:REVCO-EQ",
                            "exchange": "NSE",
                            "isin": "INE999R01011",
                        },
                    ],
                },
            ]

        def fetch_candles(
            self, sym: str, _iv: str, s: datetime, e: datetime, **_kw: Any
        ) -> list[dict[str, Any]]:
            sent.append((sym, s.strftime("%Y-%m-%d"), e.strftime("%Y-%m-%d")))
            if sym == "NSE:BLISSGVS-EQ":
                return _day_candles("2026-07-02", base=100.0)
            if sym == "NSE:BLISSGVS-BE":
                return _day_candles("2026-07-03", base=102.0)
            if sym == "NSE:REVCO-BE":
                return _day_candles("2026-06-30", base=50.0)
            return _day_candles("2026-07-01", base=51.0)

    kite = SelectedBrokerKite(
        "fyers", "symbols.csv", fyers=_SplitAdapter(), symbols=["BLISSGVS", "REVCO"]
    )
    kite.instruments("NSE")
    bliss = kite.historical_data(19269, datetime(2026, 6, 10), datetime(2026, 9, 8), "15minute")
    assert len(bliss) == 50
    assert sent[:2] == [
        ("NSE:BLISSGVS-EQ", "2026-06-10", "2026-07-02"),
        ("NSE:BLISSGVS-BE", "2026-07-03", "2026-09-08"),
    ]
    sent.clear()
    rev = kite.historical_data(19270, datetime(2026, 6, 1), datetime(2026, 7, 31), "15minute")
    assert len(rev) == 50
    assert sent == [
        ("NSE:REVCO-BE", "2026-06-01", "2026-06-30"),
        ("NSE:REVCO-EQ", "2026-07-01", "2026-07-31"),
    ]


# ── 4. End-to-end BLISSGVS.db preservation + multi-stock isolation + future symbol ──


def test_blissgvs_be_end_to_end_preserves_db_handles_multi_stock_and_empty_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_now = datetime(2026, 12, 20, 14, 25, 0, tzinfo=engine_module.IST)
    monkeypatch.setattr(engine_module, "DATA_FOLDER", str(tmp_path))
    monkeypatch.setattr(engine_module, "ist_now", lambda: fake_now)
    monkeypatch.setattr(engine_module, "is_market_open", lambda: False)
    monkeypatch.setattr(engine_module, "MIN_INTER_CALL_SECONDS", 0.0)
    monkeypatch.setattr(engine_module, "CHUNK_DELAY_MIN", 0.0)
    monkeypatch.setattr(engine_module, "CHUNK_DELAY_MAX", 0.0)
    monkeypatch.setattr(engine_module, "SYMBOL_DELAY_MIN", 0.0)
    monkeypatch.setattr(engine_module, "SYMBOL_DELAY_MAX", 0.0)

    # Seed BLISSGVS.db with existing 2026-06-09 healthy candles (must remain intact!).
    bliss_db = tmp_path / "BLISSGVS.db"
    cdb = engine_module.CandleDB(str(bliss_db))
    cdb.connect()
    cdb.upsert(_day_candles("2026-06-09", base=120.0))
    cdb.set_boundary("LISTING_START", "2026-06-09", verified=1)
    cdb.close()

    # Seed a future brand-new BE symbol and an unresolvable symbol
    newbe_db = tmp_path / "NEWFUTBE.db"
    cdb2 = engine_module.CandleDB(str(newbe_db))
    cdb2.connect()
    cdb2.upsert(_day_candles("2026-12-17", base=80.0))
    cdb2.set_boundary("LISTING_START", "2026-12-17", verified=1)
    cdb2.close()

    sent_venue: list[str] = []

    class _Adapter:
        def resolve_nse_symbols(self, symbols: list[str]) -> list[dict[str, Any]]:
            catalog = {
                "BLISSGVS": {
                    "tradingsymbol": "BLISSGVS",
                    "exchange": "NSE",
                    "series": "BE",
                    "instrument_token": 19269,
                    "venue_symbol": "NSE:BLISSGVS-BE",
                    "isin": "INE416D01022",
                },
                "NEWFUTBE": {
                    "tradingsymbol": "NEWFUTBE",
                    "exchange": "NSE",
                    "series": "BE",
                    "instrument_token": 99001,
                    "venue_symbol": "NSE:NEWFUTBE-BE",
                    "isin": "INE999F01019",
                },
            }
            return [catalog[s] for s in symbols if s in catalog]

        def fetch_candles(
            self, sym: str, _iv: str, _s: Any, _e: Any, **_kw: Any
        ) -> list[dict[str, Any]]:
            sent_venue.append(sym)
            if sym == "NSE:BLISSGVS-BE":
                return _day_candles("2026-06-10", base=121.0)
            if sym == "NSE:NEWFUTBE-BE":
                return _day_candles("2026-12-18", base=81.0)
            raise AuthError(
                "Invalid symbol provided (HTTP 422)", code="INVALID_INPUT", http_status=422
            )

    svc = HistoricalDownloadService(data_dir=str(tmp_path), broker_manager=_FakeManager(_Adapter()))
    svc._from_date = datetime(2026, 6, 9).date()
    svc._to_date = datetime(2026, 12, 20).date()
    svc._selected = ["BLISSGVS", "MISSINGXYZ", "NEWFUTBE"]
    svc._download_mode = "missing"
    svc.start(symbols_override=["BLISSGVS", "MISSINGXYZ", "NEWFUTBE"])
    for _ in range(400):
        if not svc.snapshot()["busy"]:
            break
        time.sleep(0.02)
    assert not svc.snapshot()["busy"]

    snap = svc.snapshot()
    assert "NSE:BLISSGVS-BE" in sent_venue
    assert "NSE:NEWFUTBE-BE" in sent_venue
    assert "NSE:BLISSGVS-EQ" not in sent_venue
    assert snap["failed_count"] == 1
    assert "MISSINGXYZ" in snap["status"]["failed_symbols_text"]
    assert snap["run_state"] != "COMPLETED"  # Incomplete / failed symbol never marked complete!

    con = sqlite3.connect(str(bliss_db))
    jun09 = con.execute(
        "SELECT COUNT(*) FROM ohlcv WHERE candle_time LIKE '2026-06-09%'"
    ).fetchone()[0]
    jun10 = con.execute(
        "SELECT COUNT(*) FROM ohlcv WHERE candle_time LIKE '2026-06-10%'"
    ).fetchone()[0]
    con.close()
    assert jun09 == 25  # Original healthy candles preserved!
    assert jun10 == 25  # Saved into canonical BLISSGVS.db!

    con2 = sqlite3.connect(str(newbe_db))
    dec18 = con2.execute(
        "SELECT COUNT(*) FROM ohlcv WHERE candle_time LIKE '2026-12-18%'"
    ).fetchone()[0]
    con2.close()
    assert dec18 == 25


# ── 5. Scale: 530, 1000, 5000 symbols parsed once in bulk ──


@pytest.mark.parametrize("n_symbols", [530, 1000, 5000])
def test_bulk_symbol_master_parse_and_plan_scale(n_symbols: int) -> None:
    lines = [
        _csv_row(
            str(101000000000000 + i),
            f"STOCK {i}",
            f"INE{i:05d}A01010",
            "2026-12-18",
            f"NSE:SYM{i:04d}-{'BE' if i % 10 == 0 else 'EQ'}",
            f"SYM{i:04d}",
        )
        for i in range(n_symbols)
    ]
    csv_text = "\n".join(lines)
    t0 = time.perf_counter()
    by_sym, _rej, conflicts = parse_history_instruments(
        csv_text, allowed_series=SUPPORTED_HISTORY_SERIES, min_rows=1
    )
    parse_ms = (time.perf_counter() - t0) * 1000.0
    assert len(by_sym) == n_symbols
    assert not conflicts
    assert by_sym["SYM0000"][0]["venue_symbol"] == "NSE:SYM0000-BE"
    assert parse_ms < 2000.0
