"""BUG-03 & BUG-05 regression tests: original ZIP 1m candle system + Daily Previous Close.

Uses isolated temporary dirs and mocked broker historical APIs only.
Covers:
- Strict half-open [start, end) 1m boundaries (09:15..09:44, 10:15..10:44, 10:45..11:14)
- Inclusive API bleed test (WAAREERTL 624.95 vs 625.35, DREDGECORP 706.35 vs 706.80)
- Original ZIP formula parity across WAAREERTL, DREDGECORP, VIKRAN, DCW, KEC, TEXRAIL
- Unified post-break >= invalidation parity (resolving ZIP L3521 >= vs L2171 >)
- Zero local DB / candle_buffer.db fallback for allow_local_cache=False
- Smart NSE calendar resolution (normal, Monday, holiday, multi-holiday, New Year, special)
- Corrupted/tampered/stale cache rejection, temp API retries, single-flight dedupe
- Mid-session restart consistency & 1 failed symbol among 21 healthy
- API efficiency across 21, 100, and 500 symbols
"""

from __future__ import annotations

import datetime
import json
import threading
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from data.nse_calendar import HolidayRecord, SmartNseCalendar, SpecialSessionRecord
from execution.market_data.broker_feed import BrokerFeedProvider
from execution.market_data.obr_broker_candles import (
    VENUE_TZ,
    ObrBrokerCandleService,
    PrevCloseStatus,
    VerifiedPrevCloseManager,
)
from strategy.obr_c1c4_engine import Bar as EngineBar
from strategy.obr_c1c4_engine import OBREngine, StrategyConfig


def _epoch(day: datetime.date, hour: int, minute: int) -> int:
    return int(
        datetime.datetime(day.year, day.month, day.day, hour, minute, tzinfo=VENUE_TZ).timestamp()
    )


def _mk_1m_bars(
    day: datetime.date,
    start_hm: tuple[int, int],
    end_hm: tuple[int, int],
    *,
    base: float,
    high: float,
    low: float,
    bleed_next_high: float | None = None,
) -> list[tuple[int, float, float, float, float, int]]:
    rows: list[tuple[int, float, float, float, float, int]] = []
    cur = datetime.datetime(day.year, day.month, day.day, *start_hm, tzinfo=VENUE_TZ)
    end = datetime.datetime(day.year, day.month, day.day, *end_hm, tzinfo=VENUE_TZ)
    idx = 0
    while cur < end:
        h = high if idx == 1 else min(high, max(base, base + 0.05))
        lo = low if idx == 2 else max(low, min(base, base - 0.05))
        o = base
        c = base
        rows.append((int(cur.timestamp()), o, h, lo, c, 100))
        cur += datetime.timedelta(minutes=1)
        idx += 1
    if bleed_next_high is not None:
        # Simulate an inclusive broker API leaking the HH:MM next-candle bar!
        rows.append((int(end.timestamp()), base, bleed_next_high, base, base, 100))
    return rows


class _MockHistoryBroker:
    def __init__(
        self,
        *,
        daily_by_sym: dict[str, list[tuple[int, float, float, float, float, int]]] | None = None,
        minute_by_key: dict[tuple[str, int, int], list[tuple[int, float, float, float, float, int]]]
        | None = None,
        fail_times: dict[tuple[str, str], int] | None = None,
        delay_s: float = 0.0,
    ) -> None:
        self.daily_by_sym = daily_by_sym or {}
        self.minute_by_key = minute_by_key or {}
        self.fail_times = dict(fail_times or {})
        self.delay_s = delay_s
        self.calls: list[tuple[str, str, int, int]] = []
        self._lock = threading.Lock()

    def history(
        self, venue_sym: str, resolution: str, range_from: int, range_to: int
    ) -> list[tuple[int, float, float, float, float, int]]:
        if self.delay_s > 0:
            time.sleep(self.delay_s)
        with self._lock:
            self.calls.append((venue_sym, resolution, range_from, range_to))
            fkey = (venue_sym, resolution)
            if self.fail_times.get(fkey, 0) > 0:
                self.fail_times[fkey] -= 1
                raise RuntimeError("temporary broker 502")
        if resolution == "D":
            return list(self.daily_by_sym.get(venue_sym, ()))
        return list(self.minute_by_key.get((venue_sym, range_from, range_to), ()))


