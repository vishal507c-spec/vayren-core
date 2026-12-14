"""Candle backfill: it must store venue data or say plainly that it did not."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

import pytest

from app.services.candle_sync_service import sync_candles
from data.candle_store import latest_candle


def _patch_caller_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Capture `time.sleep` calls on the test thread only; background daemons still sleep."""
    slept: list[float] = []
    caller_tid = threading.get_ident()
    real_sleep = time.sleep

    def _guarded_sleep(seconds: float) -> None:
        if threading.get_ident() == caller_tid:
            slept.append(seconds)
        else:
            real_sleep(seconds)

    monkeypatch.setattr("time.sleep", _guarded_sleep)
    return slept


class FakeAdapter:
    """A venue that answers `history` with fixed, real-shaped rows."""

    def __init__(self, rows: dict[str, list[tuple]], fail: set[str] | None = None) -> None:
        self.rows = rows
        self.fail = fail or set()
        self.calls: list[tuple[str, str, int, int]] = []

    def history(self, symbol, resolution, start, end):  # noqa: ANN001, ANN201
        self.calls.append((symbol, str(resolution), int(start), int(end)))
        if symbol in self.fail:
            raise RuntimeError("venue said no")
        return list(self.rows.get(symbol, []))


class FakeManager:
    def __init__(self, adapter: Any | None, active: str = "fyers") -> None:
        self.adapter = adapter
        self.active = active

    def snapshot(self) -> dict[str, Any]:
        return {"active_broker": self.active}

    def read_only_adapter(self, broker_id: str) -> Any | None:  # noqa: ARG002
        return self.adapter


def _rows(close: float = 100.0) -> list[tuple]:
    from datetime import datetime, timedelta, timezone

    ist = timezone(timedelta(hours=5, minutes=30))
    base = int(datetime(2026, 10, 28, 9, 15, tzinfo=ist).timestamp())
    return [
        (base, close - 1.0, close + 2.0, close - 2.0, close, 10),
        (base + 900, close - 1.0, close + 3.0, close - 2.0, close + 1.0, 20),
    ]


def test_stores_real_venue_rows(tmp_path: Path) -> None:
    adapter = FakeAdapter({"KAYNES": _rows()})
    blocked = sync_candles(
        str(tmp_path), ["NSE:KAYNES"], FakeManager(adapter), timeframe="30m", days=30
    )
    assert blocked["written_total"] == 0
    assert blocked["results"][0]["status"] == "FAILED"
    assert adapter.calls == []

    report = sync_candles(
        str(tmp_path), ["NSE:KAYNES"], FakeManager(adapter), timeframe="15m", days=30
    )

    assert report["detail"].startswith("1/1")
    assert report["written_total"] == 2
    row = report["results"][0]
    assert row["status"] == "STORED"
    assert row["written"] == 2
    assert row["symbol"] == "KAYNES"
    assert adapter.calls[0][0] == "KAYNES"
    assert adapter.calls[0][1] == "15"

    latest = latest_candle(tmp_path, "KAYNES")
    assert latest is not None
    assert latest["close"] == 101.0


def test_bare_symbol_is_used_for_the_store_file(tmp_path: Path) -> None:
    """The store key matches the reader's rule exactly, suffix and all."""
    adapter = FakeAdapter({"SBIN-EQ": _rows()})
    report = sync_candles(str(tmp_path), ["NSE:SBIN-EQ"], FakeManager(adapter))
    assert report["results"][0]["symbol"] == "SBIN-EQ"
    assert latest_candle(tmp_path, "SBIN-EQ") is not None


def test_store_key_matches_the_live_service_rule() -> None:
    """Guard against writer/reader drift on the per-file symbol key."""
    from app.services.live_trading_service import _clean_symbol
    from data.candle_store import store_path

    for symbol in ("NSE:KAYNES", "NSE:SBIN-EQ", "nse:reliance-eq"):
        key = _clean_symbol(symbol)
        assert store_path("/tmp", key).name == f"{key}.db"


def test_a_venue_failure_is_reported_not_hidden(tmp_path: Path) -> None:
    adapter = FakeAdapter({"KAYNES": _rows()}, fail={"SBIN"})
    report = sync_candles(str(tmp_path), ["NSE:KAYNES", "NSE:SBIN"], FakeManager(adapter))

    statuses = {r["symbol"]: r["status"] for r in report["results"]}
    assert statuses == {"KAYNES": "STORED", "SBIN": "FAILED"}
    failed = next(r for r in report["results"] if r["symbol"] == "SBIN")
    assert "venue said no" in failed["detail"]
    assert latest_candle(tmp_path, "SBIN") is None


