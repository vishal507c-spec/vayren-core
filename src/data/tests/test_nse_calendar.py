"""Comprehensive tests for the centralized Smart NSE Equity Trading Calendar."""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from data.candle_policy import EXCLUDED_SESSIONS
from data.candle_store import inspect_range_coverage
from data.historical_download_engine import (
    DLState,
    DownloadQueue,
    SymbolInfo,
    is_trading_day,
    next_trading_day,
)
from data.nse_calendar import (
    BUNDLED_CALENDAR_PATH,
    IST,
    STATUS_HOLIDAY,
    STATUS_INTERRUPTED,
    STATUS_REGULAR_TRADING,
    STATUS_SPECIAL_SESSION,
    STATUS_UNKNOWN,
    STATUS_WEEKEND,
    SmartNseCalendar,
    get_smart_nse_calendar,
    to_ist_date,
)
from data.settings import NSE_HOLIDAYS, NSE_SPECIAL_SESSIONS


def _make_isolated_calendar(tmp_path: Path) -> SmartNseCalendar:
    return SmartNseCalendar(
        store_path=tmp_path / "nse_equity_calendar.json",
        bundled_path=BUNDLED_CALENDAR_PATH,
    )


def test_all_years_2016_through_2026_and_leap_years(tmp_path: Path) -> None:
    cal = _make_isolated_calendar(tmp_path)
    for year in range(2016, 2027):
        s = cal.year_summary(year)
        expected_days = 366 if year in (2016, 2020, 2024) else 365
        assert s.total_days == expected_days
        assert (
            s.regular_trading_days
            + s.full_holidays_weekday
            + s.full_holidays_weekend
            + s.weekend_closures_non_holiday
            + s.special_sessions
            + s.interrupted_days
            + s.unknown_days
            == s.total_days
        )
        assert s.unknown_days == 0
        assert s.total_full_holidays >= 15
        assert s.special_sessions >= 1
    # Verify yearly summary cache returns identical object on repeat call.
    assert cal.year_summary(2026) is cal.year_summary(2026)


def test_regular_and_weekend_holidays_and_false_holidays_removed(tmp_path: Path) -> None:
    cal = _make_isolated_calendar(tmp_path)
    assert len(cal.holidays_set()) == 201
    assert cal.holidays_set() == NSE_HOLIDAYS

    # Regular weekday holidays across 2016..2026.
    for iso in ("2016-01-26", "2019-04-29", "2023-06-29", "2024-01-22", "2026-01-15", "2026-12-25"):
        info = cal.classify_day(iso)
        assert info.status == STATUS_HOLIDAY
        assert info.is_trading_day is False
        assert info.verified is True
        assert info.circular_ref != ""
        assert info.source_url.startswith("https://")

    # Revised holiday preserves moved_from metadata.
    eid_2023 = cal.get_holiday("2023-06-29")
    assert eid_2023 is not None
    assert eid_2023.moved_from == "2023-06-28"

    # Weekend holidays are still recorded as HOLIDAY with is_weekend=True.
    for iso in ("2016-10-02", "2020-01-26", "2026-02-15", "2026-03-21"):
        info = cal.classify_day(iso)
        assert info.status == STATUS_HOLIDAY
        assert info.is_weekend is True
        assert info.is_trading_day is False

    # Previously erroneous holidays in old settings.py are completely gone.
    for bogus in (
        "2024-05-23",
        "2024-10-14",
        "2024-11-01",
        "2025-04-21",
        "2025-10-20",
        "2025-10-23",
        "2026-03-20",
        "2026-04-02",
        "2026-07-25",
        "2026-09-16",
    ):
        assert bogus not in NSE_HOLIDAYS