def _daily_row(
    day: datetime.date, close: float, vol: int = 1000
) -> tuple[int, float, float, float, float, int]:
    ep = _epoch(day, 0, 0)
    return (ep, close, close + 1.0, max(0.05, close - 1.0), close, vol)


def _holiday(iso: str, name: str) -> HolidayRecord:
    return HolidayRecord(
        date_iso=iso,
        name=name,
        source="test",
        circular_ref="TEST",
        source_url="https://example.invalid",
        verification_status="VERIFIED",
        verified_at="2026-12-24",
    )


def _test_calendar() -> SmartNseCalendar:
    cal = SmartNseCalendar()
    # Seed explicit holidays covering a single holiday, consecutive holidays, New Year,
    # and a Muhurat special session for deterministic offline testing.
    cal._holidays = {
        "2026-12-25": _holiday("2026-12-25", "Christmas"),
        "2026-01-26": _holiday("2026-01-26", "Republic Day"),
        "2026-03-03": _holiday("2026-03-03", "Consec Holiday 1"),
        "2026-03-04": _holiday("2026-03-04", "Consec Holiday 2"),
        "2026-01-01": _holiday("2026-01-01", "New Year Holiday"),
    }
    cal._holiday_isos = frozenset(cal._holidays.keys())
    cal._special_sessions = {
        "2026-11-08": SpecialSessionRecord(
            date_iso="2026-11-08",
            kind="MUHURAT",
            name="Muhurat Trading",
            source="test",
            circular_ref="TEST",
            source_url="https://example.invalid",
            verified_at="2026-12-24",
            verification_status="VERIFIED",
            windows=({"start": "18:15", "end": "19:15"},),
        )
    }
    cal._classify_cache.clear()
    cal._year_cache.clear()
    cal._from_date = datetime.date(2025, 1, 1)
    cal._through_date = datetime.date(2027, 12, 31)
    return cal


def test_bug03_strict_half_open_boundary_blocks_inclusive_bleed() -> None:
    """WAAREERTL (624.95 vs 625.35) & DREDGECORP (706.35 vs 706.80): an inclusive
    broker API returning the 10:45:00 bar MUST NOT bleed into C3 (10:15..10:44)."""
    d = datetime.date(2026, 12, 24)
    prev = datetime.date(2026, 12, 23)
    w_from, w_to = _epoch(d, 10, 15), _epoch(d, 10, 44)
    broker = _MockHistoryBroker(
        daily_by_sym={
            "NSE:WAAREERTL-EQ": [_daily_row(prev, 620.0)],
            "NSE:DREDGECORP-EQ": [_daily_row(prev, 700.0)],
        },
        minute_by_key={
            ("NSE:WAAREERTL-EQ", w_from, w_to): _mk_1m_bars(
                d, (10, 15), (10, 45), base=622.0, high=624.95, low=620.0, bleed_next_high=625.35
            ),
            ("NSE:DREDGECORP-EQ", w_from, w_to): _mk_1m_bars(
                d, (10, 15), (10, 45), base=703.0, high=706.35, low=700.0, bleed_next_high=706.80
            ),
        },
    )
    svc = ObrBrokerCandleService(calendar=_test_calendar())
    waaree_c3, err1 = svc.fetch_completed_window(
        broker,
        "NSE:WAAREERTL",
        d,
        (10, 15),
        (10, 45),
        now_dt=datetime.datetime(2026, 12, 24, 10, 46, tzinfo=VENUE_TZ),
    )
    dredge_c3, err2 = svc.fetch_completed_window(
        broker,
        "NSE:DREDGECORP",
        d,
        (10, 15),
        (10, 45),
        now_dt=datetime.datetime(2026, 12, 24, 10, 46, tzinfo=VENUE_TZ),
    )
    assert err1 == "" and waaree_c3 is not None
    assert waaree_c3.high == 624.95
    assert waaree_c3.constituent_count == 30
    assert err2 == "" and dredge_c3 is not None
    assert dredge_c3.high == 706.35
    assert dredge_c3.constituent_count == 30


