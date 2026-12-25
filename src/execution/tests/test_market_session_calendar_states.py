"""Deterministic tests for NSE market-session calendar states.

Covers all six session classifications through the real production guards
(``get_nse_market_session``, ``is_nse_market_open``, and ``SmartNseCalendar``)
without depending on the host computer's wall-clock date or disabling any
production market-hour protection:

1. Regular trading day (2026-12-24 Thursday, CMTR71775)
2. Saturday and Sunday weekends (2026-12-26 / 2026-12-27)
3. NSE exchange holiday (2026-12-25 Christmas, CMTR71775)
4. Special trading session (2026-11-08 Diwali Muhurat, CMTR/76941)
5. Market closed on a regular trading day (pre-market, pre-open, post-close)
6. Unverified / UNKNOWN session (invalid clock, unverified special session,
   ambiguous CAS/NON_CAS category window)
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any

from broker.providers.fyers.live_market_data import (
    get_nse_market_session,
    is_nse_market_open,
)
from data.nse_calendar import SmartNseCalendar

IST = timezone(timedelta(hours=5, minutes=30))


def _ist_epoch(year: int, month: int, day: int, hour: int, minute: int) -> float:
    return datetime(year, month, day, hour, minute, tzinfo=IST).timestamp()


def test_regular_trading_day_open_and_closed_hours() -> None:
    cal = SmartNseCalendar()
    info = cal.classify_day(date(2026, 12, 24))
    assert info.status == "REGULAR_TRADING"
    assert info.is_trading_day is True
    assert info.verified is True

    # Open during continuous session (09:15 <= t < 15:30 IST)
    open_ep = _ist_epoch(2026, 12, 24, 10, 15)
    sess = get_nse_market_session(open_ep)
    assert sess["session"] == "OPEN"
    assert sess["is_open"] is True
    assert is_nse_market_open(open_ep) is True

    # Closed before pre-open, during pre-open, and at/after 15:30 close
    pre_mkt = _ist_epoch(2026, 12, 24, 8, 30)
    pre_open = _ist_epoch(2026, 12, 24, 9, 5)
    at_close = _ist_epoch(2026, 12, 24, 15, 30)
    post_mkt = _ist_epoch(2026, 12, 24, 15, 45)

    assert get_nse_market_session(pre_mkt)["session"] == "CLOSED"
    assert is_nse_market_open(pre_mkt) is False
    assert get_nse_market_session(pre_open)["session"] == "PRE_OPEN"
    assert is_nse_market_open(pre_open) is False
    assert get_nse_market_session(at_close)["session"] == "CLOSED"
    assert is_nse_market_open(at_close) is False
    assert get_nse_market_session(post_mkt)["session"] == "CLOSED"
    assert is_nse_market_open(post_mkt) is False


def test_saturday_and_sunday_are_closed() -> None:
    cal = SmartNseCalendar()
    for day_num, label in ((26, "Saturday"), (27, "Sunday")):
        info = cal.classify_day(date(2026, 12, day_num))
        assert info.status == "WEEKEND"
        assert info.is_trading_day is False
        assert info.is_weekend is True

        ep = _ist_epoch(2026, 12, day_num, 10, 15)
        sess = get_nse_market_session(ep)
        assert sess["session"] == "CLOSED"
        assert sess["is_open"] is False
        assert label in sess["description"]
        assert is_nse_market_open(ep) is False


def test_nse_holiday_christmas_is_closed() -> None:
    cal = SmartNseCalendar()
    info = cal.classify_day(date(2026, 12, 25))
    assert info.status == "HOLIDAY"
    assert info.is_trading_day is False
    assert info.verified is True

    ep = _ist_epoch(2026, 12, 25, 10, 15)
    sess = get_nse_market_session(ep)
    assert sess["session"] == "HOLIDAY"
    assert sess["is_open"] is False
    assert is_nse_market_open(ep) is False


def test_verified_special_trading_session_windows() -> None:
    # 2026-11-08 Diwali Laxmi Pujan (Muhurat Trading):
    # pre-open 14:05-14:20, continuous 14:20-15:15 (CAS) / 14:20-15:30 (NON_CAS).
    pre_open_ep = _ist_epoch(2026, 11, 8, 14, 10)
    open_ep = _ist_epoch(2026, 11, 8, 14, 30)
    cas_tail_ep = _ist_epoch(2026, 11, 8, 15, 20)
    after_ep = _ist_epoch(2026, 11, 8, 15, 35)

    assert get_nse_market_session(pre_open_ep)["session"] == "PRE_OPEN"
    assert is_nse_market_open(pre_open_ep) is False

    sess_open = get_nse_market_session(open_ep, security_category="NON_CAS")
    assert sess_open["session"] == "OPEN"
    assert sess_open["is_open"] is True
    assert is_nse_market_open(open_ep, security_category="NON_CAS") is True

    # Category-specific close boundary: CAS closed, NON_CAS open, unknown fails closed.
    assert is_nse_market_open(cas_tail_ep, security_category="CAS") is False
    assert is_nse_market_open(cas_tail_ep, security_category="NON_CAS") is True
    unknown_cat = get_nse_market_session(cas_tail_ep)
    assert unknown_cat["session"] == "UNKNOWN"
    assert unknown_cat["is_open"] is False
    assert is_nse_market_open(cas_tail_ep) is False

    assert get_nse_market_session(after_ep, security_category="NON_CAS")["session"] == "CLOSED"
    assert is_nse_market_open(after_ep, security_category="NON_CAS") is False


def test_unverified_and_invalid_sessions_fail_closed(monkeypatch: Any) -> None:
    import data.settings as settings

    # Invalid clock values always report UNKNOWN and closed.
    for bad_epoch in (float("nan"), -1.0):
        sess = get_nse_market_session(bad_epoch)
        assert sess["session"] == "UNKNOWN"
        assert sess["is_open"] is False
        assert is_nse_market_open(bad_epoch) is False

    # Special session missing required circular/source verification metadata fails closed.
    unverified_sessions = {
        "2026-12-28": (
            {
                "start": "10:00",
                "end": "11:00",
                "name": "Unverified Test Special Session",
            },
        )
    }
    monkeypatch.setattr(settings, "NSE_SPECIAL_SESSIONS", unverified_sessions)
    ep = _ist_epoch(2026, 12, 28, 10, 15)
    sess_unv = get_nse_market_session(ep)
    assert sess_unv["session"] == "UNKNOWN"
    assert sess_unv["is_open"] is False
    assert sess_unv.get("verified") is False
    assert is_nse_market_open(ep) is False