def test_special_sessions_override_holidays_and_weekends_and_multi_windows(
    tmp_path: Path,
) -> None:
    cal = _make_isolated_calendar(tmp_path)
    # All 17 special sessions verified (11 Muhurat + 3 Budget + 1 Full-Day DR + 2 Multi-Window DR).
    assert len(cal.special_sessions_map()) == 17
    assert len(NSE_SPECIAL_SESSIONS) == 17

    # Corrected Muhurat timings verified against NSE circulars.
    assert cal.classify_day("2024-11-01").windows == (("18:00", "19:00"),)
    assert cal.classify_day("2025-10-21").windows == (("13:45", "14:45"),)
    assert cal.classify_day("2026-11-08").windows == (("14:20", "15:30"),)

    # Special Saturday & Sunday trading overrides weekend closure.
    for iso in ("2020-02-01", "2024-01-20", "2025-02-01", "2026-02-01", "2026-11-08"):
        info = cal.classify_day(iso)
        assert info.status == STATUS_SPECIAL_SESSION
        assert info.is_weekend is True
        assert info.is_trading_day is True
        assert info.verified is True

    # Multiple trading windows in one day (DR sessions).
    for iso in ("2024-03-02", "2024-05-18"):
        info = cal.classify_day(iso)
        assert info.status == STATUS_SPECIAL_SESSION
        assert info.windows == (("09:15", "10:00"), ("11:30", "12:30"))


def test_friday_to_monday_continuity_and_timezone_ist(tmp_path: Path) -> None:
    cal = _make_isolated_calendar(tmp_path)
    # Normal Fri -> Mon skips Sat & Sun.
    assert cal.next_trading_day(date(2026, 12, 11)) == date(2026, 12, 14)
    # Fri before Budget Sunday 2026-02-01 -> next trading day is Sunday!
    assert cal.next_trading_day(date(2026, 1, 30)) == date(2026, 2, 1)
    # Fri 2026-12-25 is Christmas -> skips Sat/Sun/Fri to Mon 2026-12-28.
    assert cal.next_trading_day(date(2026, 12, 24)) == date(2026, 12, 28)
    # Engine wrapper matches.
    assert next_trading_day(datetime(2026, 12, 11, 15, 15)) == datetime(2026, 12, 14, 15, 15)
    assert is_trading_day(datetime(2026, 2, 1, 10, 0)) is True
    assert is_trading_day(datetime(2026, 1, 26, 10, 0)) is False

    # UTC timestamp crossing midnight maps to IST trading date.
    utc_late = datetime(2026, 12, 14, 20, 0, tzinfo=IST) - timedelta(hours=5, minutes=30)
    assert to_ist_date(utc_late) == date(2026, 12, 14)


def test_user_exclusion_remains_separate_from_exchange_holidays(tmp_path: Path) -> None:
    cal = _make_isolated_calendar(tmp_path)
    assert date(2026, 12, 5) in EXCLUDED_SESSIONS
    assert "2026-12-05" not in cal.holidays_set()
    assert cal.classify_day("2026-12-05").status == STATUS_WEEKEND


def test_unknown_future_dates_never_become_confirmed_holidays(tmp_path: Path) -> None:
    cal = _make_isolated_calendar(tmp_path)
    info = cal.classify_day("2027-01-26")
    assert info.status == STATUS_UNKNOWN
    assert info.verified is False
    assert cal.is_confirmed_closed("2027-01-26") is False
    assert cal.range_has_possible_trading_session("2027-01-01", "2027-01-03") is True