def test_no_symbols_is_an_explicit_refusal(tmp_path: Path) -> None:
    report = sync_candles(str(tmp_path), [], FakeManager(FakeAdapter({})))
    assert report["detail"] == "no instruments configured"
    assert report["results"] == []


def test_without_a_session_nothing_is_stored(tmp_path: Path) -> None:
    report = sync_candles(str(tmp_path), ["NSE:KAYNES"], FakeManager(None))
    assert "no authenticated session" in report["detail"]
    assert report["written_total"] == 0


def test_unsupported_timeframe_is_refused(tmp_path: Path) -> None:
    adapter = FakeAdapter({"KAYNES": _rows()})
    report = sync_candles(str(tmp_path), ["NSE:KAYNES"], FakeManager(adapter), timeframe="7m")
    assert "only 15m" in report["detail"]
    assert adapter.calls == []


def test_window_is_the_requested_number_of_days(tmp_path: Path) -> None:
    adapter = FakeAdapter({"KAYNES": _rows()})
    now = 1_800_000_000
    sync_candles(str(tmp_path), ["NSE:KAYNES"], FakeManager(adapter), days=10, now_epoch=now)
    _symbol, _resolution, start, end = adapter.calls[0]
    assert end == now
    assert start == now - 10 * 86400


@pytest.mark.parametrize("broker_id", ["", "paper"])
def test_selection_falls_back_to_the_configured_venue(tmp_path: Path, broker_id: str) -> None:
    adapter = FakeAdapter({"KAYNES": _rows()})
    report = sync_candles(str(tmp_path), ["NSE:KAYNES"], FakeManager(adapter, broker_id))
    assert report["results"][0]["status"] == "STORED"


def test_rate_limit_retry_succeeds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    slept = _patch_caller_sleep(monkeypatch)

    class RateLimitedAdapter:
        def __init__(self) -> None:
            self.attempts = 0

        def history(
            self,
            _symbol: str,
            _resolution: str,
            _start: int,
            _end: int,
        ) -> list[tuple]:
            self.attempts += 1
            if self.attempts == 1:
                raise RuntimeError("HTTP 429: Too Many Requests: rate limit exceeded, retry in 2s")
            return _rows()

    adapter = RateLimitedAdapter()
    report = sync_candles(
        str(tmp_path),
        ["NSE:KAYNES"],
        FakeManager(adapter),
        max_retries=3,
        retry_delay_s=1.0,
    )
    assert adapter.attempts == 2
    assert report["written_total"] == 2
    assert report["results"][0]["status"] == "STORED"
    assert slept == [2.0]  # parsed "retry in 2s"


def test_rate_limit_retry_exhausted_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    slept = _patch_caller_sleep(monkeypatch)

    class PersistentRateLimitAdapter:
        def __init__(self) -> None:
            self.attempts = 0

        def history(
            self,
            _symbol: str,
            _resolution: str,
            _start: int,
            _end: int,
        ) -> list[tuple]:
            self.attempts += 1
            raise RuntimeError("HTTP 429: rate limit exceeded, retry in 3s")

    adapter = PersistentRateLimitAdapter()
    report = sync_candles(
        str(tmp_path),
        ["NSE:KAYNES"],
        FakeManager(adapter),
        max_retries=3,
        retry_delay_s=1.0,
    )
    assert adapter.attempts == 3
    assert report["written_total"] == 0
    assert report["results"][0]["status"] == "FAILED"
    assert "429" in report["results"][0]["detail"]
    assert slept == [3.0, 3.0]


def test_pacing_between_symbols(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    slept = _patch_caller_sleep(monkeypatch)

    adapter = FakeAdapter({"KAYNES": _rows(), "ZEEL": _rows()})
    report = sync_candles(
        str(tmp_path),
        ["NSE:KAYNES", "NSE:ZEEL"],
        FakeManager(adapter),
        pacing_s=0.35,
    )
    assert report["written_total"] == 4
    assert slept == [0.35]  # Slept once between 1st and 2nd symbol
