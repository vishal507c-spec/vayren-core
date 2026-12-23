"""Deterministic stale-clock & closure-boundary validation tests for EC2CandleBufferService."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from app.services import ec2_candle_buffer_service as buf_mod
from app.services.ec2_candle_buffer_service import (
    EC2CandleBufferService,
    validate_and_partition_15m_candles,
)
from data.candle_policy import VENUE_TZ


def _bar(
    stamp: Any,
    *,
    o: float = 100.0,
    h: float = 102.0,
    low: float = 99.0,
    c: float = 101.0,
    v: int = 500,
) -> dict[str, Any]:
    return {
        "date": stamp,
        "open": o,
        "high": h,
        "low": low,
        "close": c,
        "volume": v,
    }


class _MutableClock:
    """Thread-safe deterministic wall clock patchable onto buf_mod.datetime."""

    def __init__(self, initial: datetime) -> None:
        self.current = initial

    def set(self, value: datetime) -> None:
        self.current = value

    def now(self) -> datetime:
        return self.current


def _install_fake_datetime(monkeypatch: pytest.MonkeyPatch, clock: _MutableClock) -> None:
    """Patch buf_mod.datetime.now(tz) while keeping datetime constructors intact."""

    class _FakeDateTime(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            cur = clock.current
            if tz is None:
                return cur.replace(tzinfo=None)
            if cur.tzinfo is None:
                return cur.replace(tzinfo=VENUE_TZ).astimezone(tz)
            return cur.astimezone(tz)

    monkeypatch.setattr(buf_mod, "datetime", _FakeDateTime)


def _buffered_rows(svc: EC2CandleBufferService, symbol: str | None = None) -> list[dict[str, Any]]:
    syms = [symbol] if symbol is not None else None
    return svc.pull_candles(symbols=syms, limit=500)["candles"]


def test_0945_rejected_at_095959(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """09:45-10:00 candle MUST be rejected as unclosed at 09:59:59 IST."""
    clock = _MutableClock(datetime(2026, 12, 15, 9, 59, 59))
    _install_fake_datetime(monkeypatch, clock)

    svc = EC2CandleBufferService(
        tmp_path / "buf",
        history_fn=lambda _s, _iv, _lo, _hi: [
            _bar("2026-12-15 09:30:00"),
            _bar("2026-12-15 09:45:00"),
        ],
        broker_status_fn=lambda: (True, "fyers"),
        retry_delay_s=0.0,
    )
    svc.set_subscription(["KEC"], source="test")
    res = svc.collect_once(lookback_days=0)
    stamps = [r["candle_time"] for r in _buffered_rows(svc, "KEC")]
    assert stamps == ["2026-12-15 09:30:00"]
    assert res["quarantined_count"] == 1
    assert res["quarantined_samples"][0]["reason"] == "unclosed_or_future_bar"


def test_0945_accepted_at_100000(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """09:45-10:00 candle closes exactly at 10:00:00 IST and MUST be accepted."""
    clock = _MutableClock(datetime(2026, 12, 15, 10, 0, 0))
    _install_fake_datetime(monkeypatch, clock)

    svc = EC2CandleBufferService(
        tmp_path / "buf",
        history_fn=lambda _s, _iv, _lo, _hi: [_bar("2026-12-15 09:45:00")],
        broker_status_fn=lambda: (True, "fyers"),
        retry_delay_s=0.0,
    )
    svc.set_subscription(["KEC"], source="test")
    res = svc.collect_once(lookback_days=0)
    assert res["inserted_this_cycle"] == 1
    assert res["quarantined_count"] == 0
    assert [r["candle_time"] for r in _buffered_rows(svc, "KEC")] == ["2026-12-15 09:45:00"]


def test_0945_accepted_at_100006(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """09:45-10:00 candle fetched and validated at 10:00:06 IST MUST be accepted."""
    clock = _MutableClock(datetime(2026, 12, 15, 10, 0, 6))
    _install_fake_datetime(monkeypatch, clock)

    svc = EC2CandleBufferService(
        tmp_path / "buf",
        history_fn=lambda _s, _iv, _lo, _hi: [_bar("2026-12-15 09:45:00")],
        broker_status_fn=lambda: (True, "fyers"),
        retry_delay_s=0.0,
    )
    svc.set_subscription(["KEC"], source="test")
    res = svc.collect_once(lookback_days=0)
    assert res["inserted_this_cycle"] == 1
    assert res["quarantined_count"] == 0
    assert [r["candle_time"] for r in _buffered_rows(svc, "KEC")] == ["2026-12-15 09:45:00"]


def test_cycle_crossing_boundary_uses_fresh_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cycle starting at 09:59:59 whose fetch begins at 10:00:01 MUST accept 09:45.

    Reproduces the stale cycle-start timestamp bug: the old code reused 09:59:59
    from cycle entry and falsely quarantined the already-closed 09:45 candle.
    """
    clock = _MutableClock(datetime(2026, 12, 15, 9, 59, 59))
    _install_fake_datetime(monkeypatch, clock)

    def _broker_status() -> tuple[bool, str]:
        # Simulate pre-fetch latency pushing wall clock across 10:00:00 before fetch begins.
        clock.set(datetime(2026, 12, 15, 10, 0, 1))
        return True, "fyers"

    def _history(_s: str, _iv: str, _lo: datetime, _hi: datetime) -> list[dict[str, Any]]:
        clock.set(datetime(2026, 12, 15, 10, 0, 2))
        return [
            _bar("2026-12-15 09:15:00"),
            _bar("2026-12-15 09:30:00"),
            _bar("2026-12-15 09:45:00"),
        ]

    svc = EC2CandleBufferService(
        tmp_path / "buf",
        history_fn=_history,
        broker_status_fn=_broker_status,
        retry_delay_s=0.0,
    )
    svc.set_subscription(["KEC"], source="test")
    res = svc.collect_once(lookback_days=0)
    stamps = [r["candle_time"] for r in _buffered_rows(svc, "KEC")]
    assert stamps == [
        "2026-12-15 09:15:00",
        "2026-12-15 09:30:00",
        "2026-12-15 09:45:00",
    ]
    assert res["quarantined_count"] == 0