def test_holiday_only_queue_has_zero_jobs_and_multiday_preserves_batching() -> None:
    def _info(sym: str, start: datetime, end: datetime) -> SymbolInfo:
        return SymbolInfo(
            symbol=sym,
            interval="15minute",
            state=DLState.PARTIAL_DOWNLOAD,
            earliest=datetime(2020, 1, 1, 9, 15),
            latest=datetime(2025, 1, 1, 15, 15),
            row_count=1000,
            trading_days=40,
            missing_ranges=((start, end),),
        )

    q = DownloadQueue()
    # 1) Holiday-only + weekend-only spans -> ZERO broker jobs!
    q.build_from_scan(
        [
            _info("NEWSTOCK", datetime(2026, 1, 26, 9, 15), datetime(2026, 1, 26, 15, 29)),
            _info("NEWSTOCK", datetime(2026, 12, 12, 9, 15), datetime(2026, 12, 13, 15, 29)),
            _info("NEWSTOCK", datetime(2026, 10, 2, 9, 15), datetime(2026, 10, 4, 15, 29)),
        ],
        {"NEWSTOCK": 1},
        start_dt=datetime(2026, 1, 1, 0, 0),
        end_dt=datetime(2026, 12, 31, 23, 59, 59),
    )
    assert q.total() == 0

    # 2) Multi-day range containing holidays stays ONE batched job (no fragmentation).
    q.build_from_scan(
        [_info("NEWSTOCK", datetime(2026, 1, 20, 9, 15), datetime(2026, 2, 5, 15, 29))],
        {"NEWSTOCK": 1},
        start_dt=datetime(2026, 1, 1, 0, 0),
        end_dt=datetime(2026, 12, 31, 23, 59, 59),
    )
    assert q.total() == 1
    jobs = q.jobs_for("NEWSTOCK", "15minute")
    assert len(jobs) == 1
    job = jobs[0]
    assert job.from_dt.date() == date(2026, 1, 20)
    assert job.to_dt.date() == date(2026, 2, 5)

    # 3) Special Sunday Budget session 2026-02-01 IS queued (not skipped as weekend).
    q.build_from_scan(
        [_info("NEWSTOCK", datetime(2026, 2, 1, 9, 15), datetime(2026, 2, 1, 15, 29))],
        {"NEWSTOCK": 1},
        start_dt=datetime(2026, 1, 1, 0, 0),
        end_dt=datetime(2026, 12, 31, 23, 59, 59),
    )
    assert q.total() == 1


def test_verified_interruption_partial_db_skips_broken_morning_chunk(tmp_path: Path) -> None:
    db_file = tmp_path / "TESTSYM.db"
    conn = sqlite3.connect(str(db_file))
    conn.execute(
        "CREATE TABLE ohlcv (candle_time TEXT PRIMARY KEY, open REAL, high REAL, "
        "low REAL, close REAL, volume INTEGER)"
    )
    # Seed 2017-07-10 afternoon candles (12:30..15:15 = 12 bars, mirroring real NSE halt).
    rows = []
    cur = datetime(2017, 7, 10, 12, 30)
    while cur <= datetime(2017, 7, 10, 15, 15):
        rows.append((cur.strftime("%Y-%m-%d %H:%M:%S"), 100.0, 101.0, 99.0, 100.5, 1000))
        cur += timedelta(minutes=15)
    conn.executemany("INSERT INTO ohlcv VALUES (?,?,?,?,?,?)", rows)
    conn.commit()
    conn.close()

    cov = inspect_range_coverage(
        db_file,
        datetime(2017, 7, 10, 0, 0),
        datetime(2017, 7, 10, 23, 59, 59),
        now_ist=datetime(2026, 12, 20, 10, 0),
    )
    assert cov.missing_ranges == ()
    assert cov.present_valid_slots == 12
    assert "2017-07-10:verified_trading_interruption" in cov.special_session_uncertain

    # Brand-new stock with empty DB still sees 2017-07-10 as fetchable (never swallowed).
    empty_cov = inspect_range_coverage(
        tmp_path / "ABSENT.db",
        datetime(2017, 7, 10, 0, 0),
        datetime(2017, 7, 10, 23, 59, 59),
        now_ist=datetime(2026, 12, 20, 10, 0),
    )
    assert len(empty_cov.missing_ranges) == 1


