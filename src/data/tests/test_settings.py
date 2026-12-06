"""Settings — path resolution, interval constants."""

from datetime import date
from pathlib import Path

from data.settings import (
    INTERVAL_LABEL,
    NSE_HOLIDAYS,
    NSE_SPECIAL_SESSIONS,
    DownloadSettings,
    resolve_special_session_windows,
    special_session_status,
    validate_special_session_entry,
)


def test_data_dir_is_resolved_to_path(tmp_path: Path) -> None:
    settings = DownloadSettings(data_dir=str(tmp_path))
    assert settings.data_dir == tmp_path
    assert settings.symbols_csv == tmp_path / "symbols.csv"
    assert settings.token_file == tmp_path / "token.json"
    assert settings.logs_dir == tmp_path / "logs"
    assert settings.lock_file == tmp_path / "hist_engine.lock"


def test_explicit_overrides_win(tmp_path: Path) -> None:
    settings = DownloadSettings(
        data_dir=tmp_path,
        symbols_csv="C:/custom/symbols.csv",
        token_file="C:/custom/token.json",
        logs_dir="C:/custom/logs",
    )
    assert settings.symbols_csv == Path("C:/custom/symbols.csv")
    assert settings.token_file == Path("C:/custom/token.json")
    assert settings.logs_dir == Path("C:/custom/logs")


def test_defaults_preserve_original_engine_values() -> None:
    settings = DownloadSettings(data_dir="x")
    assert settings.chunk_days == 200
    assert settings.max_history_years == 10
    assert settings.max_retries == 5
    assert settings.max_consecutive_429 == 3
    assert settings.market_open_h == 9 and settings.market_open_m == 15
    assert settings.market_close_h == 15 and settings.market_close_m == 40
    assert settings.tail_lag_tolerance_days == 5
    assert settings.lock_stale_seconds == 120
    assert settings.max_passes == 5
    assert settings.default_interval == "15m"
    assert settings.provider == "zerodha"
    assert settings.exchange == "NSE"


def test_interval_maps_are_canonical() -> None:
    assert INTERVAL_LABEL["15m"] == "15m"
    assert set(INTERVAL_LABEL) == {"1m", "5m", "15m", "30m", "1h"}


def test_holidays_include_2024_2025_2026() -> None:
    assert "2024-01-26" in NSE_HOLIDAYS
    assert "2025-08-15" in NSE_HOLIDAYS
    assert "2026-01-26" in NSE_HOLIDAYS


def test_2026_11_08_special_session_official_metadata_and_category_bounds() -> None:
    spec = NSE_SPECIAL_SESSIONS["2026-11-08"][0]
    assert spec["exchange"] == "NSE"
    assert spec["segment"] == "CAPITAL_MARKET"
    assert spec["date"] == "2026-11-08"
    assert spec["start"] == "14:20"
    assert spec["end"] == "15:30"
    assert spec["cas_end"] == "15:15"
    assert spec["pre_open_start"] == "14:05"
    assert spec["pre_open_end"] == "14:20"
    assert "NSE/CMTR/76941" in spec["circular_ref"]
    assert spec["source_url"] == "https://nsearchives.nseindia.com/content/circulars/CMTR76941.pdf"
    assert spec["verified_at"] == "2026-12-06"
    assert special_session_status(date(2026, 11, 8)) == ("VERIFIED", "")

    non_cas = resolve_special_session_windows(date(2026, 11, 8), security_category="NON_CAS")
    cas = resolve_special_session_windows(date(2026, 11, 8), security_category="CAS")
    unknown = resolve_special_session_windows(date(2026, 11, 8), security_category=None)
    assert len(non_cas) == len(cas) == len(unknown) == 1
    assert (non_cas[0].start, non_cas[0].end, non_cas[0].category_status) == (
        "14:20",
        "15:30",
        "VERIFIED_NON_CAS",
    )
    assert (cas[0].start, cas[0].end, cas[0].category_status) == (
        "14:20",
        "15:15",
        "VERIFIED_CAS",
    )
    assert (
        unknown[0].start,
        unknown[0].end,
        unknown[0].non_cas_end,
        unknown[0].category_status,
    ) == (
        "14:20",
        "15:15",
        "15:30",
        "UNKNOWN_CATEGORY",
    )


def test_special_session_rejects_prior_year_roll_forward_and_missing_metadata() -> None:
    # Unconfigured year must never silently copy previous year's Muhurat timing.
    assert special_session_status(date(2027, 11, 8)) == ("NONE", "")
    assert resolve_special_session_windows(date(2027, 11, 8)) == ()

    # Prior-year dict copied into 2027 with mismatched date is rejected as UNVERIFIED.
    copied = dict(NSE_SPECIAL_SESSIONS["2026-11-08"][0])
    ok_copy, reason_copy = validate_special_session_entry("2027-11-08", copied)
    assert ok_copy is False
    assert "roll-forward" in reason_copy.lower()
    assert "2026-11-08" in reason_copy and "2027-11-08" in reason_copy

    # Missing source metadata / bad bounds fail verification cleanly.
    ok_meta, reason_meta = validate_special_session_entry(
        "2027-10-29", {"start": "14:20", "end": "15:30"}
    )
    assert ok_meta is False
    assert "metadata" in reason_meta.lower()
    ok_bad_bounds, _ = validate_special_session_entry(
        "2027-10-29",
        {**copied, "date": "2027-10-29", "cas_end": "16:00"},
    )
    assert ok_bad_bounds is False