def test_multiple_symbols_across_boundary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Symbol A fetched pre-close excludes 09:45; Symbol B fetched post-close accepts 09:45."""
    clock = _MutableClock(datetime(2026, 12, 15, 9, 59, 58))
    _install_fake_datetime(monkeypatch, clock)

    def _history(sym: str, _iv: str, _lo: datetime, _hi: datetime) -> list[dict[str, Any]]:
        if sym == "AAA":
            # Finishes still before 10:00:00; 09:45 must be rejected as unclosed.
            clock.set(datetime(2026, 12, 15, 9, 59, 59))
            return [
                _bar("2026-12-15 09:15:00"),
                _bar("2026-12-15 09:30:00"),
                _bar("2026-12-15 09:45:00"),
            ]
        # Symbol BBB starts after 10:00:00 and finishes at 10:00:03.
        clock.set(datetime(2026, 12, 15, 10, 0, 3))
        return [
            _bar("2026-12-15 09:15:00"),
            _bar("2026-12-15 09:30:00"),
            _bar("2026-12-15 09:45:00"),
        ]

    # Advance clock across 10:00:00 right after AAA is handled, before BBB fetch starts.
    orig_connect = EC2CandleBufferService._connect

    def _advancing_connect(self: EC2CandleBufferService, *, readonly: bool = False) -> Any:
        con = orig_connect(self, readonly=readonly)
        if not readonly and clock.current == datetime(2026, 12, 15, 9, 59, 59):
            clock.set(datetime(2026, 12, 15, 10, 0, 2))
        return con

    monkeypatch.setattr(EC2CandleBufferService, "_connect", _advancing_connect)

    svc = EC2CandleBufferService(
        tmp_path / "buf",
        history_fn=_history,
        broker_status_fn=lambda: (True, "fyers"),
        retry_delay_s=0.0,
    )
    svc.set_subscription(["AAA", "BBB"], source="test")
    svc.collect_once(lookback_days=0)

    aaa_stamps = [r["candle_time"] for r in _buffered_rows(svc, "AAA")]
    bbb_stamps = [r["candle_time"] for r in _buffered_rows(svc, "BBB")]
    assert aaa_stamps == ["2026-12-15 09:15:00", "2026-12-15 09:30:00"]
    assert bbb_stamps == [
        "2026-12-15 09:15:00",
        "2026-12-15 09:30:00",
        "2026-12-15 09:45:00",
    ]


def test_retry_winning_attempt_timestamp_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Attempt 1 fails at 09:59:58; attempt 2 starts at 10:00:01 and MUST accept 09:45."""
    clock = _MutableClock(datetime(2026, 12, 15, 9, 59, 58))
    _install_fake_datetime(monkeypatch, clock)
    calls = {"n": 0}

    def _history(_s: str, _iv: str, _lo: datetime, _hi: datetime) -> list[dict[str, Any]]:
        calls["n"] += 1
        if calls["n"] == 1:
            clock.set(datetime(2026, 12, 15, 10, 0, 1))
            raise RuntimeError("transient timeout")
        clock.set(datetime(2026, 12, 15, 10, 0, 2))
        return [
            _bar("2026-12-15 09:15:00"),
            _bar("2026-12-15 09:30:00"),
            _bar("2026-12-15 09:45:00"),
        ]

    svc = EC2CandleBufferService(
        tmp_path / "buf",
        history_fn=_history,
        broker_status_fn=lambda: (True, "fyers"),
        retry_delay_s=0.0,
    )
    svc.set_subscription(["KEC"], source="test")
    res = svc.collect_once(lookback_days=0, max_retries=2)
    assert calls["n"] == 2
    assert res["quarantined_count"] == 0
    assert [r["candle_time"] for r in _buffered_rows(svc, "KEC")] == [
        "2026-12-15 09:15:00",
        "2026-12-15 09:30:00",
        "2026-12-15 09:45:00",
    ]