def test_future_year_addition_revisions_cancellations_duplicates_and_conflicts(
    tmp_path: Path,
) -> None:
    cal = _make_isolated_calendar(tmp_path)
    api_payload: dict[str, Any] = {
        "CM": [
            {"tradingDate": "26-Jan-2027", "Description": "Republic Day"},
            {"tradingDate": "26-Jan-2027", "Description": "Republic Day"},  # exact duplicate
            {"tradingDate": "15-Aug-2027", "Description": "Independence Day"},
            {"tradingDate": "25-Dec-2026", "Description": "Christmas Day Revised"},
        ]
    }
    res = cal.check_and_update(
        force=True,
        fetcher=lambda: api_payload,
        now_ist=datetime(2026, 12, 20, 10, 0, tzinfo=IST),
    )
    assert res.ok is True
    assert res.applied is True
    assert res.added_years == (2027,)
    assert "2027-01-26" in res.added_holidays
    assert "2027-08-15" in res.added_holidays
    assert cal.through_date == date(2027, 12, 31)
    assert cal.classify_day("2027-01-26").status == STATUS_HOLIDAY
    # Revised name without allow_revision=True is held in conflicts without clobbering.
    xmas_before = cal.get_holiday("2026-12-25")
    assert xmas_before is not None
    assert xmas_before.name == "Christmas"
    assert any(c.conflict_type == "REVISED_HOLIDAY_NAME" for c in res.conflicts)
    assert any(c.conflict_type == "MISSING_IN_UPDATE" for c in res.conflicts)

    # Explicit revision & cancellation apply cleanly.
    res2 = cal.apply_official_api_payload(
        {"CM": [{"tradingDate": "25-Dec-2026", "Description": "Christmas Day Revised"}]},
        allow_revision=True,
        allow_cancellation=True,
        now_ist=datetime(2026, 12, 20, 11, 0, tzinfo=IST),
    )
    assert res2.ok is True
    assert "2026-12-25" in res2.revised_holidays
    assert len(res2.cancelled_holidays) > 0
    xmas_after = cal.get_holiday("2026-12-25")
    assert xmas_after is not None
    assert xmas_after.name == "Christmas Day Revised"
    # 2027 wasn't reported in res2, so 2027 holidays MUST NOT be cancelled.
    assert cal.is_holiday("2027-01-26") is True


def test_offline_failure_corruption_recovery_and_atomic_rollback(tmp_path: Path) -> None:
    store = tmp_path / "nse_equity_calendar.json"
    cal = SmartNseCalendar(store_path=store, bundled_path=BUNDLED_CALENDAR_PATH)
    before_count = len(cal.holidays_set())

    # Offline failure preserves last verified calendar and records error.
    def _boom() -> dict[str, Any]:
        raise ConnectionError("network unreachable")

    res = cal.check_and_update(
        force=True,
        fetcher=_boom,
        now_ist=datetime(2026, 12, 20, 12, 0, tzinfo=IST),
    )
    assert res.ok is False
    assert res.applied is False
    assert len(cal.holidays_set()) == before_count
    assert "network unreachable" in cal.last_update_error

    # Write a valid update so .bak exists, then corrupt runtime file -> recovers from .bak.
    cal.apply_official_api_payload(
        {"CM": [{"tradingDate": "26-Jan-2027", "Description": "Republic Day"}]},
        now_ist=datetime(2026, 12, 20, 12, 5, tzinfo=IST),
    )
    cal.apply_official_api_payload(
        {"CM": [{"tradingDate": "15-Aug-2027", "Description": "Independence Day"}]},
        now_ist=datetime(2026, 12, 20, 12, 6, tzinfo=IST),
    )
    bak = store.with_suffix(store.suffix + ".bak")
    assert bak.is_file()
    store.write_text("{corrupt json", encoding="utf-8")
    recovered_bak = SmartNseCalendar(store_path=store, bundled_path=BUNDLED_CALENDAR_PATH)
    assert recovered_bak.recovered_from == "backup"
    assert recovered_bak.is_holiday("2027-01-26") is True

    # Corrupt both runtime & backup -> recovers cleanly from bundled seed JSON.
    bak.write_text("not-json-either", encoding="utf-8")
    recovered_seed = SmartNseCalendar(store_path=store, bundled_path=BUNDLED_CALENDAR_PATH)
    assert recovered_seed.recovered_from == "bundled"
    assert len(recovered_seed.holidays_set()) == 201

    # Atomic replace failure rolls back / leaves existing valid file untouched.
    valid_text = json.dumps(json.loads(BUNDLED_CALENDAR_PATH.read_text(encoding="utf-8")))
    store.write_text(valid_text, encoding="utf-8")
    with patch("data.nse_calendar.os.replace", side_effect=OSError("disk full")):
        res_fail = recovered_seed.apply_official_api_payload(
            {"CM": [{"tradingDate": "26-Jan-2028", "Description": "Republic Day"}]},
            now_ist=datetime(2026, 12, 20, 12, 10, tzinfo=IST),
        )
    assert res_fail.ok is False
    assert json.loads(store.read_text(encoding="utf-8"))["through_date"] == "2026-12-31"
    assert recovered_seed.is_holiday("2028-01-26") is False