def test_bug03_six_affected_stocks_parity_and_unified_ge_invalidation() -> None:
    """Exact parity for WAAREERTL, DREDGECORP, VIKRAN, DCW, KEC, TEXRAIL and
    unified >= post-break ref_high invalidation across evaluation & restart."""
    d = datetime.date(2026, 12, 24)
    prev = datetime.date(2026, 12, 23)
    stocks = {
        "NSE:WAAREERTL": (620.0, 624.95, 619.0),
        "NSE:DREDGECORP": (700.0, 706.35, 699.0),
        "NSE:VIKRAN": (100.0, 101.20, 99.50),
        "NSE:DCW": (46.20, 46.80, 45.80),
        "NSE:KEC": (800.0, 808.00, 795.00),
        "NSE:TEXRAIL": (200.0, 202.00, 198.00),
    }
    daily = {}
    minute = {}
    for sym, (pc, ref_h, ref_l) in stocks.items():
        v = f"{sym}-EQ"
        daily[v] = [_daily_row(prev, pc)]
        minute[(v, _epoch(d, 9, 15), _epoch(d, 9, 44))] = _mk_1m_bars(
            d, (9, 15), (9, 45), base=pc, high=pc * 1.005, low=pc * 0.998
        )
        minute[(v, _epoch(d, 10, 15), _epoch(d, 10, 44))] = _mk_1m_bars(
            d, (10, 15), (10, 45), base=(ref_h + ref_l) / 2, high=ref_h, low=ref_l
        )
        minute[(v, _epoch(d, 10, 45), _epoch(d, 11, 14))] = _mk_1m_bars(
            d, (10, 45), (11, 15), base=ref_l, high=ref_h - 0.10, low=ref_l - (pc * 0.006)
        )
        # Subsequent 11:15-11:45 bar touches EXACTLY ref_high -> unified >= invalidates!
        minute[(v, _epoch(d, 11, 15), _epoch(d, 11, 44))] = _mk_1m_bars(
            d, (11, 15), (11, 45), base=ref_l, high=ref_h, low=ref_l - 0.05
        )
    broker = _MockHistoryBroker(daily_by_sym=daily, minute_by_key=minute)
    svc = ObrBrokerCandleService(calendar=_test_calendar())
    now_dt = datetime.datetime(2026, 12, 24, 11, 46, tzinfo=VENUE_TZ)
    for sym, (pc, ref_h, ref_l) in stocks.items():
        snap = svc.evaluate_obr_session(broker, sym, d, now_dt=now_dt)
        assert snap.status == "VERIFIED", sym
        assert snap.prev_close.close == pc
        assert snap.ref_high == ref_h
        assert snap.ref_low == ref_l
        assert snap.meta_pass is True
        # Exact Decimal parity (replaces raw float64 15th-digit drift, e.g.
        # WAAREERTL 0.6999999999999869 float64 vs 0.6999999999999839 exact Decimal).
        assert snap.c1 is not None
        expected_c1_pct = float(
            (Decimal(str(snap.c1.high)) - Decimal(str(snap.c1.low)))
            * Decimal(100)
            / Decimal(str(pc))
        )
        assert snap.c1_pct == expected_c1_pct
        # Unified >= post-break invalidation (exact touch at ref_high cancels setup)
        assert snap.invalidated_up is True
        assert snap.break_low is None


