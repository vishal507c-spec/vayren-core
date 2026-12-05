"""Tail truthfulness: a missing trading session is never hidden by a tolerance."""

from __future__ import annotations

from datetime import datetime

from data.historical_download_engine import missing_tail_trading_days


def test_tail_counts_real_missing_sessions() -> None:
    # AVANTIFEED ends Wed 02 Dec; the request runs to Sat 05 Dec. Thu 3 and
    # Fri 4 are eligible trading days and must never be swallowed.
    latest = datetime(2026, 12, 2, 15, 15)
    end = datetime(2026, 12, 5, 23, 59)
    assert missing_tail_trading_days(latest, end, datetime(2026, 12, 5, 18, 0)) == 2


def test_tail_ignores_weekend() -> None:
    latest = datetime(2026, 12, 4, 15, 15)  # Friday
    end = datetime(2026, 12, 6, 23, 59)  # Sunday
    assert missing_tail_trading_days(latest, end, datetime(2026, 12, 6, 12, 0)) == 0


def test_tail_today_counts_only_after_the_session_closes() -> None:
    latest = datetime(2026, 12, 4, 15, 15)  # Friday
    end = datetime(2026, 12, 5, 23, 59)  # Saturday request end
    # Saturday is not a trading day, so nothing is missing either way.
    assert missing_tail_trading_days(latest, end, datetime(2026, 12, 5, 10, 0)) == 0
    assert missing_tail_trading_days(latest, end, datetime(2026, 12, 5, 18, 0)) == 0

    monday_end = datetime(2026, 12, 7, 23, 59)
    # Monday before the close is not missing yet; after the close it is.
    assert missing_tail_trading_days(latest, monday_end, datetime(2026, 12, 7, 10, 0)) == 0
    assert missing_tail_trading_days(latest, monday_end, datetime(2026, 12, 7, 18, 0)) == 1