def test_daily_check_runs_once_per_day_and_catches_up(tmp_path: Path) -> None:
    cal = _make_isolated_calendar(tmp_path)
    calls = 0

    def _fetcher() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {"CM": [{"tradingDate": "26-Jan-2027", "Description": "Republic Day"}]}

    # Same day as bundled last_checked_date (2026-12-20) -> skipped.
    assert cal.needs_daily_check(datetime(2026, 12, 20, 15, 0, tzinfo=IST)) is False
    r1 = cal.check_and_update(
        force=False, fetcher=_fetcher, now_ist=datetime(2026, 12, 20, 15, 0, tzinfo=IST)
    )
    assert r1.ok is True and calls == 0

    # Missed day catch-up (2026-12-22) -> runs once, then skips second call same day.
    r2 = cal.check_and_update(
        force=False, fetcher=_fetcher, now_ist=datetime(2026, 12, 22, 8, 0, tzinfo=IST)
    )
    assert r2.ok is True and calls == 1
    r3 = cal.check_and_update(
        force=False, fetcher=_fetcher, now_ist=datetime(2026, 12, 22, 20, 0, tzinfo=IST)
    )
    assert r3.ok is True and calls == 1


@pytest.mark.parametrize("symbol_count", [530, 1000, 5000])
def test_universal_shared_calendar_scale_no_per_symbol_load(symbol_count: int) -> None:
    cal = get_smart_nse_calendar()
    symbols = [f"SYNTH{i:04d}" for i in range(symbol_count)]
    t0 = time.perf_counter()
    checked = 0
    for _sym in symbols:
        # Shared in-memory lookup across arbitrary symbol counts without JSON reload.
        assert cal.classify_day("2026-01-26").status == STATUS_HOLIDAY
        assert cal.classify_day("2026-02-01").status == STATUS_SPECIAL_SESSION
        assert cal.classify_day("2017-07-10").status == STATUS_INTERRUPTED
        assert cal.classify_day("2026-12-18").status == STATUS_REGULAR_TRADING
        checked += 1
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert checked == symbol_count
    # Generous CI ceiling — expected well under 25 ms even at 5,000 symbols.
    assert elapsed_ms < 250.0