def test_bug03_missing_candle_blocks_and_never_fabricates() -> None:
    d = datetime.date(2026, 12, 24)
    prev = datetime.date(2026, 12, 23)
    w_from, w_to = _epoch(d, 10, 15), _epoch(d, 10, 44)
    rows = _mk_1m_bars(d, (10, 15), (10, 45), base=100.0, high=101.0, low=99.0)[:-1]  # 29/30
    broker = _MockHistoryBroker(
        daily_by_sym={"NSE:DCW-EQ": [_daily_row(prev, 46.20)]},
        minute_by_key={("NSE:DCW-EQ", w_from, w_to): rows},
    )
    svc = ObrBrokerCandleService(calendar=_test_calendar())
    win, err = svc.fetch_completed_window(
        broker,
        "NSE:DCW",
        d,
        (10, 15),
        (10, 45),
        now_dt=datetime.datetime(2026, 12, 24, 10, 46, tzinfo=VENUE_TZ),
    )
    assert win is None
    assert "incomplete 1m window" in err
    assert "29/30" in err


def test_bug03_session_recovery_respects_allow_local_cache_false(tmp_path: Path) -> None:
    """When allow_local_cache=False, OBR recovery never reads Local CandleDB/buffer."""
    from app.services.session_recovery import fetch_and_validate_session_candles

    broker = _MockHistoryBroker()
    # Provide an empty buffer DB file — must be completely ignored.
    buf_dir = tmp_path / "candle_buffer"
    buf_dir.mkdir(parents=True)
    (buf_dir / "candle_buffer.db").write_bytes(b"not-used")
    bars, rep = fetch_and_validate_session_candles(
        broker,
        "NSE:DCW",
        "30m",
        now_dt=datetime.datetime(2026, 12, 24, 10, 0, tzinfo=VENUE_TZ),
        data_dir=tmp_path,
        fail_fast=False,
        allow_local_cache=False,
    )
    assert bars == ()
    assert rep.status == "FAILED"
    assert len(broker.calls) == 1  # hit broker directly, never local cache


def test_bug05_smart_calendar_transitions_and_dcw_discrepancy(tmp_path: Path) -> None:
    cal = _test_calendar()
    cache_p = tmp_path / "prev_close_cache.json"
    mgr = VerifiedPrevCloseManager(calendar=cal, cache_path=cache_p)

    # Normal day, Monday after weekend, holiday, consecutive holidays, New Year, Muhurat
    assert mgr.resolve_prev_trading_date("2026-12-24")[0] == datetime.date(2026, 12, 23)
    assert mgr.resolve_prev_trading_date("2026-12-28")[0] == datetime.date(
        2026, 12, 24
    )  # Mon after Xmas
    assert mgr.resolve_prev_trading_date("2026-01-27")[0] == datetime.date(
        2026, 1, 23
    )  # Tue after Republic Day
    assert mgr.resolve_prev_trading_date("2026-03-05")[0] == datetime.date(
        2026, 3, 2
    )  # after 2 consec holidays
    assert mgr.resolve_prev_trading_date("2026-01-02")[0] == datetime.date(
        2025, 12, 31
    )  # New Year transition
    assert mgr.resolve_prev_trading_date("2026-11-09")[0] == datetime.date(
        2026, 11, 8
    )  # day after Muhurat

    # DCW discrepancy: 14:45 partial intraday close 46.08 vs broker Daily Close 46.20
    d = datetime.date(2026, 12, 24)
    prev = datetime.date(2026, 12, 23)
    broker = _MockHistoryBroker(daily_by_sym={"NSE:DCW-EQ": [_daily_row(prev, 46.20, vol=0)]})
    rec = mgr.get_verified_prev_close(broker, "NSE:DCW", d)
    assert rec.is_verified and rec.close == 46.20 and rec.status == PrevCloseStatus.VERIFIED

    # Pin into OBREngine and verify intraday lastBarClose (46.08) cannot overwrite!
    eng = OBREngine(StrategyConfig())
    eng.lastBarClose = 46.08
    eng.set_verified_prev_close(46.20, prev.isoformat(), session_date=d.isoformat())
    eng.process_bar(EngineBar(0, "2026-12-24 09:15:00", 46.20, 46.50, 46.10, 46.30, 100, d))
    assert eng.prevDayClose == 46.20
    eng.reset_for_new_day(datetime.date(2026, 12, 28))
    assert eng.verifiedPrevDayClose is None  # rollover clears pinned close!

    # BrokerFeedProvider ignores unverified WS prev_close once pinned
    class _Face:
        def poll(self) -> tuple:
            return ()

        def health(self) -> tuple[bool, str]:
            return True, "ok"

        def subscribe(self, _s: tuple) -> None: ...
        def close(self) -> None: ...

    bf = BrokerFeedProvider(_Face(), timeframe="30m")
    bf.set_verified_prev_close("NSE:DCW", 46.20)
    bf._subscribed = ("NSE:DCW",)
    bf._ingest(
        {
            "symbol": "NSE:DCW-EQ",
            "price": 46.10,
            "timestamp": "2026-12-24 09:20:00",
            "prev_close": 46.08,
        }
    )
    assert bf.prev_close["NSE:DCW"] == 46.20

    # Cache hit on restart (second manager reading same disk file)
    mgr2 = VerifiedPrevCloseManager(calendar=cal, cache_path=cache_p)
    rec2 = mgr2.get_verified_prev_close(broker, "NSE:DCW", d)
    assert rec2.cache_hit is True and rec2.status == PrevCloseStatus.CACHE_VERIFIED
    assert rec2.close == 46.20
    assert len(broker.calls) == 1  # zero duplicate API call!

    # Corrupt cache rejected safely
    payload = json.loads(cache_p.read_text(encoding="utf-8"))
    for k in payload["entries"]:
        payload["entries"][k]["close"] = 999.99
    cache_p.write_text(json.dumps(payload), encoding="utf-8")
    mgr3 = VerifiedPrevCloseManager(calendar=cal, cache_path=cache_p)
    assert mgr3.stats["entries"] == 0


