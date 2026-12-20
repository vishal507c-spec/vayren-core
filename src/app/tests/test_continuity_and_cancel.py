"""Regression tests for ZYDUSLIFE continuity approval and responsive cancellation.

Strictly offline: uses isolated temporary SQLite databases, mocked brokers,
and zero modifications to real databases or live broker accounts.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app.services.historical_download_service import (
    HistoricalDownloadService,
    _trading_days_inclusive,
)
from data import historical_download_engine as engine_module


def _day_bars(day: date, base: float = 100.0) -> list[dict[str, Any]]:
    start = datetime(day.year, day.month, day.day, 9, 15, 0)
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


def _trading_days_between(start_d: date, end_d: date) -> list[date]:
    cal = engine_module.get_smart_nse_calendar()
    out: list[date] = []
    cur = start_d
    while cur <= end_d:
        if cal.is_trading_day(cur):
            out.append(cur)
        cur += timedelta(days=1)
    return out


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


def _seed_zyduslife_with_internal_gap(db_path: Path) -> None:
    cdb = engine_module.CandleDB(str(db_path))
    cdb.connect()
    try:
        # Seed 2026-06-03 and 2026-06-05 (leaving 2026-06-04 as an old internal gap).
        # Verified final session (2026-06-05) has all 25 bars.
        rows = _day_bars(date(2026, 6, 3), base=900.0) + _day_bars(date(2026, 6, 5), base=910.0)
        cdb.upsert(rows)
        cdb.set_boundary("LISTING_START", "2026-06-03", verified=1)
    finally:
        cdb.close()


def test_trading_days_inclusive_uses_smart_nse_calendar() -> None:
    # Weekend-only span (Sat 2026-12-19 .. Sun 2026-12-20) -> 0 trading days.
    assert _trading_days_inclusive(datetime(2026, 12, 19), datetime(2026, 12, 20, 23, 59)) == 0
    # Muhurat special Sunday session (2026-11-08) -> 1 trading day.
    assert _trading_days_inclusive(datetime(2026, 11, 8), datetime(2026, 11, 8, 23, 59)) == 1
    # Holiday-only span (2026-12-25 Christmas) -> 0 trading days.
    assert _trading_days_inclusive(datetime(2026, 12, 25), datetime(2026, 12, 25, 23, 59)) == 0


def test_zyduslife_continuity_approval_cancel_and_restart_flow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_now = datetime(2026, 12, 20, 14, 30, 0, tzinfo=engine_module.IST)
    monkeypatch.setattr(engine_module, "DATA_FOLDER", str(tmp_path))
    monkeypatch.setattr(engine_module, "ist_now", lambda: fake_now)
    monkeypatch.setattr(engine_module, "is_market_open", lambda: False)
    monkeypatch.setattr(engine_module, "MIN_INTER_CALL_SECONDS", 0.0)
    monkeypatch.setattr(engine_module, "CHUNK_DELAY_MIN", 0.0)
    monkeypatch.setattr(engine_module, "CHUNK_DELAY_MAX", 0.0)
    monkeypatch.setattr(engine_module, "SYMBOL_DELAY_MIN", 0.0)
    monkeypatch.setattr(engine_module, "SYMBOL_DELAY_MAX", 0.0)

    db_path = tmp_path / "ZYDUSLIFE.db"
    _seed_zyduslife_with_internal_gap(db_path)

    fetched_windows: list[tuple[str, str]] = []

    class _Adapter:
        def resolve_nse_symbols(self, symbols: list[str]) -> list[dict[str, Any]]:
            return [
                {
                    "tradingsymbol": s,
                    "exchange": "NSE",
                    "series": "EQ",
                    "instrument_token": 7929,
                    "venue_symbol": f"NSE:{s}-EQ",
                    "isin": "INE010B01027",
                }
                for s in symbols
            ]

        def fetch_candles(
            self, _sym: str, _iv: str, s: datetime, e: datetime, **_kw: Any
        ) -> list[dict[str, Any]]:
            fetched_windows.append((s.strftime("%Y-%m-%d"), e.strftime("%Y-%m-%d")))
            out: list[dict[str, Any]] = []
            for d in _trading_days_between(s.date(), e.date()):
                out.extend(_day_bars(d, base=920.0))
            return out

    svc = HistoricalDownloadService(data_dir=str(tmp_path), broker_manager=_FakeManager(_Adapter()))
    svc._from_date = date(2026, 11, 20)
    svc._to_date = date(2026, 12, 20)
    svc._selected = ["ZYDUSLIFE"]
    svc._download_mode = "missing"

    emitted: list[dict[str, Any]] = []
    svc.set_progress_emitter(emitted.append)

    # 1. Start detects missing intervening period BEFORE any broker request.
    outcome = svc.start(symbols_override=["ZYDUSLIFE"])
    assert outcome["ok"] is False
    assert outcome["awaiting_approval"] is True
    assert "05 Jun 2026" in outcome["reason"]
    assert "06 Jun 2026" in outcome["reason"]
    assert "19 Nov 2026" in outcome["reason"]
    assert fetched_windows == []

    snap = svc.snapshot()
    assert snap["busy"] is False
    assert snap["run_state"] == "AWAITING_APPROVAL"
    assert snap["phase_label"] == "AWAITING APPROVAL"
    assert any(e.get("run_state") == "AWAITING_APPROVAL" for e in emitted)

    # 2. Cancel while AWAITING_APPROVAL returns IDLE immediately with zero broker calls.
    t0 = time.perf_counter()
    c_res = svc.cancel()
    cancel_ms = (time.perf_counter() - t0) * 1000.0
    assert c_res["ok"] is True
    assert c_res["cancel_acknowledged"] is True
    assert cancel_ms < 100.0
    assert svc.snapshot()["run_state"] == "IDLE"
    assert svc.snapshot()["busy"] is False
    assert fetched_windows == []

    # 3. Starting again without restart re-enters AWAITING_APPROVAL cleanly.
    outcome2 = svc.start(symbols_override=["ZYDUSLIFE"])
    assert outcome2["awaiting_approval"] is True
    assert svc.snapshot()["run_state"] == "AWAITING_APPROVAL"

    # 4. Approving downloads required period first, then requested period chronologically.
    inc = svc.include_missing()
    assert inc["ok"] is True
    for _ in range(400):
        if not svc.snapshot()["busy"]:
            break
        time.sleep(0.02)
    done = svc.snapshot()
    assert done["busy"] is False
    assert done["run_state"] == "COMPLETED"
    assert fetched_windows
    # Chronological order: 2026-06-06 (Sat) and 2026-06-07 (Sun) are weekend closures,
    # so the first eligible fetch starts Monday 2026-06-08; last covers through 2026-12-20.
    assert fetched_windows[0][0] == "2026-06-08"
    assert fetched_windows[-1][1] >= "2026-12-18"
    assert not any(e.get("run_state") == "AWAITING_APPROVAL" for e in emitted[-3:])

    # Old internal gap (2026-06-04) remains untouched (not automatically repaired).
    con = sqlite3.connect(str(db_path))
    gap_cnt = con.execute(
        "SELECT COUNT(*) FROM ohlcv WHERE candle_time LIKE '2026-06-04%'"
    ).fetchone()[0]
    nov_cnt = con.execute(
        "SELECT COUNT(*) FROM ohlcv WHERE candle_time LIKE '2026-11-20%'"
    ).fetchone()[0]
    jun_cnt = con.execute(
        "SELECT COUNT(*) FROM ohlcv WHERE candle_time LIKE '2026-06-08%'"
    ).fetchone()[0]
    con.close()
    assert gap_cnt == 0
    assert jun_cnt == 25
    assert nov_cnt == 25


def test_cancel_during_checking_local_data_returns_idle_without_timeout_or_broker_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "ZYDUSLIFE.db"
    _seed_zyduslife_with_internal_gap(db_path)

    broker_calls = 0

    class _Adapter:
        def resolve_nse_symbols(self, symbols: list[str]) -> list[dict[str, Any]]:
            nonlocal broker_calls
            broker_calls += 1
            return [{"tradingsymbol": s, "instrument_token": 7929} for s in symbols]

        def fetch_candles(self, *_a: Any, **_kw: Any) -> list[dict[str, Any]]:
            nonlocal broker_calls
            broker_calls += 1
            return []

    svc = HistoricalDownloadService(data_dir=str(tmp_path), broker_manager=_FakeManager(_Adapter()))
    svc._from_date = date(2026, 11, 20)
    svc._to_date = date(2026, 12, 20)
    svc._selected = ["ZYDUSLIFE"]

    entered = threading.Event()
    release = threading.Event()
    orig_prop = svc._continuity_proposal

    def _slow_prop(symbols: Any) -> dict[str, Any] | None:
        entered.set()
        release.wait(timeout=2.0)
        return orig_prop(symbols)

    monkeypatch.setattr(svc, "_continuity_proposal", _slow_prop)

    start_box: dict[str, Any] = {}
    t_start = threading.Thread(
        target=lambda: start_box.update(svc.start(symbols_override=["ZYDUSLIFE"])),
        daemon=True,
    )
    t_start.start()
    assert entered.wait(timeout=2.0)

    # Cancel MUST return immediately without blocking on _continuity_proposal SQLite work!
    t0 = time.perf_counter()
    c_res = svc.cancel()
    cancel_ms = (time.perf_counter() - t0) * 1000.0
    assert c_res["ok"] is True
    assert c_res["cancel_acknowledged"] is True
    assert cancel_ms < 100.0

    release.set()
    t_start.join(timeout=2.0)
    assert not t_start.is_alive()
    assert start_box.get("cancelled") is True
    assert svc.snapshot()["run_state"] == "IDLE"
    assert svc.snapshot()["busy"] is False
    assert broker_calls == 0