def test_live_shaped_aliases_and_muhurat_asterisk_never_poison_closed_dates(
    tmp_path: Path,
) -> None:
    cal = _make_isolated_calendar(tmp_path)
    live_shaped_2026_plus_2027 = {
        "CM": [
            {
                "tradingDate": "15-Jan-2026",
                "description": "Municipal Corporation Election - Maharashtra",
            },
            {"tradingDate": "15-Feb-2026", "description": "Mahashivratri"},
            {"tradingDate": "21-Mar-2026", "description": "Id-Ul-Fitr (Ramadan Eid)"},
            {"tradingDate": "26-Mar-2026", "description": "Shri Ram Navami"},
            {"tradingDate": "31-Mar-2026", "description": "Shri Mahavir Jayanti"},
            {"tradingDate": "14-Apr-2026", "description": "Dr. Baba Saheb Ambedkar Jayanti"},
            {"tradingDate": "28-May-2026", "description": "Bakri Id"},
            {"tradingDate": "10-Nov-2026", "description": "Diwali-Balipratipada"},
            {"tradingDate": "24-Nov-2026", "description": "Prakash Gurpurb Sri Guru Nanak Dev"},
            {"tradingDate": "08-Nov-2026", "description": "Diwali Laxmi Pujan*"},
            {"tradingDate": "29-Oct-2027", "description": "Diwali Laxmi Pujan*"},
            {"tradingDate": "26-Jan-2028", "description": "Republic Day"},
        ]
    }
    res = cal.apply_official_api_payload(
        live_shaped_2026_plus_2027,
        now_ist=datetime(2026, 12, 20, 12, 0, tzinfo=IST),
    )
    assert res.ok is True
    # Zero false REVISED_HOLIDAY_NAME conflicts from NSE spelling variants.
    assert not any(c.conflict_type == "REVISED_HOLIDAY_NAME" for c in res.conflicts)
    # Neither 2026-11-08 nor 2027-10-29 Muhurat asterisk rows enter closed_dates.
    assert "2026-11-08" not in cal.holidays_set()
    assert "2027-10-29" not in cal.holidays_set()
    # Future Muhurat marker is held as PENDING_MUHURAT_TIMINGS (never guessed).
    assert any(
        p.date_iso == "2027-10-29" and p.status == "PENDING_MUHURAT_TIMINGS"
        for p in cal.pending_verifications
    )
    # Future 2028 year expands automatically while 2016 history stays preserved.
    assert cal.through_date == date(2028, 12, 31)
    assert cal.is_holiday("2016-01-26") is True
    assert cal.is_holiday("2028-01-26") is True