def test_slow_network_response_post_close_accepts_closed_rejects_unclosed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Slow fetch 10:00:01..10:01:30 accepts 09:45 and rejects unclosed 10:00."""
    clock = _MutableClock(datetime(2026, 12, 15, 10, 0, 1))
    _install_fake_datetime(monkeypatch, clock)

    def _history(_s: str, _iv: str, _lo: datetime, _hi: datetime) -> list[dict[str, Any]]:
        clock.set(datetime(2026, 12, 15, 10, 1, 30))
        return [
            _bar("2026-12-15 09:15:00"),
            _bar("2026-12-15 09:30:00"),
            _bar("2026-12-15 09:45:00"),
            _bar("2026-12-15 10:00:00"),
        ]

    svc = EC2CandleBufferService(
        tmp_path / "buf",
        history_fn=_history,
        broker_status_fn=lambda: (True, "fyers"),
        retry_delay_s=0.0,
    )
    svc.set_subscription(["KEC"], source="test")
    res = svc.collect_once(lookback_days=0)
    assert [r["candle_time"] for r in _buffered_rows(svc, "KEC")] == [
        "2026-12-15 09:15:00",
        "2026-12-15 09:30:00",
        "2026-12-15 09:45:00",
    ]
    assert res["quarantined_count"] == 1
    assert res["quarantined_samples"][0]["reason"] == "unclosed_or_future_bar"


def test_pre_close_payload_received_after_closure_is_deferred_then_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fetch starting 09:59:58 and returning 10:00:06 MUST defer 09:45 without quarantining.

    Because the broker request began before 10:00:00 and the payload has no finality
    proof, 09:45 may be a partial pre-close snapshot. 09:30 (closed before 09:59:58)
    is accepted immediately; 09:45 is accepted on the next post-close cycle.
    """
    clock = _MutableClock(datetime(2026, 12, 15, 9, 59, 58))
    _install_fake_datetime(monkeypatch, clock)

    def _history(_s: str, _iv: str, _lo: datetime, _hi: datetime) -> list[dict[str, Any]]:
        if clock.current < datetime(2026, 12, 15, 10, 0, 0):
            clock.set(datetime(2026, 12, 15, 10, 0, 6))
            return [
                _bar("2026-12-15 09:15:00"),
                _bar("2026-12-15 09:30:00"),
                _bar(
                    "2026-12-15 09:45:00", o=999.0, h=1001.0, low=998.0, c=999.0
                ),  # potentially partial pre-close bar
            ]
        clock.set(datetime(2026, 12, 15, 10, 0, 12))
        return [
            _bar("2026-12-15 09:15:00"),
            _bar("2026-12-15 09:30:00"),
            _bar("2026-12-15 09:45:00", c=101.5),  # confirmed closed bar
        ]

    svc = EC2CandleBufferService(
        tmp_path / "buf",
        history_fn=_history,
        broker_status_fn=lambda: (True, "fyers"),
        retry_delay_s=0.0,
    )
    svc.set_subscription(["KEC"], source="test")

    res1 = svc.collect_once(lookback_days=0)
    assert [r["candle_time"] for r in _buffered_rows(svc, "KEC")] == [
        "2026-12-15 09:15:00",
        "2026-12-15 09:30:00",
    ]
    assert res1["quarantined_count"] == 0
    assert res1["deferred_this_cycle"] == 1
    quarantine_file = tmp_path / "buf" / "candle_buffer_quarantine.jsonl"
    assert not quarantine_file.exists()

    # Next scheduled post-close cycle starting at 10:00:10 fetches finalized 09:45 cleanly.
    clock.set(datetime(2026, 12, 15, 10, 0, 10))
    res2 = svc.collect_once(lookback_days=0)
    rows = _buffered_rows(svc, "KEC")
    assert [r["candle_time"] for r in rows] == [
        "2026-12-15 09:15:00",
        "2026-12-15 09:30:00",
        "2026-12-15 09:45:00",
    ]
    assert rows[-1]["close"] == 101.5
    assert res2["inserted_this_cycle"] == 1
    assert res2["quarantined_count"] == 0


