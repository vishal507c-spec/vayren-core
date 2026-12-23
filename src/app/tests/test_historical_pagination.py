"""Regression tests for keyset historical pagination and DB boundary verification."""

from __future__ import annotations

import sqlite3
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from app.headless import _load_older_bars  # noqa: E402
from app.services.market_data_service import MarketDataError, MarketDataService  # noqa: E402


def _make_bars(
    count: int,
    *,
    start_day: date = date(2024, 1, 1),
    gap_after: tuple[int, int] | None = None,
) -> list[tuple[str, float, float, float, float, int]]:
    rows: list[tuple[str, float, float, float, float, int]] = []
    cur = start_day
    px = 100.0
    slot = 0
    while len(rows) < count:
        if gap_after is not None and len(rows) == gap_after[0]:
            cur += timedelta(days=gap_after[1])
            slot = 0
        if cur.weekday() >= 5:
            cur += timedelta(days=1)
            continue
        hh = (9 * 60 + 15 + slot * 15) // 60
        mm = (9 * 60 + 15 + slot * 15) % 60
        stamp = f"{cur.isoformat()} {hh:02d}:{mm:02d}:00"
        delta = ((len(rows) % 13) - 6) * 0.25
        o = round(px, 2)
        c = round(max(10.0, px + delta), 2)
        h = round(max(o, c) + 0.5, 2)
        lo = round(max(1.0, min(o, c) - 0.5), 2)
        px = c
        rows.append((stamp, o, h, lo, c, 1000 + (len(rows) % 50) * 10))
        slot += 1
        if slot >= 25:
            slot = 0
            cur += timedelta(days=1)
    return rows


def _write_db(path: Path, rows: list[tuple[str, float, float, float, float, int]]) -> None:
    con = sqlite3.connect(str(path))
    try:
        con.execute(
            "CREATE TABLE IF NOT EXISTS ohlcv ("
            "candle_time TEXT PRIMARY KEY, open REAL, high REAL, "
            "low REAL, close REAL, volume INTEGER)"
        )
        con.executemany(
            "INSERT OR REPLACE INTO ohlcv "
            "(candle_time, open, high, low, close, volume) VALUES (?, ?, ?, ?, ?, ?)",
            rows,
        )
        con.commit()
    finally:
        con.close()


def _walk_all_pages(
    svc: MarketDataService, symbol: str, tf: str, page_size: int
) -> tuple[list, bool, str]:
    page = svc.get_history_page(symbol, tf, before=None, limit=page_size)
    collected = list(page.bars)
    has_older = page.has_older
    verified = page.history_start_verified
    start_ts = page.history_start_time
    guard = 0
    while has_older and collected:
        guard += 1
        assert guard < 200, "Pagination failed to terminate"
        cursor = str(collected[0].timestamp)
        prev = svc.get_history_page(symbol, tf, before=cursor, limit=page_size)
        if not prev.bars:
            has_older = prev.has_older
            verified = prev.history_start_verified
            start_ts = prev.history_start_time
            break
        assert all(str(b.timestamp) < cursor for b in prev.bars), "Overlap across page boundary"
        collected = list(prev.bars) + collected
        has_older = prev.has_older
        verified = prev.history_start_verified
        start_ts = prev.history_start_time
    return collected, verified, start_ts


@pytest.mark.parametrize("size", [2, 100, 1000, 1001, 10_000])
def test_keyset_pagination_matches_full_history_exact(tmp_path: Path, size: int) -> None:
    db_path = tmp_path / "SYN.db"
    rows = _make_bars(size)
    _write_db(db_path, rows)
    svc = MarketDataService(tmp_path)

    full = svc.get_bars("SYN", "15m", None)
    walked, verified, start_ts = _walk_all_pages(svc, "SYN", "15m", page_size=250)

    assert len(walked) == len(full)
    assert [(b.timestamp, b.open, b.high, b.low, b.close, b.volume) for b in walked] == [
        (b.timestamp, b.open, b.high, b.low, b.close, b.volume) for b in full
    ]
    assert verified is True
    assert start_ts == full[0].timestamp


def test_single_row_db_fails_closed_without_false_marker(tmp_path: Path) -> None:
    _write_db(tmp_path / "ONE.db", _make_bars(1))
    svc = MarketDataService(tmp_path)
    with pytest.raises(MarketDataError, match="only 1 usable candle"):
        svc.get_history_page("ONE", "15m", before=None, limit=100)


def test_empty_db_never_reports_verified_start(tmp_path: Path) -> None:
    _write_db(tmp_path / "EMPTY.db", [])
    svc = MarketDataService(tmp_path)
    has_older, verified, start_ts = svc.history_boundary("EMPTY", "15m", ())
    assert has_older is False
    assert verified is False
    assert start_ts == ""


def test_exact_page_limit_boundary_verifies_start(tmp_path: Path) -> None:
    _write_db(tmp_path / "EXACT.db", _make_bars(300))
    svc = MarketDataService(tmp_path)
    page = svc.get_history_page("EXACT", "15m", before=None, limit=300)
    assert len(page.bars) == 300
    assert page.has_older is False
    assert page.history_start_verified is True
    assert page.history_start_time == page.bars[0].timestamp