def test_official_circulars_scan_and_verified_special_session_apply(tmp_path: Path) -> None:
    cal = _make_isolated_calendar(tmp_path)
    circ_payload = {
        "data": [
            {
                "fileDept": "NMF",
                "circDisplayNo": "NSE/NMF/78056",
                "cirDate": "20261218",
                "sub": "Specialized Investment Fund NFO",
                "circFilelink": "https://nsearchives.nseindia.in/content/circulars/NMF78056.pdf",
            },
            {
                "fileDept": "CMTR",
                "circDisplayNo": "NSE/CMTR/99001",
                "cirDate": "20270110",
                "sub": "Special Live Trading Session on Account of Union Budget",
                "circFilelink": "https://nsearchives.nseindia.com/content/circulars/CMTR99001.pdf",
            },
            {
                "fileDept": "MSD",
                "circDisplayNo": "NSE/MSD/99002",
                "cirDate": "20270215",
                "sub": "Disaster Recovery Switchover Live Trading Session on Saturday",
                "circFilelink": "https://nsearchives.nseindia.com/content/circulars/MSD99002.pdf",
            },
            {
                "fileDept": "CMTR",
                "circDisplayNo": "NSE/CMTR/99003",
                "cirDate": "20270301",
                "sub": "Revised Market Timing Notification",
                "circFilelink": "https://nsearchives.nseindia.com/content/circulars/CMTR99003.pdf",
            },
            {
                "fileDept": "SUR",
                "circDisplayNo": "NSE/SUR/99004",
                "cirDate": "20270401",
                "sub": "Trading Halt and Resumption of Trading",
                "circFilelink": "https://nsearchives.nseindia.com/content/circulars/SUR99004.pdf",
            },
            {
                "fileDept": "CMTR",
                "circDisplayNo": "NSE/CMTR/99001",  # duplicate
                "cirDate": "20270110",
                "sub": "Special Live Trading Session on Account of Union Budget",
                "circFilelink": "https://nsearchives.nseindia.com/content/circulars/CMTR99001.pdf",
            },
        ]
    }
    added = cal.ingest_official_circulars(
        circ_payload, now_ist=datetime(2027, 1, 10, 10, 0, tzinfo=IST)
    )
    assert added == 4
    refs = {p.ref for p in cal.pending_verifications}
    assert "NSE/NMF/78056" not in refs
    assert refs == {"NSE/CMTR/99001", "NSE/MSD/99002", "NSE/CMTR/99003", "NSE/SUR/99004"}
    cats = {p.ref: p.category for p in cal.pending_verifications}
    assert cats["NSE/CMTR/99001"] == "BUDGET_SESSION"
    assert cats["NSE/MSD/99002"] == "SPECIAL_WEEKEND_SESSION"
    assert cats["NSE/CMTR/99003"] == "REVISED_MARKET_TIMINGS"
    assert cats["NSE/SUR/99004"] == "TRADING_INTERRUPTION"
    # Second ingest is idempotent (0 duplicates added).
    assert cal.ingest_official_circulars(circ_payload) == 0

    # Applying an unverified / roll-forward special session is rejected.
    bad = cal.apply_verified_special_session(
        "2027-10-29",
        {
            "kind": "MUHURAT",
            "circular_ref": "NSE/CMTR/99010",
            "source_url": "https://nsearchives.nseindia.com/content/circulars/CMTR99010.pdf",
            "verified_at": "2027-10-01",
            "windows": [{"start": "18:00", "end": "19:00", "date": "2026-11-08"}],
        },
    )
    assert bad.ok is False

    # Valid verified special session applies cleanly.
    ok_res = cal.apply_verified_special_session(
        "2027-10-29",
        {
            "kind": "MUHURAT",
            "name": "Diwali Laxmi Pujan (Muhurat Trading)",
            "source": "CMTR99010",
            "circular_ref": "NSE/CMTR/99010",
            "source_url": "https://nsearchives.nseindia.com/content/circulars/CMTR99010.pdf",
            "verified_at": "2027-10-01",
            "verification_status": "VERIFIED",
            "windows": [
                {
                    "start": "18:15",
                    "end": "19:15",
                    "name": "Diwali Laxmi Pujan (Muhurat Trading)",
                    "exchange": "NSE",
                    "segment": "CAPITAL_MARKET",
                    "date": "2027-10-29",
                    "timezone": "Asia/Kolkata",
                    "session_type": "NORMAL_CTS",
                    "security_category": "ALL",
                    "circular_ref": "NSE/CMTR/99010",
                    "source_url": "https://nsearchives.nseindia.com/content/circulars/CMTR99010.pdf",
                    "verified_at": "2027-10-01",
                }
            ],
        },
    )
    assert ok_res.ok is True
    assert cal.classify_day("2027-10-29").status == STATUS_SPECIAL_SESSION
    assert cal.classify_day("2027-10-29").windows == (("18:15", "19:15"),)


def test_async_daily_catchup_runs_nonblocking_once(tmp_path: Path) -> None:
    import threading

    store = tmp_path / "nse_equity_calendar.json"
    cal = SmartNseCalendar(store_path=store, bundled_path=BUNDLED_CALENDAR_PATH)
    # Backdate last_checked_date to simulate app having been closed for 3 days.
    raw = json.loads(BUNDLED_CALENDAR_PATH.read_text(encoding="utf-8"))
    raw["last_checked_date"] = "2026-12-16"
    store.write_text(json.dumps(raw), encoding="utf-8")
    cal = SmartNseCalendar(store_path=store, bundled_path=BUNDLED_CALENDAR_PATH)

    done = threading.Event()
    calls = 0

    def _fetcher() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        done.set()
        return {"CM": [{"tradingDate": "26-Jan-2027", "description": "Republic Day"}]}

    assert cal.maybe_check_for_update_async(fetcher=_fetcher) is True
    assert done.wait(timeout=5.0) is True
    if cal._updater_thread is not None:
        cal._updater_thread.join(timeout=5.0)
    assert calls == 1
    assert cal.is_holiday("2027-01-26") is True
    # Already checked today -> second async call is a no-op.
    assert cal.maybe_check_for_update_async(fetcher=_fetcher) is False