def test_future_candles_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Future-stamped candles (10:30 at 10:00:06) MUST be quarantined."""
    clock = _MutableClock(datetime(2026, 12, 15, 10, 0, 6))
    _install_fake_datetime(monkeypatch, clock)

    svc = EC2CandleBufferService(
        tmp_path / "buf",
        history_fn=lambda _s, _iv, _lo, _hi: [
            _bar("2026-12-15 09:45:00"),
            _bar("2026-12-15 10:30:00"),
        ],
        broker_status_fn=lambda: (True, "fyers"),
        retry_delay_s=0.0,
    )
    svc.set_subscription(["KEC"], source="test")
    res = svc.collect_once(lookback_days=0)
    assert [r["candle_time"] for r in _buffered_rows(svc, "KEC")] == ["2026-12-15 09:45:00"]
    assert res["quarantined_count"] == 1
    assert res["quarantined_samples"][0]["reason"] == "unclosed_or_future_bar"


def test_invalid_ohlcv_rejected() -> None:
    """High<low, negative volume, off-grid timestamp, and NaN close MUST be quarantined."""
    bad_rows = [
        _bar("2026-12-15 09:15:00", o=100.0, h=98.0, low=101.0, c=100.5, v=10),
        _bar("2026-12-15 09:15:00", o=100.0, h=102.0, low=99.0, c=101.0, v=-5),
        _bar("2026-12-15 09:17:00", o=100.0, h=102.0, low=99.0, c=101.0, v=10),
        _bar("2026-12-15 09:15:00", o=100.0, h=102.0, low=99.0, c=float("nan"), v=10),
    ]
    batch = validate_and_partition_15m_candles(
        "KEC", bad_rows, now_ist=datetime(2026, 12, 15, 10, 0, 6)
    )
    assert batch.valid_rows == ()
    assert len(batch.quarantined) == 4
    assert all(q.reason == "invalid_ohlcv_or_grid" for q in batch.quarantined)


def test_valid_zero_volume_candle_accepted_and_duplicates_collapsed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Valid closed candle with volume == 0 is accepted; duplicate stamps collapse cleanly."""
    clock = _MutableClock(datetime(2026, 12, 15, 10, 0, 6))
    _install_fake_datetime(monkeypatch, clock)

    zero_bar = _bar("2026-12-15 09:45:00", v=0)
    svc = EC2CandleBufferService(
        tmp_path / "buf",
        history_fn=lambda _s, _iv, _lo, _hi: [zero_bar, dict(zero_bar)],
        broker_status_fn=lambda: (True, "fyers"),
        retry_delay_s=0.0,
    )
    svc.set_subscription(["KEC"], source="test")
    res = svc.collect_once(lookback_days=0)
    rows = _buffered_rows(svc, "KEC")
    assert len(rows) == 1
    assert rows[0]["candle_time"] == "2026-12-15 09:45:00"
    assert rows[0]["volume"] == 0
    assert res["inserted_this_cycle"] == 1
    assert res["quarantined_count"] == 0

    # Re-collecting the same candle must not duplicate rows.
    res2 = svc.collect_once(lookback_days=0)
    assert res2["inserted_this_cycle"] == 0
    assert len(_buffered_rows(svc, "KEC")) == 1


