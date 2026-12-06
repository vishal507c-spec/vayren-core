"""Shared exclusion policy: exact date, every writer, idempotent cleanup."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

from data.candle_maintenance import (
    count_excluded_rows,
    purge_excluded_sessions,
)
from data.candle_policy import (
    clip_excluded,
    exclusion_bounds,
    exclusion_notice,
    filter_excluded_candles,
    has_eligible_day,
    is_excluded,
)
from data.candle_store import write_candles
from data.historical_download_engine import CandleDB, DLState, DownloadQueue, SymbolInfo


def _epoch(day: str, hour: int = 9, minute: int = 15) -> int:
    return int(datetime.fromisoformat(f"{day}T{hour:02d}:{minute:02d}:00").timestamp())


def test_only_the_exact_date_is_excluded() -> None:
    assert is_excluded("2026-12-05")
    assert is_excluded(datetime(2026, 12, 5, 10, 45))
    # Not every Saturday, and not every 5 December.
    assert not is_excluded("2026-12-12")
    assert not is_excluded("2025-12-05")
    assert not is_excluded("2026-12-04")
    assert not is_excluded("2026-12-06")
    assert exclusion_bounds("2026-12-05") == (
        "2026-12-05 00:00:00",
        "2026-12-06 00:00:00",
    )
    assert "05 Dec 2026" in exclusion_notice()


def test_a_040506_response_drops_only_the_05th() -> None:
    rows = [
        {
            "date": datetime(2026, 12, 4, 15, 15),
            "open": 1,
            "high": 1,
            "low": 1,
            "close": 1,
            "volume": 1,
        },
        {
            "date": datetime(2026, 12, 5, 10, 45),
            "open": 1,
            "high": 1,
            "low": 1,
            "close": 1,
            "volume": 1,
        },
        {
            "date": datetime(2026, 12, 6, 9, 15),
            "open": 1,
            "high": 1,
            "low": 1,
            "close": 1,
            "volume": 1,
        },
    ]
    kept, dropped = filter_excluded_candles(rows)
    assert dropped == 1
    assert [r["date"].day for r in kept] == [4, 6]


def test_tuple_rows_are_filtered_by_their_epoch() -> None:
    rows = [
        (_epoch("2026-12-04"), 1, 1, 1, 1, 1),
        (_epoch("2026-12-05"), 1, 1, 1, 1, 1),
        (_epoch("2026-12-06"), 1, 1, 1, 1, 1),
    ]
    kept, dropped = filter_excluded_candles(rows)
    assert dropped == 1
    assert len(kept) == 2


def test_range_clipping_skips_an_excluded_day_in_the_middle() -> None:
    start = datetime(2026, 12, 4)
    end = datetime(2026, 12, 6, 23, 59)
    segments = clip_excluded(start, end)
    assert len(segments) == 2
    assert segments[0] == (start, datetime(2026, 12, 4, 23, 59, 59))
    assert segments[1] == (datetime(2026, 12, 6), end)
    for seg_from, seg_to in segments:
        assert not (seg_from <= datetime(2026, 12, 5, 12) <= seg_to)
    # A window that is only the excluded day has no eligible work at all.
    assert clip_excluded(datetime(2026, 12, 5), datetime(2026, 12, 5, 23, 59)) == []
    assert not has_eligible_day(datetime(2026, 12, 5), datetime(2026, 12, 5, 23, 59))


def test_download_queue_never_plans_the_excluded_day() -> None:
    queue = DownloadQueue()
    info = SymbolInfo(
        symbol="NEWSTOCK",
        interval="15minute",
        state=DLState.NOT_STARTED,
        earliest=None,
        latest=None,
        row_count=0,
        trading_days=0,
    )
    queue.build_from_scan(
        [info],
        {"NEWSTOCK": 1},
        start_dt=datetime(2026, 12, 4),
        end_dt=datetime(2026, 12, 6, 23, 59),
    )
    jobs = queue.jobs_for("NEWSTOCK", "15minute")
    assert jobs, "eligible days on both sides must still be planned"
    for job in jobs:
        assert not (job.from_dt <= datetime(2026, 12, 5, 12) <= job.to_dt)


def test_commit_chunk_drops_excluded_rows_and_blocks_non_15m_checkpoints(
    tmp_path: Path,
) -> None:
    import pytest

    db_path = tmp_path / "POLICY.db"
    db = CandleDB(str(db_path))
    db.connect()
    try:
        candles = [
            {
                "date": datetime(2026, 12, 4, 15, 15),
                "open": 1,
                "high": 2,
                "low": 1,
                "close": 2,
                "volume": 5,
            },
            {
                "date": datetime(2026, 12, 5, 10, 45),
                "open": 1,
                "high": 2,
                "low": 1,
                "close": 2,
                "volume": 5,
            },
            {
                "date": datetime(2026, 12, 6, 9, 15),
                "open": 1,
                "high": 2,
                "low": 1,
                "close": 2,
                "volume": 5,
            },
        ]
        with pytest.raises(ValueError, match="only 15m intervals"):
            db.commit_chunk(
                candles,
                checkpoint_type="CHECKPOINT_30m",
                checkpoint_value="2026-12-04..2026-12-06|rows=3",
            )
        inserted = db.commit_chunk(
            candles,
            checkpoint_type="CHECKPOINT_15m",
            checkpoint_value="2026-12-04..2026-12-06|rows=3",
        )
        assert inserted == 2
        with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) as check:
            stamps = [row[0] for row in check.execute("SELECT candle_time FROM ohlcv ORDER BY 1")]
        assert stamps == ["2026-12-04 15:15:00", "2026-12-06 09:15:00"]
    finally:
        db.close()


def test_candle_store_skips_excluded_rows_for_new_symbols(tmp_path: Path) -> None:
    report = write_candles(
        tmp_path,
        "BRANDNEW",
        [
            (_epoch("2026-12-04"), 10, 11, 9, 10.5, 100),
            (_epoch("2026-12-05"), 10, 11, 9, 10.5, 100),
        ],
    )
    assert report.written == 1
    assert report.excluded == 1
    assert report.first.startswith("2026-12-04")
    assert count_excluded_rows(tmp_path) == {}


def test_cleanup_is_idempotent_and_restorable(tmp_path: Path) -> None:
    db_path = tmp_path / "CLEANME.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "CREATE TABLE ohlcv (candle_time TEXT PRIMARY KEY, open REAL, high REAL, "
            "low REAL, close REAL, volume INTEGER)"
        )
        conn.execute(
            "CREATE TABLE history_boundaries (boundary_type TEXT, boundary_date TEXT, "
            "verified INTEGER, verified_at TEXT)"
        )
        conn.executemany(
            "INSERT INTO ohlcv VALUES (?, 1, 1, 1, 1, 1)",
            [
                ("2026-12-04 15:15:00",),
                ("2026-12-05 09:30:00",),
                ("2026-12-05 10:45:00",),
                ("2026-12-06 09:15:00",),
            ],
        )
        conn.execute(
            "INSERT INTO history_boundaries VALUES "
            "('CHECKPOINT_15m', '2026-12-02..2026-12-05|rows=60', 0, 'x')"
        )
        conn.execute(
            "INSERT INTO history_boundaries VALUES ('LISTING_START', '2016-06-10', 1, 'x')"
        )

    backup = tmp_path / "backup"
    first = purge_excluded_sessions(tmp_path, backup)
    assert first.total_deleted == 2
    assert first.backed_up["CLEANME.db"] == 4
    assert count_excluded_rows(tmp_path) == {}

    second = purge_excluded_sessions(tmp_path)
    assert second.total_deleted == 0, "a second run must be a safe no-op"

    with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) as conn:
        stamps = [row[0] for row in conn.execute("SELECT candle_time FROM ohlcv ORDER BY 1")]
        boundaries = [
            row[0] for row in conn.execute("SELECT boundary_type FROM history_boundaries")
        ]
    assert stamps == ["2026-12-04 15:15:00", "2026-12-06 09:15:00"]
    assert boundaries == ["LISTING_START"], "unrelated history metadata is preserved"

    # The verified backup still holds the pre-cleanup rows.
    with sqlite3.connect(f"file:{backup / 'CLEANME.db'}?mode=ro", uri=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM ohlcv").fetchone()[0] == 4


def test_policy_survives_a_restart() -> None:
    import importlib

    import data.candle_policy as policy

    restarted = importlib.reload(policy)
    assert restarted.is_excluded("2026-12-05")
    assert restarted.EXCLUDED_SESSIONS
