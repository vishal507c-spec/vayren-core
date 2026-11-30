"""FYERS history errors are classified without mislabelling 422 as auth expiry."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from data.download_broker_adapter import BrokerValidationError, SelectedBrokerKite


class _RaisingAdapter:
    def __init__(self, message: str, *, status: int | None = None) -> None:
        self.message = message
        self.status = status

    def fetch_candles(self, *_args: Any) -> list[dict[str, Any]]:
        raise RuntimeError(self.message)


def _shim(message: str, *, status: int | None = None) -> SelectedBrokerKite:
    return SelectedBrokerKite(
        "fyers",
        "unused.csv",
        fyers=_RaisingAdapter(message, status=status),
    )


def test_http_422_raises_validation_error_and_is_not_auth_or_empty_success() -> None:
    shim = _shim("Invalid input (HTTP 422)")
    shim._rows = [{"tradingsymbol": "AAA", "instrument_token": 1, "exchange": "NSE"}]
    shim._by_token = {1: "AAA"}
    with pytest.raises(BrokerValidationError, match="HTTP 422"):
        shim.historical_data(1, datetime(2016, 1, 1), datetime(2016, 2, 1), "15minute")


def test_auth_expiry_is_still_an_auth_error() -> None:
    shim = _shim("Invalid access token (HTTP 401)")
    shim._rows = [{"tradingsymbol": "AAA", "instrument_token": 1, "exchange": "NSE"}]
    shim._by_token = {1: "AAA"}
    with pytest.raises(RuntimeError, match="authentication failed"):
        shim.historical_data(1, datetime(2026, 1, 1), datetime(2026, 2, 1), "15minute")


def test_rate_limit_is_preserved() -> None:
    shim = _shim("HTTP 429 rate limit exceeded")
    shim._rows = [{"tradingsymbol": "AAA", "instrument_token": 1, "exchange": "NSE"}]
    shim._by_token = {1: "AAA"}
    with pytest.raises(RuntimeError, match="rate limited"):
        shim.historical_data(1, datetime(2026, 1, 1), datetime(2026, 2, 1), "15minute")


def test_fyers_min_history_date_is_on_2017_07_03_in_both_ist_and_utc() -> None:
    from datetime import UTC, timedelta, timezone

    shim = SelectedBrokerKite("fyers", "unused.csv")
    floor = shim.min_history_date("15minute")
    assert floor is not None
    ist = timezone(timedelta(hours=5, minutes=30))
    utc_dt = floor.replace(tzinfo=ist).astimezone(UTC)
    assert utc_dt.date().isoformat() == "2017-07-03"