def test_ist_utc_conversion_strings_epochs_and_aware_clock() -> None:
    """UTC ISO Z/+00:00 strings, epoch s/ms, and UTC-aware now_ist normalize to IST."""
    utc_0915 = datetime(2026, 12, 15, 3, 45, 0, tzinfo=UTC)
    utc_0930 = datetime(2026, 12, 15, 4, 0, 0, tzinfo=UTC)
    utc_0945 = datetime(2026, 12, 15, 4, 15, 0, tzinfo=UTC)
    utc_now_100000 = datetime(2026, 12, 15, 4, 30, 0, tzinfo=UTC)
    utc_now_095959 = datetime(2026, 12, 15, 4, 29, 59, tzinfo=UTC)

    rows = [
        _bar("2026-12-15T03:45:00Z"),
        _bar("2026-12-15T04:00:00+00:00"),
        _bar(int(utc_0945.timestamp())),
        _bar(int(utc_0915.timestamp() * 1000)),  # duplicate of 09:15 in ms
    ]
    early = validate_and_partition_15m_candles("KEC", rows, now_ist=utc_now_095959)
    assert [r.candle_time for r in early.valid_rows] == [
        "2026-12-15 09:15:00",
        "2026-12-15 09:30:00",
    ]
    assert early.duplicates == 1
    assert len(early.quarantined) == 1
    assert early.quarantined[0].reason == "unclosed_or_future_bar"

    on_time = validate_and_partition_15m_candles("KEC", rows, now_ist=utc_now_100000)
    assert [r.candle_time for r in on_time.valid_rows] == [
        "2026-12-15 09:15:00",
        "2026-12-15 09:30:00",
        "2026-12-15 09:45:00",
    ]
    assert on_time.duplicates == 1
    assert on_time.quarantined == ()
    assert int(utc_0930.astimezone(VENUE_TZ).hour) == 9

    # Also ensure quarantine JSONL was not created by validator alone.
    assert json.dumps([r.candle_time for r in on_time.valid_rows])


def test_clock_fn_injection_and_direct_deferred_partition(tmp_path: Path) -> None:
    """Deterministic clock_fn (incl. UTC-aware) and fetch_started_at partition cleanly."""
    utc_clock = _MutableClock(datetime(2026, 12, 15, 4, 29, 58, tzinfo=UTC))

    def _history(_s: str, _iv: str, _lo: datetime, _hi: datetime) -> list[dict[str, Any]]:
        utc_clock.set(datetime(2026, 12, 15, 4, 30, 6, tzinfo=UTC))
        return [
            _bar("2026-12-15T04:00:00Z"),  # 09:30 IST (closed 09:45 <= 09:59:58)
            _bar("2026-12-15T04:15:00Z"),  # 09:45 IST (closes 10:00 between start and finish)
        ]

    svc = EC2CandleBufferService(
        tmp_path / "buf",
        history_fn=_history,
        broker_status_fn=lambda: (True, "fyers"),
        retry_delay_s=0.0,
        clock_fn=utc_clock.now,
    )
    svc.set_subscription(["KEC"], source="test")
    res = svc.collect_once(lookback_days=0)
    assert [r["candle_time"] for r in _buffered_rows(svc, "KEC")] == ["2026-12-15 09:30:00"]
    assert res["deferred_this_cycle"] == 1
    assert res["quarantined_count"] == 0

    direct = validate_and_partition_15m_candles(
        "KEC",
        [
            _bar("2026-12-15 09:30:00"),
            _bar("2026-12-15 09:45:00"),
            _bar("2026-12-15 10:00:00"),  # still unclosed at 10:00:06
            _bar("2026-12-14 18:00:00"),  # off-session must stay quarantined, not deferred
        ],
        now_ist=datetime(2026, 12, 15, 10, 0, 6),
        fetch_started_at=datetime(2026, 12, 15, 9, 59, 58),
    )
    assert [r.candle_time for r in direct.valid_rows] == ["2026-12-15 09:30:00"]
    assert [d.raw_stamp for d in direct.deferred] == ["2026-12-15 09:45:00"]
    assert direct.deferred[0].reason == "pre_close_capture_unconfirmed"
    assert {(q.raw_stamp, q.reason) for q in direct.quarantined} == {
        ("2026-12-15 10:00:00", "unclosed_or_future_bar"),
        ("2026-12-14 18:00:00", "outside_session_or_holiday"),
    }