def test_bug05_validation_failures_retry_dedupe_and_isolation() -> None:
    cal = _test_calendar()
    d = datetime.date(2026, 12, 24)
    prev = datetime.date(2026, 12, 23)
    # 1. Incomplete current-day daily candle rejected
    b_inc = _MockHistoryBroker(daily_by_sym={"NSE:A-EQ": [_daily_row(d, 100.0)]})
    mgr = VerifiedPrevCloseManager(calendar=cal, max_retries=0)
    r_inc = mgr.get_verified_prev_close(b_inc, "NSE:A", d)
    assert not r_inc.is_verified and r_inc.status == PrevCloseStatus.DATE_MISMATCH

    # 2. Wrong previous trading date rejected
    b_old = _MockHistoryBroker(
        daily_by_sym={"NSE:B-EQ": [_daily_row(datetime.date(2026, 12, 22), 100.0)]}
    )
    r_old = mgr.get_verified_prev_close(b_old, "NSE:B", d)
    assert not r_old.is_verified and r_old.status == PrevCloseStatus.DATE_MISMATCH

    # 3. Missing candle rejected
    r_miss = mgr.get_verified_prev_close(_MockHistoryBroker(), "NSE:C", d)
    assert not r_miss.is_verified and r_miss.status == PrevCloseStatus.MISSING_DATA

    # 4. Temporary failure recovers via bounded retry; one failing symbol doesn't block 20 healthy
    daily = {f"NSE:S{i:02d}-EQ": [_daily_row(prev, 100.0 + i)] for i in range(21)}
    daily.pop("NSE:S05-EQ")
    b_mix = _MockHistoryBroker(daily_by_sym=daily, fail_times={("NSE:S03-EQ", "D"): 1})
    mgr_r = VerifiedPrevCloseManager(calendar=cal, max_retries=2, retry_backoff_s=0.0)
    results = {
        f"NSE:S{i:02d}": mgr_r.get_verified_prev_close(b_mix, f"NSE:S{i:02d}", d) for i in range(21)
    }
    assert sum(1 for r in results.values() if r.is_verified) == 20
    assert results["NSE:S03"].is_verified is True
    assert results["NSE:S05"].status == PrevCloseStatus.MISSING_DATA

    # 5. Concurrent duplicate requests single-flight deduped to 1 API call
    b_slow = _MockHistoryBroker(daily_by_sym={"NSE:DUP-EQ": [_daily_row(prev, 55.0)]}, delay_s=0.05)
    mgr_d = VerifiedPrevCloseManager(calendar=cal)
    outs: list[Any] = []
    threads = [
        threading.Thread(
            target=lambda: outs.append(mgr_d.get_verified_prev_close(b_slow, "NSE:DUP", d))
        )
        for _ in range(5)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(b_slow.calls) == 1
    assert all(o.is_verified and o.close == 55.0 for o in outs)


def test_bug05_threshold_boundary_and_api_efficiency_21_100_500() -> None:
    cal = _test_calendar()
    d = datetime.date(2026, 12, 24)
    prev = datetime.date(2026, 12, 23)
    # Exact decimal boundary parity (replaces old IEEE-754 float defect where
    # (100.35 - 100.00) / 100.0 * 100.0 evaluated to 0.3499999999999943 < 0.35).
    broker_b = _MockHistoryBroker(
        daily_by_sym={"NSE:BND-EQ": [_daily_row(prev, 100.0)]},
        minute_by_key={
            ("NSE:BND-EQ", _epoch(d, 9, 15), _epoch(d, 9, 44)): _mk_1m_bars(
                d, (9, 15), (9, 45), base=100.0, high=100.35, low=100.00
            ),
            ("NSE:BND-EQ", _epoch(d, 10, 15), _epoch(d, 10, 44)): _mk_1m_bars(
                d, (10, 15), (10, 45), base=100.0, high=100.50, low=99.80
            ),
            ("NSE:BND-EQ", _epoch(d, 10, 45), _epoch(d, 11, 14)): _mk_1m_bars(
                d, (10, 45), (11, 15), base=100.0, high=100.45, low=100.00
            ),
        },
    )
    svc_b = ObrBrokerCandleService(calendar=cal)
    snap_b = svc_b.evaluate_obr_session(
        broker_b, "NSE:BND", d, now_dt=datetime.datetime(2026, 12, 24, 11, 16, tzinfo=VENUE_TZ)
    )
    assert snap_b.c1_pct == pytest.approx(0.35, abs=1e-12)
    assert snap_b.c4_pct == pytest.approx(0.45, abs=1e-12)
    assert snap_b.meta_pass is True

    # Just below exact boundary (0.349999% C1 / 0.449999% C4) MUST FAIL
    broker_below = _MockHistoryBroker(
        daily_by_sym={"NSE:BELOW-EQ": [_daily_row(prev, 1000.0)]},
        minute_by_key={
            ("NSE:BELOW-EQ", _epoch(d, 9, 15), _epoch(d, 9, 44)): _mk_1m_bars(
                d, (9, 15), (9, 45), base=1000.0, high=1003.49999, low=1000.0
            ),
            ("NSE:BELOW-EQ", _epoch(d, 10, 15), _epoch(d, 10, 44)): _mk_1m_bars(
                d, (10, 15), (10, 45), base=1000.0, high=1005.0, low=998.0
            ),
            ("NSE:BELOW-EQ", _epoch(d, 10, 45), _epoch(d, 11, 14)): _mk_1m_bars(
                d, (10, 45), (11, 15), base=1000.0, high=1004.5, low=1000.0
            ),
        },
    )
    snap_below = svc_b.evaluate_obr_session(
        broker_below,
        "NSE:BELOW",
        d,
        now_dt=datetime.datetime(2026, 12, 24, 11, 16, tzinfo=VENUE_TZ),
    )
    assert snap_below.meta_pass is False

    # Example 2: prev_close=500.00, C4=502.25..500.00 -> exact 0.45% PASS
    broker_p = _MockHistoryBroker(
        daily_by_sym={"NSE:BND2-EQ": [_daily_row(prev, 500.0)]},
        minute_by_key={
            ("NSE:BND2-EQ", _epoch(d, 9, 15), _epoch(d, 9, 44)): _mk_1m_bars(
                d, (9, 15), (9, 45), base=500.0, high=501.75, low=500.00
            ),
            ("NSE:BND2-EQ", _epoch(d, 10, 15), _epoch(d, 10, 44)): _mk_1m_bars(
                d, (10, 15), (10, 45), base=500.0, high=503.00, low=499.00
            ),
            ("NSE:BND2-EQ", _epoch(d, 10, 45), _epoch(d, 11, 14)): _mk_1m_bars(
                d, (10, 45), (11, 15), base=500.0, high=502.25, low=500.00
            ),
        },
    )
    snap_p = svc_b.evaluate_obr_session(
        broker_p, "NSE:BND2", d, now_dt=datetime.datetime(2026, 12, 24, 11, 16, tzinfo=VENUE_TZ)
    )
    assert snap_p.c1_pct == pytest.approx(0.35, abs=1e-12)
    assert snap_p.c4_pct == pytest.approx(0.45, abs=1e-12)
    assert snap_p.meta_pass is True

    # Custom user thresholds are respected (never overwritten with 0.35 / 0.45)
    snap_custom = svc_b.evaluate_obr_session(
        broker_p,
        "NSE:BND2",
        d,
        now_dt=datetime.datetime(2026, 12, 24, 11, 16, tzinfo=VENUE_TZ),
        c1_threshold_pct=0.350001,
        c4_threshold_pct=0.45,
    )
    assert snap_custom.meta_pass is False

    # API efficiency for 21, 100, and 500 symbols (1 fetch/sym + 100% cache hit on pass 2)
    for count in (21, 100, 500):
        daily = {f"NSE:SYM{i:04d}-EQ": [_daily_row(prev, 100.0 + i * 0.1)] for i in range(count)}
        b = _MockHistoryBroker(daily_by_sym=daily)
        mgr = VerifiedPrevCloseManager(calendar=cal)
        t0 = time.perf_counter()
        for i in range(count):
            assert mgr.get_verified_prev_close(b, f"NSE:SYM{i:04d}", d).is_verified
        t1 = time.perf_counter()
        for i in range(count):
            assert mgr.get_verified_prev_close(b, f"NSE:SYM{i:04d}", d).cache_hit
        assert mgr.stats["api_calls"] == count
        assert mgr.stats["cache_hits"] == count
        assert (t1 - t0) < 2.0


def test_rate_limit_and_circuit_open_stop_blind_retries() -> None:
    """HTTP 429 / governor shed / open circuit must not burn retries during cooldown."""

    class _RateLimitError(RuntimeError):
        http_status = 429
        error_category = "rate_limit"

    class _CircuitError(RuntimeError):
        http_status = 503
        error_category = "circuit_open"

    class _AlwaysFailBroker:
        def __init__(self, exc: Exception) -> None:
            self.exc = exc
            self.calls = 0

        def history(self, _sym: str, _res: str, _f: int, _t: int) -> list[dict]:
            self.calls += 1
            raise self.exc

    cal = _test_calendar()
    d = datetime.date(2026, 12, 24)
    sleeps: list[float] = []

    b429 = _AlwaysFailBroker(_RateLimitError("rate limited (HTTP 429, retry in 5s)"))
    svc = ObrBrokerCandleService(
        calendar=cal, max_retries=2, retry_backoff_s=0.1, sleep_fn=sleeps.append
    )
    rec = svc.prev_close_manager.get_verified_prev_close(b429, "NSE:DCW", d)
    assert not rec.is_verified
    assert b429.calls == 1
    assert sleeps == []

    b_circ = _AlwaysFailBroker(_CircuitError("venue circuit open"))
    win, err = svc.fetch_completed_window(
        b_circ,
        "NSE:DCW",
        d,
        (9, 15),
        (9, 45),
        now_dt=datetime.datetime(2026, 12, 24, 10, 0, tzinfo=VENUE_TZ),
    )
    assert win is None and "circuit open" in err.lower()
    assert b_circ.calls == 1
    assert sleeps == []