def test_large_internal_gap_never_triggers_false_start(tmp_path: Path) -> None:
    rows = _make_bars(600, gap_after=(300, 730))
    _write_db(tmp_path / "GAPPED.db", rows)
    svc = MarketDataService(tmp_path)

    full = svc.get_bars("GAPPED", "15m", None)
    page1 = svc.get_history_page("GAPPED", "15m", before=None, limit=300)
    assert page1.has_older is True
    assert page1.history_start_verified is False

    walked, verified, start_ts = _walk_all_pages(svc, "GAPPED", "15m", page_size=200)
    assert len(walked) == len(full)
    assert verified is True
    assert start_ts == full[0].timestamp


@pytest.mark.parametrize("tf", ["30m", "45m", "1h", "2h", "4h", "1D", "1W"])
def test_aggregated_timeframes_match_full_history_across_pages(tmp_path: Path, tf: str) -> None:
    _write_db(tmp_path / "AGG.db", _make_bars(2500))
    svc = MarketDataService(tmp_path)
    full = svc.get_bars("AGG", tf, None)
    walked, verified, start_ts = _walk_all_pages(svc, "AGG", tf, page_size=120)
    assert len(walked) == len(full)
    assert [(b.timestamp, b.open, b.high, b.low, b.close, b.volume) for b in walked] == [
        (b.timestamp, b.open, b.high, b.low, b.close, b.volume) for b in full
    ]
    assert verified is True
    assert start_ts == full[0].timestamp


def test_older_rows_inserted_later_invalidate_boundary(tmp_path: Path) -> None:
    db_path = tmp_path / "GROW.db"
    later = _make_bars(300, start_day=date(2025, 1, 2))
    earlier = _make_bars(200, start_day=date(2024, 6, 3))
    _write_db(db_path, later)
    svc = MarketDataService(tmp_path)

    p1 = svc.get_history_page("GROW", "15m", before=None, limit=500)
    assert p1.history_start_verified is True
    assert p1.history_start_time == later[0][0]

    # Insert earlier history later; boundary check re-evaluates live SQLite state.
    _write_db(db_path, earlier + later)
    has_older, verified, start_ts = svc.history_boundary("GROW", "15m", p1.bars)
    assert has_older is True
    assert verified is False
    assert start_ts == ""

    p2 = svc.get_history_page("GROW", "15m", before=p1.bars[0].timestamp, limit=500)
    assert len(p2.bars) == 200
    assert p2.has_older is False
    assert p2.history_start_verified is True
    assert p2.history_start_time == earlier[0][0]


def test_db_error_is_recoverable_never_false_start() -> None:
    class _FailingRepo:
        def get_history_page(self, *_args, **_kwargs):
            raise RuntimeError("database is locked")

    res = _load_older_bars(
        _FailingRepo(),
        {
            "symbol": "AVANTIFEED",
            "timeframe": "30m",
            "before": "2026-07-08 15:15:00",
            "limit": 2000,
            "generation": 7,
        },
    )
    assert res["recoverable_error"] is True
    assert res["has_more_bars"] is True
    assert res["history_start_verified"] is False
    assert res["history_start_time"] == ""
    assert "locked" in res["error"]


def test_load_older_bars_endpoint_and_real_db_readonly_if_present() -> None:
    real_dir = Path(r"D:\ZerodhaTradingData")
    if not (real_dir / "AVANTIFEED.db").is_file():
        pytest.skip("Original CandleDB not present in this environment")
    svc = MarketDataService(real_dir)
    t0 = time.perf_counter()
    p0 = svc.get_history_page("AVANTIFEED", "30m", before=None, limit=1500)
    p0_ms = (time.perf_counter() - t0) * 1000.0
    assert p0.has_older is True
    assert p0.history_start_verified is False

    t1 = time.perf_counter()
    p1 = svc.get_history_page("AVANTIFEED", "30m", before=p0.bars[0].timestamp, limit=2000)
    p1_ms = (time.perf_counter() - t1) * 1000.0
    assert len(p1.bars) > 0
    assert p1.bars[-1].timestamp < p0.bars[0].timestamp
    assert p1.has_older is True
    assert p1_ms < 250.0, f"Uncached page took {p1_ms:.2f}ms"
    assert p0_ms < 500.0

    # Walk AVANTIFEED 30m completely to verified start of history.
    walked, verified, start_ts = _walk_all_pages(svc, "AVANTIFEED", "30m", page_size=4000)
    assert verified is True
    assert start_ts == "2016-06-10 09:15:00"
    assert len(walked) == 33812
    # Ensure UTC-independent IST string formatting stays intact (spot check).
    dt = datetime.strptime(start_ts, "%Y-%m-%d %H:%M:%S")
    assert dt.year == 2016 and dt.month == 6 and dt.day == 10
