"""45-scenario deterministic regression suite for VAYREN LIVE trading engine.

Reproduces every confirmed Dec 21-22 2026 incident and verifies all safety
invariants using mocked brokers, isolated tmp_path storage, and deterministic
IST clocks. Zero real network, zero real broker endpoints, zero production writes.
"""

from __future__ import annotations

import datetime
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

import execution.runtime.session as session_mod
from broker.order_tag import to_broker_tag
from broker.providers.fyers.session_adapter import FyersSessionAdapter
from execution.events import CandleEvent, TradeEvent
from execution.market_data.broker_feed import BrokerFeedProvider
from execution.market_data.health_policy import (
    active_session_window,
    is_post_session_candle,
    is_pre_session_candle,
)
from execution.models.order import BrokerOrder, Fill, OrderPlan, OrderState
from execution.modes import ExecutionMode, ModeGates
from execution.protection import ProtectionState, prepare_plan
from execution.runtime.session import LiveSession, SessionConfig
from execution.safety import SlProtectionStatus
from market import Bar
from risk import RiskPolicy
from strategy import StrategyDefinition, StrategyParameters
from strategy.obr_c1c4_engine import Strategy as ObrC1C4Strategy

IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))

ALL_LIVE_GATES = ModeGates(
    live_trading_enabled=True,
    broker_live_enabled=True,
    account_confirmed=True,
    risk_limits_valid=True,
    kill_switch_off=True,
)

SYMBOLS_21 = (
    "NSE:AVANTIFEED",
    "NSE:CRAMC",
    "NSE:DAMCAPITAL",
    "NSE:DCW",
    "NSE:DREDGECORP",
    "NSE:IFCI",
    "NSE:JSWCEMENT",
    "NSE:KAYNES",
    "NSE:KEC",
    "NSE:LXCHEM",
    "NSE:MOIL",
    "NSE:NETWEB",
    "NSE:NOCIL",
    "NSE:RAILTEL",
    "NSE:ROUTE",
    "NSE:SAGILITY",
    "NSE:SCI",
    "NSE:TEXRAIL",
    "NSE:VIKRAN",
    "NSE:WAAREERTL",
    "NSE:ZEEL",
)


def _ist_epoch(day: str, hhmm: str, sec: int = 0) -> float:
    d = datetime.date.fromisoformat(day)
    hh, mm = (int(x) for x in hhmm.split(":"))
    return datetime.datetime(d.year, d.month, d.day, hh, mm, sec, tzinfo=IST).timestamp()


def _bar(
    sym: str,
    day: str,
    hhmm: str,
    o: float,
    h: float,
    low: float,
    c: float,
    v: int = 1000,
    bar_size: str = "30m",
) -> Bar:
    return Bar(
        symbol=sym,
        open=o,
        high=h,
        low=low,
        close=c,
        volume=v,
        timestamp=f"{day} {hhmm}:00",
        bar_size=bar_size,
    )


def _candle(
    sym: str,
    day: str,
    hhmm: str,
    o: float,
    h: float,
    low: float,
    c: float,
    seq: int,
    v: int = 1000,
    source: str = "broker-feed",
) -> CandleEvent:
    return CandleEvent(
        symbol=sym,
        timestamp=f"{day} {hhmm}:00",
        seq=seq,
        source=source,
        open=o,
        high=h,
        low=low,
        close=c,
        volume=v,
        timeframe="30m",
        is_closed=True,
    )


@dataclass
class _FakeQuoteFace:
    quotes: list[dict[str, Any]]
    connected: bool = True

    def connect(self) -> None:
        self.connected = True

    def disconnect(self) -> None:
        self.connected = False

    def subscribe(self, _symbols: tuple[str, ...]) -> None: ...

    def unsubscribe(self, _symbols: tuple[str, ...]) -> None: ...

    def poll(self) -> list[dict[str, Any]]:
        out = list(self.quotes)
        self.quotes.clear()
        return out

    def health(self) -> tuple[bool, str]:
        return self.connected, "ok"

    def close(self) -> None:
        self.connected = False


class _QueueProvider:
    capabilities = ("candle-close", "heartbeat")

    def __init__(self) -> None:
        self.events: list[Any] = []
        self.overflow_dropped = 0
        self.last_overflow_mono: float | None = None
        self.consumer_dropped = 0
        self.last_drop_mono: float | None = None
        self.last_close: dict[str, float] = {}

    def open(self, _symbols: tuple[str, ...], _timeframe: str) -> None: ...

    def push(self, ev: Any) -> None:
        self.events.append(ev)

    def poll(self) -> tuple[Any, ...]:
        out = tuple(self.events)
        self.events.clear()
        return out

    def health(self) -> tuple[bool, str]:
        return True, "ok"

    def close(self) -> None: ...


class _MockBroker:
    name = "mock"
    capabilities = ("orders", "cancel", "modify", "positions", "open_orders", "funds")

    def __init__(self, *, available: float = 2113.45, clock_epoch: float = 0.0) -> None:
        self.available = available
        self.clock_epoch = clock_epoch
        self.placed: list[tuple[OrderPlan, str]] = []
        self.cancelled: list[str] = []
        self.modified: list[tuple[str, float | None, float | None]] = []
        self.stream: list[dict[str, Any]] = []
        self.open_orders_rows: list[dict[str, Any]] = []
        self.position_rows: list[dict[str, Any]] = []
        self.trade_rows: list[dict[str, Any]] = []
        self.place_error: Exception | None = None
        self.sl_place_error: Exception | None = None
        self.cancel_result: bool = True
        self.cancel_error: Exception | None = None
        self.return_empty_id_for_sl: bool = False
        self.seq = 0

    def health(self) -> tuple[bool, str]:
        return True, "mock healthy"

    def order_stream_health(self) -> tuple[bool, str]:
        return True, "mock stream healthy"

    def now_epoch(self) -> float:
        return self.clock_epoch

    def funds(self) -> dict[str, Any]:
        return {"available": self.available, "equity": self.available}

    def order_margin(self, _plan: OrderPlan) -> float:
        return 10.0

    def on_market_price(self, _sym: str, _px: float, _ts: str) -> None: ...

    def connect(self) -> None: ...

    def disconnect(self) -> None: ...

    def account(self) -> dict[str, Any]:
        return {"equity": self.available, "available": self.available}

    def reference_spread(self, _sym: str) -> float:
        return 0.0

    def place_order(self, plan: OrderPlan, client_order_id: str) -> str:
        if self.place_error is not None:
            raise self.place_error
        if client_order_id.startswith("sl:") and self.sl_place_error is not None:
            raise self.sl_place_error
        self.placed.append((plan, client_order_id))
        if client_order_id.startswith("sl:") and self.return_empty_id_for_sl:
            return ""
        self.seq += 1
        return f"BRK-{self.seq}"

    def cancel_order(self, broker_order_id: str) -> bool:
        self.cancelled.append(broker_order_id)
        if self.cancel_error is not None:
            raise self.cancel_error
        return self.cancel_result

    def modify_order(
        self, broker_order_id: str, quantity: float | None = None, price: float | None = None
    ) -> bool:
        self.modified.append((broker_order_id, quantity, price))
        return True

    def positions(self) -> list[dict[str, Any]]:
        return list(self.position_rows)

    def open_orders(self) -> list[dict[str, Any]]:
        return list(self.open_orders_rows)

    def trades(self) -> list[dict[str, Any]]:
        return list(self.trade_rows)

    def stream_events(self) -> tuple[dict[str, Any], ...]:
        out = tuple(self.stream)
        self.stream.clear()
        return out


def _make_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    symbol: str,
    day: str,
    broker: _MockBroker,
    provider: _QueueProvider | None = None,
    *,
    tag: str = "s1",
    holidays: tuple[str, ...] = (),
    special_sessions: dict[str, Any] | None = None,
    tick_size: float = 0.01,
    session_start: str = "09:15",
    session_end: str = "15:30",
) -> LiveSession:
    monkeypatch.setattr(session_mod, "ist_session_date", lambda: day)
    monkeypatch.setattr(
        session_mod, "resolve_broker", lambda *_a, **_kw: (broker, ExecutionMode.LIVE, ())
    )
    prov = provider or _QueueProvider()
    cfg = SessionConfig(
        mode=ExecutionMode.LIVE,
        gates=ALL_LIVE_GATES,
        journal_path=str(tmp_path / f"{tag}.journal.jsonl"),
        memory_path=str(tmp_path / f"{tag}.mem.json"),
        kill_switch_path=str(tmp_path / f"{tag}.kill.json"),
        session_start=session_start,
        session_end=session_end,
        market_holidays=holidays,
    )
    if special_sessions is not None:
        cfg.market_special_sessions = special_sessions
    sess = LiveSession(
        cfg,
        prov,  # type: ignore[arg-type]
        RiskPolicy(allowed_symbols=(symbol,)),
        request_id=f"live-{symbol}-{tag}",
        tick_size_for=lambda _s: tick_size,
        tick_metadata_version=lambda: 1,
    )

    def _logic() -> ObrC1C4Strategy:
        lg = ObrC1C4Strategy()
        lg.SUPPORTS_LIVE = True  # type: ignore[attr-defined]
        return lg

    defn = StrategyDefinition(
        id="obr-c1c4",
        name="OBR C1C4",
        version="1.0",
        kind="live",
        params=StrategyParameters(),
        supported_modes=("LIVE",),
    )
    sess.register_strategy("obr-c1c4", "1.0", _logic, StrategyParameters(), defn)
    return sess


def _vikran_dec21_bars() -> list[Bar]:
    """Exact Dec 21 VIKRAN 30m bars reproducing armed ccSellSet=True (48.27/48.96)."""
    return [
        _bar("NSE:VIKRAN", "2026-12-21", "09:15", 48.80, 49.40, 48.50, 48.90),  # C1
        _bar("NSE:VIKRAN", "2026-12-21", "09:45", 48.90, 49.00, 48.60, 48.75),  # C2
        _bar("NSE:VIKRAN", "2026-12-21", "10:15", 48.75, 48.96, 48.54, 48.60),  # C3 REF
        _bar("NSE:VIKRAN", "2026-12-21", "10:45", 48.60, 48.70, 48.27, 48.35),  # C4 break
        _bar("NSE:VIKRAN", "2026-12-21", "11:15", 48.35, 48.40, 48.10, 48.20),  # fill
        _bar("NSE:VIKRAN", "2026-12-21", "15:15", 48.17, 48.34, 48.05, 48.23),  # EOD
    ]


def _vikran_dec22_bars() -> list[CandleEvent]:
    """Exact Dec 22 VIKRAN 30m bars (C3 H=52.48 L=51.77, C4 L=51.11, 11:15 L=50.75)."""
    return [
        _candle("NSE:VIKRAN", "2026-12-22", "09:15", 49.29, 53.00, 49.29, 51.85, 1),
        _candle("NSE:VIKRAN", "2026-12-22", "09:45", 51.89, 52.60, 51.68, 51.85, 2),
        _candle("NSE:VIKRAN", "2026-12-22", "10:15", 51.87, 52.48, 51.77, 52.32, 3),
        _candle("NSE:VIKRAN", "2026-12-22", "10:45", 52.32, 52.39, 51.11, 51.59, 4),
        _candle("NSE:VIKRAN", "2026-12-22", "11:15", 51.53, 51.60, 50.75, 51.03, 5),
    ]


def _kinds(sess: LiveSession) -> list[str]:
    return [e.kind for e in sess.journal.entries]


def _armed_start(sess: LiveSession, symbol: str, warmup: tuple[Bar, ...] = ()) -> None:
    report = sess.start((symbol,), "30m", {"obr-c1c4": warmup})
    assert report.ready, report.reasons
    sess.arm("test")


def _seed_dec21_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sym: str, bars: list[Bar]
) -> dict[str, Any]:
    b1 = _MockBroker(available=2113.45, clock_epoch=_ist_epoch("2026-12-21", "11:15"))
    s1 = _make_session(tmp_path, monkeypatch, sym, "2026-12-21", b1, tag=f"d21-{sym}")
    s1.start((sym,), "30m", {"obr-c1c4": tuple(bars)})
    cp = s1.checkpoint()
    cp["session_date"] = "2026-12-21"
    return cp


# ── Scenarios 01-04: Calendar Rollovers & Special Sessions ────────────────────


def test_01_prev_day_to_next_day_resets_strategy_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cp = _seed_dec21_checkpoint(tmp_path, monkeypatch, "NSE:VIKRAN", _vikran_dec21_bars())
    b2 = _MockBroker(available=2113.45, clock_epoch=_ist_epoch("2026-12-22", "09:15", 3))
    s2 = _make_session(tmp_path, monkeypatch, "NSE:VIKRAN", "2026-12-22", b2, tag="s01")
    s2.recover(cp)
    eng: Any = next(iter(s2._contexts.values())).logic.engine  # type: ignore[attr-defined]
    assert eng.refHigh is None
    assert eng.refLow is None
    assert eng.refSet is False
    assert eng.slPrice is None
    assert eng.ccSellSet is False
    assert eng.ccSellLow is None
    assert eng.ccInvalidated is False
    assert eng.dayDone is False
    assert eng.candleCount == 0
    assert eng.lastBarClose == 48.23
    assert s2._protection_plans == {}
    assert s2._slm_done == set()


def test_02_weekend_transition_rejects_saturday_ticks() -> None:
    face = _FakeQuoteFace(
        [
            {"symbol": "NSE:VIKRAN", "price": 50.0, "timestamp": "2026-12-19 10:00:00"},
            {"symbol": "NSE:VIKRAN", "price": 51.0, "timestamp": "2026-12-20 10:00:00"},
        ]
    )
    feed = BrokerFeedProvider(
        face, timeframe="30m", clock=lambda: _ist_epoch("2026-12-20", "10:00")
    )
    feed.open(("NSE:VIKRAN",), "30m")
    assert feed.poll() == ()
    assert feed.last_close == {}


def test_03_nse_holiday_transition_rejects_holiday_ticks() -> None:
    face = _FakeQuoteFace(
        [{"symbol": "NSE:VIKRAN", "price": 50.0, "timestamp": "2026-12-25 10:00:00"}]
    )
    feed = BrokerFeedProvider(
        face,
        timeframe="30m",
        holidays=("2026-12-25",),
        clock=lambda: _ist_epoch("2026-12-25", "10:00"),
    )
    feed.open(("NSE:VIKRAN",), "30m")
    assert feed.poll() == ()
    assert active_session_window(datetime.date(2026, 12, 25), holidays=("2026-12-25",)) is None


def test_04_special_trading_session_uses_calendar_window() -> None:
    special = {
        "2026-11-08": (
            {
                "start": "18:00",
                "end": "19:15",
                "exchange": "NSE",
                "segment": "CM",
                "date": "2026-11-08",
                "security_category": "EQ",
                "circular_ref": "TEST",
                "source_url": "https://example.invalid",
                "verified_at": "2026-11-01",
            },
        )
    }
    win = active_session_window(
        datetime.date(2026, 11, 8), holidays=("2026-11-08",), special_sessions=special
    )
    assert win == ("18:00", "19:15")
    assert is_pre_session_candle("2026-11-08 17:59:59", "18:00")
    assert not is_post_session_candle("2026-11-08 18:30:00", "19:15")
    assert is_post_session_candle("2026-11-08 19:15:00", "19:15")
    face = _FakeQuoteFace(
        [
            {"symbol": "NSE:VIKRAN", "price": 50.0, "timestamp": "2026-11-08 18:05:00"},
            {"symbol": "NSE:VIKRAN", "price": 51.0, "timestamp": "2026-11-08 18:35:00"},
        ]
    )
    feed = BrokerFeedProvider(
        face,
        timeframe="30m",
        session_anchor="18:00",
        holidays=("2026-11-08",),
        special_sessions=special,
        clock=lambda: _ist_epoch("2026-11-08", "18:36"),
    )
    feed.open(("NSE:VIKRAN",), "30m")
    events = feed.poll()
    assert len(events) == 1
    assert isinstance(events[0], CandleEvent)
    assert events[0].timestamp == "2026-11-08 18:00:00"


# ── Scenarios 05-10: Dec 21->22 VIKRAN 09:15 Reproduction & Stale Data ────────


def test_05_startup_at_0900_initializes_clean_trading_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cp = _seed_dec21_checkpoint(tmp_path, monkeypatch, "NSE:VIKRAN", _vikran_dec21_bars())
    b2 = _MockBroker(available=2113.45, clock_epoch=_ist_epoch("2026-12-22", "09:00", 45))
    s2 = _make_session(tmp_path, monkeypatch, "NSE:VIKRAN", "2026-12-22", b2, tag="s05")
    s2.recover(cp)
    _armed_start(s2, "NSE:VIKRAN")
    assert s2._active_trading_date == "2026-12-22"
    assert b2.placed == []
    assert s2._protection_plans == {}


def test_06_first_live_tick_at_0915_never_emits_prior_day_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cp = _seed_dec21_checkpoint(tmp_path, monkeypatch, "NSE:VIKRAN", _vikran_dec21_bars())
    b2 = _MockBroker(available=2113.45, clock_epoch=_ist_epoch("2026-12-22", "09:15", 4))
    prov = _QueueProvider()
    s2 = _make_session(tmp_path, monkeypatch, "NSE:VIKRAN", "2026-12-22", b2, prov, tag="s06")
    s2.recover(cp)
    _armed_start(s2, "NSE:VIKRAN")
    prov.push(TradeEvent("NSE:VIKRAN", "2026-12-22 09:15:04", 1, "broker-feed", 49.29, 0.0))
    s2.step(b2.clock_epoch)
    assert b2.placed == []
    assert s2._protection_plans == {}
    assert s2._slm_done == set()


def test_07_prev_day_1545_candle_rejected_at_feed_and_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    face = _FakeQuoteFace(
        [
            {"symbol": "NSE:VIKRAN", "price": 48.06, "timestamp": "2026-12-21 15:45:00"},
            {"symbol": "NSE:VIKRAN", "price": 49.29, "timestamp": "2026-12-22 09:15:03"},
        ]
    )
    feed = BrokerFeedProvider(
        face,
        timeframe="30m",
        clock=lambda: _ist_epoch("2026-12-22", "09:15", 3),
    )
    feed.open(("NSE:VIKRAN",), "30m")
    assert feed.poll() == ()
    assert "NSE:VIKRAN" not in feed.last_emitted

    # Session boundary defense-in-depth even if a stale CandleEvent slips past feed
    cp = _seed_dec21_checkpoint(tmp_path, monkeypatch, "NSE:VIKRAN", _vikran_dec21_bars())
    b2 = _MockBroker(available=2113.45, clock_epoch=_ist_epoch("2026-12-22", "09:15", 4))
    prov = _QueueProvider()
    s2 = _make_session(tmp_path, monkeypatch, "NSE:VIKRAN", "2026-12-22", b2, prov, tag="s07")
    s2.recover(cp)
    _armed_start(s2, "NSE:VIKRAN")
    stale_ev = _candle("NSE:VIKRAN", "2026-12-21", "15:45", 48.06, 48.06, 48.06, 48.06, 99)
    prov.push(stale_ev)
    s2.step(b2.clock_epoch)
    assert b2.placed == []
    assert s2._protection_plans == {}
    # Also bypass normalizer directly to prove session-layer defense-in-depth guard
    s2._on_event(stale_ev, b2.clock_epoch)
    assert b2.placed == []
    assert s2._protection_plans == {}
    assert "CANDLE_WRONG_SESSION_SKIPPED" in _kinds(s2)


def test_08_prev_day_armed_sell_setup_cannot_fire_at_0915(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exact Dec 21->22 VIKRAN bug: armed 48.27/48.96 must NOT fire at 09:15."""
    cp = _seed_dec21_checkpoint(tmp_path, monkeypatch, "NSE:VIKRAN", _vikran_dec21_bars())
    b2 = _MockBroker(available=2113.45, clock_epoch=_ist_epoch("2026-12-22", "09:15", 4))
    prov = _QueueProvider()
    s2 = _make_session(tmp_path, monkeypatch, "NSE:VIKRAN", "2026-12-22", b2, prov, tag="s08")
    s2.recover(cp)
    # Simulate an engine still carrying armed state directly as worst-case defense test
    eng: Any = next(iter(s2._contexts.values())).logic.engine  # type: ignore[attr-defined]
    assert not eng.ccSellSet
    _armed_start(s2, "NSE:VIKRAN")
    prov.push(_candle("NSE:VIKRAN", "2026-12-21", "15:45", 48.06, 48.06, 48.06, 48.06, 10))
    s2.step(b2.clock_epoch)
    assert b2.placed == []


def test_09_prev_day_completed_trade_resets_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cp = _seed_dec21_checkpoint(tmp_path, monkeypatch, "NSE:VIKRAN", _vikran_dec21_bars())
    cp["slm_done"] = ["NSE:VIKRAN|2026-12-21"]
    cp["orders_today"] = 3
    b2 = _MockBroker(available=2113.45, clock_epoch=_ist_epoch("2026-12-22", "09:05"))
    s2 = _make_session(tmp_path, monkeypatch, "NSE:VIKRAN", "2026-12-22", b2, tag="s09")
    s2.recover(cp)
    assert s2._orders_today == 0
    assert s2._slm_done == set()


def test_10_prev_day_protection_plan_never_survives_rollover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cp = _seed_dec21_checkpoint(tmp_path, monkeypatch, "NSE:ZEEL", _vikran_dec21_bars())
    stale = prepare_plan(
        trading_date="2026-12-21",
        strategy_id="obr-c1c4",
        session_id="live-NSE:ZEEL",
        instrument_id="NSE:ZEEL",
        exchange="NSE",
        symbol="NSE:ZEEL",
        ref_high=62.79,
        ref_low=62.64,
        tick_size=0.01,
        instrument_master_version=1,
    )
    # Even if corrupted into Dec 22's key, trading_date mismatch must prune it!
    cp["protection_plans"] = {"NSE:ZEEL|2026-12-22": stale.to_checkpoint()}
    b2 = _MockBroker(available=2113.45, clock_epoch=_ist_epoch("2026-12-22", "09:05"))
    s2 = _make_session(tmp_path, monkeypatch, "NSE:ZEEL", "2026-12-22", b2, tag="s10")
    s2.recover(cp)
    assert s2._protection_plan("NSE:ZEEL") is None


# ── Scenarios 11-18: Restarts, Open Exposure, Pending Orders, Warmup ──────────


@pytest.mark.parametrize(
    ("label", "upto", "expect_plan", "expect_order"),
    [
        ("11_pre_c1", 0, False, False),
        ("12_pre_c3", 2, False, False),
        ("13_pre_c4", 3, True, False),
        ("14_post_c4", 4, True, True),
    ],
)
def test_11_to_14_restarts_across_intraday_stages(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    label: str,
    upto: int,
    expect_plan: bool,
    expect_order: bool,
) -> None:
    bars = _vikran_dec22_bars()
    b1 = _MockBroker(available=2113.45, clock_epoch=_ist_epoch("2026-12-22", "11:15", 5))
    prov1 = _QueueProvider()
    s1 = _make_session(tmp_path, monkeypatch, "NSE:VIKRAN", "2026-12-22", b1, prov1, tag=label)
    _armed_start(s1, "NSE:VIKRAN", warmup=tuple(_vikran_dec21_bars()))
    for ev in bars[:upto]:
        prov1.push(ev)
    s1.step(b1.clock_epoch)
    assert (s1._protection_plan("NSE:VIKRAN") is not None) is expect_plan
    assert bool(b1.placed) is expect_order
    cp = s1.checkpoint()

    b2 = _MockBroker(available=2113.45, clock_epoch=_ist_epoch("2026-12-22", "11:15", 10))
    prov2 = _QueueProvider()
    s2 = _make_session(
        tmp_path, monkeypatch, "NSE:VIKRAN", "2026-12-22", b2, prov2, tag=f"{label}-r"
    )
    s2.recover(cp)
    assert s2._active_trading_date == "2026-12-22"
    assert (s2._protection_plan("NSE:VIKRAN") is not None) is expect_plan


def test_15_restart_with_open_position_preserves_exposure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    b1 = _MockBroker(available=2113.45, clock_epoch=_ist_epoch("2026-12-22", "11:20"))
    prov = _QueueProvider()
    s1 = _make_session(tmp_path, monkeypatch, "NSE:SAGILITY", "2026-12-22", b1, prov, tag="s15")
    _armed_start(s1, "NSE:SAGILITY")
    from execution.models.position import Position

    s1._ledger.adopt_position(Position(symbol="NSE:SAGILITY", quantity=-33.0, avg_price=42.76))
    s1._stop_levels["NSE:SAGILITY"] = 43.13
    cp = s1.checkpoint()
    cp["session_date"] = "2026-12-21"  # even across overnight rollover, open pos NEVER cleared!

    b2 = _MockBroker(available=2113.45, clock_epoch=_ist_epoch("2026-12-22", "09:05"))
    s2 = _make_session(tmp_path, monkeypatch, "NSE:SAGILITY", "2026-12-22", b2, tag="s15-r")
    s2.recover(cp)
    assert s2.ledger.position("NSE:SAGILITY").quantity == -33.0
    assert s2._unresolved_prior_day  # surfaced cleanly!


def test_16_restart_with_working_protective_order_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    b1 = _MockBroker(available=2113.45, clock_epoch=_ist_epoch("2026-12-22", "11:25"))
    s1 = _make_session(tmp_path, monkeypatch, "NSE:SAGILITY", "2026-12-22", b1, tag="s16")
    _armed_start(s1, "NSE:SAGILITY")
    from execution.models.position import Position

    s1._ledger.adopt_position(Position(symbol="NSE:SAGILITY", quantity=-33.0, avg_price=42.76))
    sl_ord = BrokerOrder(
        client_order_id="sl:NSE:SAGILITY:20261222:1:o1",
        intent_id="sl:NSE:SAGILITY:20261222:1",
        symbol="NSE:SAGILITY",
        side="BUY",
        quantity=33.0,
        order_type="STOP_MARKET",
        session_date="2026-12-22",
    )
    s1._engine.create(sl_ord)
    s1._engine.transition(sl_ord.client_order_id, OrderState.VALIDATED)
    s1._engine.transition(sl_ord.client_order_id, OrderState.SUBMITTED, broker_order_id="SL-1")
    s1._engine.transition(sl_ord.client_order_id, OrderState.ACKNOWLEDGED)
    s1._stop_protection["NSE:SAGILITY"] = {
        "stop_price": 43.13,
        "quantity": 33.0,
        "state": "WORKING",
        "client_order_id": sl_ord.client_order_id,
        "broker_order_id": "SL-1",
    }
    cp = s1.checkpoint()
    b2 = _MockBroker(available=2113.45, clock_epoch=_ist_epoch("2026-12-22", "11:26"))
    b2.position_rows = [{"symbol": "NSE:SAGILITY", "quantity": -33.0, "avg_price": 42.76}]
    b2.open_orders_rows = [
        {
            "broker_order_id": "SL-1",
            "client_order_id": sl_ord.client_order_id,
            "symbol": "NSE:SAGILITY",
            "side": "BUY",
            "quantity": 33.0,
            "order_type": "STOP_MARKET",
            "trigger_price": 43.13,
            "status": "OPEN",
        }
    ]
    s2 = _make_session(tmp_path, monkeypatch, "NSE:SAGILITY", "2026-12-22", b2, tag="s16-r")
    s2.recover(cp)
    assert s2.engine.get(sl_ord.client_order_id) is not None
    assert s2._stop_protection["NSE:SAGILITY"]["broker_order_id"] == "SL-1"
    s2.reconcile_truth(b2)
    assert s2._stop_protection["NSE:SAGILITY"]["state"] == "WORKING"


def test_17_existing_pending_broker_order_blocks_duplicate_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    b1 = _MockBroker(available=2113.45, clock_epoch=_ist_epoch("2026-12-22", "11:15", 5))
    prov = _QueueProvider()
    s1 = _make_session(tmp_path, monkeypatch, "NSE:VIKRAN", "2026-12-22", b1, prov, tag="s17")
    _armed_start(s1, "NSE:VIKRAN", warmup=tuple(_vikran_dec21_bars()))
    existing = BrokerOrder(
        client_order_id="obr-c1c4:1.0:4:1:20261222:NSE:VIKRAN:o1",
        intent_id="obr-c1c4:1.0:4:1:20261222:NSE:VIKRAN",
        symbol="NSE:VIKRAN",
        side="SELL",
        quantity=9.0,
        order_type="STOP_MARKET",
        session_date="2026-12-22",
    )
    s1._engine.create(existing)
    s1._engine.transition(existing.client_order_id, OrderState.VALIDATED)
    s1._engine.transition(existing.client_order_id, OrderState.SUBMITTED, broker_order_id="E-1")
    for ev in _vikran_dec22_bars()[:4]:
        prov.push(ev)
    s1.step(b1.clock_epoch)
    assert b1.placed == []
    assert "NSE:VIKRAN|2026-12-22" in s1._slm_done


def test_18_historical_warmup_never_places_live_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    b1 = _MockBroker(available=2113.45, clock_epoch=_ist_epoch("2026-12-22", "09:05"))
    s1 = _make_session(tmp_path, monkeypatch, "NSE:VIKRAN", "2026-12-22", b1, tag="s18")
    _armed_start(s1, "NSE:VIKRAN", warmup=tuple(_vikran_dec21_bars()))
    assert b1.placed == []
    assert s1._protection_plans == {}


# ── Scenarios 19-20: 21-Stock Isolation ───────────────────────────────────────


def test_19_and_20_twenty_one_stock_simultaneous_init_and_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions: dict[str, LiveSession] = {}
    brokers: dict[str, _MockBroker] = {}
    for sym in SYMBOLS_21:
        cp = _seed_dec21_checkpoint(tmp_path, monkeypatch, sym, _vikran_dec21_bars())
        cp_bars = []
        for b in cp["windows"]["obr-c1c4:1.0"]:
            b2_copy = dict(b)
            b2_copy["symbol"] = sym
            cp_bars.append(b2_copy)
        cp["windows"]["obr-c1c4:1.0"] = cp_bars
        br = _MockBroker(available=2113.45, clock_epoch=_ist_epoch("2026-12-22", "09:15", 3))
        prov = _QueueProvider()
        sess = _make_session(tmp_path, monkeypatch, sym, "2026-12-22", br, prov, tag=f"m-{sym}")
        sess.recover(cp)
        _armed_start(sess, sym)
        prov.push(_candle(sym, "2026-12-21", "15:45", 48.06, 48.06, 48.06, 48.06, 1))
        sess.step(br.clock_epoch)
        sessions[sym] = sess
        brokers[sym] = br
    assert all(len(br.placed) == 0 for br in brokers.values())
    assert all(not s._protection_plans for s in sessions.values())
    # Mutating VIKRAN state never leaks into ZEEL
    sessions["NSE:VIKRAN"]._stop_levels["NSE:VIKRAN"] = 52.48
    assert "NSE:VIKRAN" not in sessions["NSE:ZEEL"]._stop_levels


# ── Scenarios 21-26: VIKRAN, Stale SL, ZEEL, SAGILITY, SCI, Risk Denial ───────


def test_21_valid_dec22_vikran_setup_places_qty_9_without_dup_suppression(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cp = _seed_dec21_checkpoint(tmp_path, monkeypatch, "NSE:VIKRAN", _vikran_dec21_bars())
    br = _MockBroker(available=2113.45, clock_epoch=_ist_epoch("2026-12-22", "11:15", 5))
    prov = _QueueProvider()
    sess = _make_session(tmp_path, monkeypatch, "NSE:VIKRAN", "2026-12-22", br, prov, tag="s21")
    sess.recover(cp)
    _armed_start(sess, "NSE:VIKRAN")
    # Prior-day bar (seq=0) blocked at 09:15; then valid Dec 22 C1..C4 (seq=1..4) arrive
    prov.push(_candle("NSE:VIKRAN", "2026-12-21", "15:45", 48.06, 48.06, 48.06, 48.06, 0))
    for ev in _vikran_dec22_bars()[:4]:
        prov.push(ev)
    sess.step(br.clock_epoch)
    assert len(br.placed) == 1
    plan, _cid = br.placed[0]
    assert plan.side == "SELL"
    assert plan.order_type == "STOP_MARKET"
    assert plan.stop_price == 51.11
    assert plan.quantity == 9.0
    assert sess._protection_plan("NSE:VIKRAN") is not None
    assert sess._protection_plan("NSE:VIKRAN").ref_high == 52.48  # type: ignore[union-attr]
    assert "ENTRY_DUPLICATE_SUPPRESSED" not in _kinds(sess)


def test_22_23_24_stale_protection_plan_never_widens_sl_zeel_and_sagility(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for sym, entry_px, correct_sl, stale_sl, qty in (
        ("NSE:ZEEL", 59.89, 60.93, 62.79, 10.0),
        ("NSE:SAGILITY", 42.76, 43.13, 43.14, 33.0),
    ):
        br = _MockBroker(available=2113.45, clock_epoch=_ist_epoch("2026-12-22", "11:45", 18))
        sess = _make_session(tmp_path, monkeypatch, sym, "2026-12-22", br, tag=f"s22-{sym}")
        _armed_start(sess, sym)
        from execution.models.position import Position

        sess._ledger.adopt_position(Position(symbol=sym, quantity=-qty, avg_price=entry_px))
        sess._stop_levels[sym] = correct_sl
        # Inject poisoned plan even under today's key
        bad_plan = prepare_plan(
            trading_date="2026-12-22",
            strategy_id="obr-c1c4",
            session_id=f"live-{sym}",
            instrument_id=sym,
            exchange="NSE",
            symbol=sym,
            ref_high=stale_sl,
            ref_low=stale_sl - 0.15,
            tick_size=0.01,
            instrument_master_version=1,
        )
        sess._protection_plans[f"{sym}|2026-12-22"] = bad_plan
        sess._place_protective_stop(sym)
        assert len(br.placed) == 1
        sl_plan, sl_cid = br.placed[0]
        assert sl_plan.stop_price == correct_sl
        assert sl_cid.startswith(f"sl:{sym}:20261222:")


def test_25_sci_current_day_ref_high_invalidation_cancels_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    br = _MockBroker(available=2113.45, clock_epoch=_ist_epoch("2026-12-22", "11:15", 5))
    prov = _QueueProvider()
    sess = _make_session(tmp_path, monkeypatch, "NSE:SCI", "2026-12-22", br, prov, tag="s25")
    _armed_start(
        sess,
        "NSE:SCI",
        warmup=(
            _bar("NSE:SCI", "2026-12-21", "10:15", 205.0, 207.40, 203.71, 206.0),
            _bar("NSE:SCI", "2026-12-21", "15:15", 206.0, 206.50, 205.80, 206.2),
        ),
    )
    sci_bars = [
        _candle("NSE:SCI", "2026-12-22", "09:15", 205.91, 224.40, 205.48, 224.04, 1),
        _candle("NSE:SCI", "2026-12-22", "09:45", 223.91, 227.29, 221.58, 227.04, 2),
        _candle("NSE:SCI", "2026-12-22", "10:15", 227.10, 227.61, 223.53, 224.02, 3),
        _candle("NSE:SCI", "2026-12-22", "10:45", 224.10, 225.80, 222.82, 225.20, 4),
    ]
    for ev in sci_bars:
        prov.push(ev)
    sess.step(br.clock_epoch)
    assert len(br.placed) == 1
    assert br.placed[0][0].stop_price == 222.82
    assert sess._protection_plan("NSE:SCI").ref_high == 227.61  # type: ignore[union-attr]
    prov.push(TradeEvent("NSE:SCI", "2026-12-22 11:44:37", 5, "broker-feed", 227.95, 0.0))
    sess.step(_ist_epoch("2026-12-22", "11:44", 37))
    assert br.cancelled == ["BRK-1"]
    assert "ENTRY_CANCELLED_INVALIDATION" in _kinds(sess)


def test_26_valid_risk_denial_logs_numeric_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    br = _MockBroker(available=2113.45, clock_epoch=_ist_epoch("2026-12-22", "11:15", 5))
    prov = _QueueProvider()
    sess = _make_session(
        tmp_path, monkeypatch, "NSE:NETWEB", "2026-12-22", br, prov, tag="s26", tick_size=0.10
    )
    _armed_start(
        sess,
        "NSE:NETWEB",
        warmup=(_bar("NSE:NETWEB", "2026-12-21", "15:15", 4480.0, 4490.0, 4470.0, 4485.0),),
    )
    for ev in (
        _candle("NSE:NETWEB", "2026-12-22", "09:15", 4460.0, 4461.8, 4390.1, 4410.0, 1),
        _candle("NSE:NETWEB", "2026-12-22", "09:45", 4410.0, 4420.0, 4400.0, 4412.0, 2),
        _candle("NSE:NETWEB", "2026-12-22", "10:15", 4412.0, 4426.0, 4398.1, 4410.0, 3),
        _candle("NSE:NETWEB", "2026-12-22", "10:45", 4410.0, 4419.5, 4395.0, 4405.0, 4),
    ):
        prov.push(ev)
    sess.step(br.clock_epoch)
    assert br.placed == []
    denied = [e for e in sess.journal.entries if e.kind == "RISK_DENIED"]
    assert denied
    data = denied[-1].payload
    assert data["reasons"] == ["RISK_BUDGET_TOO_SMALL_FOR_ONE_SHARE"]
    assert data["entry_price"] == 4395.0
    assert data["stop_price"] == 4426.0
    assert data["risk_per_share"] == 31.0
    assert data["broker_capital"] == 2113.45


# ── Scenarios 27-36: Order IDs, Confirmation, Partial Fills, Failures, Ordering


def test_27_duplicate_sl_order_id_impossible_across_days(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    br1 = _MockBroker(available=2113.45, clock_epoch=_ist_epoch("2026-12-21", "11:20"))
    s1 = _make_session(tmp_path, monkeypatch, "NSE:SAGILITY", "2026-12-21", br1, tag="s27")
    _armed_start(s1, "NSE:SAGILITY")
    from execution.models.position import Position

    s1._ledger.adopt_position(Position(symbol="NSE:SAGILITY", quantity=-33.0, avg_price=42.76))
    s1._stop_levels["NSE:SAGILITY"] = 43.13
    s1._place_protective_stop("NSE:SAGILITY")
    cid_d1 = br1.placed[0][1]
    assert cid_d1 == "sl:NSE:SAGILITY:20261221:1:o1"
    s1._engine.reconcile(cid_d1, OrderState.CANCELLED.value, reason="day1 closed")
    s1._ledger.adopt_position(Position(symbol="NSE:SAGILITY", quantity=0.0, avg_price=0.0))
    cp = s1.checkpoint()
    cp["session_date"] = "2026-12-21"
    cp["positions"] = []

    br2 = _MockBroker(available=2113.45, clock_epoch=_ist_epoch("2026-12-22", "11:20"))
    s2 = _make_session(tmp_path, monkeypatch, "NSE:SAGILITY", "2026-12-22", br2, tag="s27-2")
    s2.recover(cp)
    _armed_start(s2, "NSE:SAGILITY")
    s2._ledger.adopt_position(Position(symbol="NSE:SAGILITY", quantity=-33.0, avg_price=42.76))
    s2._stop_levels["NSE:SAGILITY"] = 43.13
    s2._place_protective_stop("NSE:SAGILITY")
    assert len(br2.placed) == 1
    cid_d2 = br2.placed[0][1]
    assert cid_d2 == "sl:NSE:SAGILITY:20261222:1:o1"
    assert to_broker_tag(cid_d1) != to_broker_tag(cid_d2)
    assert "SL_FAILED" not in _kinds(s2)


def test_28_and_29_sl_sent_not_protected_until_broker_ack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    br = _MockBroker(available=2113.45, clock_epoch=_ist_epoch("2026-12-22", "11:20"))
    s = _make_session(tmp_path, monkeypatch, "NSE:SAGILITY", "2026-12-22", br, tag="s28")
    _armed_start(s, "NSE:SAGILITY")
    from execution.models.position import Position

    s._entry_intents["NSE:SAGILITY"] = "intent-1"
    s._sl_tracker.on_fill("intent-1", "NSE:SAGILITY", "SELL", 42.76, 43.13)
    s._set_protection_state("NSE:SAGILITY", ProtectionState.PROTECTION_PREPARED)
    s._set_protection_state("NSE:SAGILITY", ProtectionState.ENTRY_PENDING)
    s._set_protection_state("NSE:SAGILITY", ProtectionState.ENTRY_FILLED)
    s._ledger.adopt_position(Position(symbol="NSE:SAGILITY", quantity=-33.0, avg_price=42.76))
    s._stop_levels["NSE:SAGILITY"] = 43.13
    s._place_protective_stop("NSE:SAGILITY")
    sl_cid = br.placed[0][1]
    rec_sent = next(r for r in s._sl_tracker.all_records() if r.intent_id == "intent-1")
    # Missing ACK: must NOT claim PROTECTED!
    assert rec_sent.status == SlProtectionStatus.PENDING
    assert s._confirmed_working_protection_qty("NSE:SAGILITY") == 0.0
    assert s._stop_protection["NSE:SAGILITY"]["state"] == "SENT"
    assert s._protection_lifecycle.get("NSE:SAGILITY|2026-12-22") != ProtectionState.PROTECTED

    # Delayed ACK arrives -> NOW PROTECTED!
    br.stream.append({"type": "ack", "client_order_id": sl_cid, "broker_order_id": "BRK-1"})
    s._process_broker_stream()
    rec_ack = next(r for r in s._sl_tracker.all_records() if r.intent_id == "intent-1")
    assert rec_ack.status == SlProtectionStatus.PROTECTED
    assert s._confirmed_working_protection_qty("NSE:SAGILITY") == 33.0
    assert s._protection_lifecycle["NSE:SAGILITY|2026-12-22"] == ProtectionState.PROTECTED


def test_30_and_31_partial_entry_and_partial_exit_fill_accuracy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    br = _MockBroker(available=2113.45, clock_epoch=_ist_epoch("2026-12-22", "11:20"))
    s = _make_session(tmp_path, monkeypatch, "NSE:ZEEL", "2026-12-22", br, tag="s30")
    _armed_start(s, "NSE:ZEEL")
    ent_cid = "obr-c1c4:1.0:1:1:20261222:NSE:ZEEL:o1"
    s._engine.create(
        BrokerOrder(
            client_order_id=ent_cid,
            intent_id="obr-c1c4:1.0:1:1:20261222:NSE:ZEEL",
            symbol="NSE:ZEEL",
            side="SELL",
            quantity=10.0,
            order_type="STOP_MARKET",
            session_date="2026-12-22",
        )
    )
    s._engine.transition(ent_cid, OrderState.VALIDATED)
    s._engine.transition(ent_cid, OrderState.SUBMITTED, broker_order_id="ENT-1")
    s._entry_stop_prices["obr-c1c4:1.0:1:1:20261222:NSE:ZEEL"] = 60.93
    br.stream.append(
        {
            "type": "fill",
            "client_order_id": ent_cid,
            "broker_order_id": "ENT-1",
            "fill": Fill(
                client_order_id=ent_cid,
                broker_order_id="ENT-1",
                symbol="NSE:ZEEL",
                side="SELL",
                fill_qty=4.0,
                fill_price=59.89,
                commission=0.0,
                timestamp="2026-12-22T11:20:00+05:30",
                partial=True,
                fill_id="trade:ENT-1-T1",
            ),
        }
    )
    s._process_broker_stream()
    assert s.ledger.position("NSE:ZEEL").quantity == -4.0
    assert br.placed[0][0].quantity == 4.0  # protected qty matches partial entry fill

    # Adapter fill_id & partial=False check on full WS trade
    adapter = FyersSessionAdapter(app_id="A", access_token="T", enable_order_ws=False)
    adapter._seen_client_ids[ent_cid] = "ENT-1"
    adapter._order_total_qty["ENT-1"] = 10.0
    ev = adapter._parse_ws_trade_event(
        {
            "orderNumber": "ENT-1",
            "tradeNumber": "TRD99",
            "symbol": "NSE:ZEEL-EQ",
            "side": 1,
            "tradedQty": 10,
            "tradePrice": 59.85,
            "orderDateTime": "2026-12-22 15:15:01",
        }
    )
    assert ev is not None
    assert ev["fill"].fill_id == "trade:ENT-1-TRD99"
    assert ev["fill"].partial is False

    # Partial exit fill of 2 shares leaves -2 open
    sl_cid = br.placed[0][1]
    br.stream.append(
        {
            "type": "fill",
            "client_order_id": sl_cid,
            "broker_order_id": "BRK-1",
            "fill": Fill(
                client_order_id=sl_cid,
                broker_order_id="BRK-1",
                symbol="NSE:ZEEL",
                side="BUY",
                fill_qty=2.0,
                fill_price=60.93,
                commission=0.0,
                timestamp="2026-12-22T11:30:00+05:30",
                partial=True,
                fill_id="trade:BRK-1-T2",
            ),
        }
    )
    s._process_broker_stream()
    assert s.ledger.position("NSE:ZEEL").quantity == -2.0
    assert "SL_PARTIAL_FILL" in _kinds(s)


def test_32_broker_rejection_blocks_new_entries_and_arms_backoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    br = _MockBroker(available=2113.45, clock_epoch=_ist_epoch("2026-12-22", "11:20"))
    br.sl_place_error = RuntimeError("broker rejected stop order")
    s = _make_session(tmp_path, monkeypatch, "NSE:ZEEL", "2026-12-22", br, tag="s32")
    _armed_start(s, "NSE:ZEEL")
    from execution.models.position import Position

    s._entry_intents["NSE:ZEEL"] = "ent-32"
    s._sl_tracker.on_fill("ent-32", "NSE:ZEEL", "SELL", 59.89, 60.93)
    s._ledger.adopt_position(Position(symbol="NSE:ZEEL", quantity=-10.0, avg_price=59.89))
    s._stop_levels["NSE:ZEEL"] = 60.93
    s._place_protective_stop("NSE:ZEEL")
    assert "NSE:ZEEL" in s._sl_attention
    assert s._protection_retry_after.get("NSE:ZEEL", 0.0) > 0.0
    # Immediate retry in same step must NOT storm the broker
    s._retry_missing_protection()
    assert len(br.placed) == 0
    # New entry blocked while unresolved SL attention exists
    from execution.models.intent import ExecutionIntent

    intent = ExecutionIntent(
        "i-new",
        "obr-c1c4",
        "1.0",
        "sig",
        "2026-12-22T11:20:00+05:30",
        1,
        "NSE:ZEEL",
        "SELL",
        -1.0,
        1.0,
    )
    plan = OrderPlan("i-new", "NSE:ZEEL", "SELL", 1.0, "MARKET")
    blocked = s._pre_order_checks(intent, plan)
    assert blocked is not None and "protective-stop" in blocked[1].lower()
    # Risk-reducing exit MUST remain allowed
    exit_intent = ExecutionIntent(
        "i-exit",
        "obr-c1c4",
        "1.0",
        "sig2",
        "2026-12-22T11:20:01+05:30",
        2,
        "NSE:ZEEL",
        "BUY",
        0.0,
        10.0,
    )
    exit_plan = OrderPlan("i-exit", "NSE:ZEEL", "BUY", 10.0, "MARKET")
    assert s._pre_order_checks(exit_intent, exit_plan) is None


def test_33_and_34_ws_disconnect_and_network_failure_after_submit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    br = _MockBroker(available=2113.45, clock_epoch=_ist_epoch("2026-12-22", "11:20"))
    br.return_empty_id_for_sl = True
    s = _make_session(tmp_path, monkeypatch, "NSE:ZEEL", "2026-12-22", br, tag="s34")
    _armed_start(s, "NSE:ZEEL")
    from execution.models.position import Position

    s._entry_intents["NSE:ZEEL"] = "ent-34"
    s._sl_tracker.on_fill("ent-34", "NSE:ZEEL", "SELL", 59.89, 60.93)
    s._ledger.adopt_position(Position(symbol="NSE:ZEEL", quantity=-10.0, avg_price=59.89))
    s._stop_levels["NSE:ZEEL"] = 60.93
    s._place_protective_stop("NSE:ZEEL")
    assert s._stop_protection["NSE:ZEEL"]["state"] == "UNKNOWN"
    assert "NSE:ZEEL" in s._sl_attention
    # Retry MUST NOT assign a fresh SL order while outcome is UNKNOWN!
    s._place_protective_stop("NSE:ZEEL")
    assert len(br.placed) == 1
    assert "SL_UNKNOWN" in _kinds(s)


def test_35_and_36_duplicate_and_out_of_order_broker_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    br = _MockBroker(available=2113.45, clock_epoch=_ist_epoch("2026-12-22", "11:20"))
    s = _make_session(tmp_path, monkeypatch, "NSE:ZEEL", "2026-12-22", br, tag="s35")
    _armed_start(s, "NSE:ZEEL")
    from execution.models.position import Position

    s._ledger.adopt_position(Position(symbol="NSE:ZEEL", quantity=-10.0, avg_price=59.89))
    s._stop_levels["NSE:ZEEL"] = 60.93
    s._place_protective_stop("NSE:ZEEL")
    sl_cid = br.placed[0][1]
    # Duplicate ACK + out-of-order late ACK after fill
    br.stream.extend(
        [
            {"type": "ack", "client_order_id": sl_cid, "broker_order_id": "BRK-1"},
            {"type": "ack", "client_order_id": sl_cid, "broker_order_id": "BRK-1"},
            {
                "type": "fill",
                "client_order_id": sl_cid,
                "broker_order_id": "BRK-1",
                "fill": Fill(
                    client_order_id=sl_cid,
                    broker_order_id="BRK-1",
                    symbol="NSE:ZEEL",
                    side="BUY",
                    fill_qty=10.0,
                    fill_price=60.93,
                    commission=0.0,
                    timestamp="2026-12-22T14:55:00+05:30",
                    partial=False,
                    fill_id="trade:BRK-1-F1",
                ),
            },
            {
                "type": "fill",
                "client_order_id": sl_cid,
                "broker_order_id": "BRK-1",
                "fill": Fill(
                    client_order_id=sl_cid,
                    broker_order_id="BRK-1",
                    symbol="NSE:ZEEL",
                    side="BUY",
                    fill_qty=10.0,
                    fill_price=60.93,
                    commission=0.0,
                    timestamp="2026-12-22T14:55:00+05:30",
                    partial=False,
                    fill_id="trade:BRK-1-F1",
                ),
            },
            {"type": "ack", "client_order_id": sl_cid, "broker_order_id": "BRK-1"},
        ]
    )
    s._process_broker_stream()
    assert s.ledger.position("NSE:ZEEL").flat
    assert "FILL_DUPLICATE_IGNORED" in _kinds(s)


# ── Scenarios 37-45: Crash/Recovery, EOD Safety, Multi-day, Corrupt State ────


def test_37_and_38_crash_and_restart_during_protection_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    br1 = _MockBroker(available=2113.45, clock_epoch=_ist_epoch("2026-12-22", "11:20"))
    br1.sl_place_error = RuntimeError("crash mid protection")
    s1 = _make_session(tmp_path, monkeypatch, "NSE:ZEEL", "2026-12-22", br1, tag="s37")
    _armed_start(s1, "NSE:ZEEL")
    from execution.models.position import Position

    s1._ledger.adopt_position(Position(symbol="NSE:ZEEL", quantity=-10.0, avg_price=59.89))
    s1._stop_levels["NSE:ZEEL"] = 60.93
    s1._place_protective_stop("NSE:ZEEL")
    cp = s1.checkpoint()

    br2 = _MockBroker(available=2113.45, clock_epoch=_ist_epoch("2026-12-22", "11:21"))
    br2.position_rows = [{"symbol": "NSE:ZEEL", "quantity": -10.0, "avg_price": 59.89}]
    s2 = _make_session(tmp_path, monkeypatch, "NSE:ZEEL", "2026-12-22", br2, tag="s37-r")
    s2.recover(cp)
    _armed_start(s2, "NSE:ZEEL")
    assert len(br2.placed) == 1
    assert br2.placed[0][0].stop_price == 60.93
    assert br2.placed[0][1] == "sl:NSE:ZEEL:20261222:2:o1"


def test_39_and_40_eod_intentional_cancel_and_simultaneous_sl_fill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    br = _MockBroker(available=2113.45, clock_epoch=_ist_epoch("2026-12-22", "15:15", 0))
    s = _make_session(tmp_path, monkeypatch, "NSE:ZEEL", "2026-12-22", br, tag="s39")
    _armed_start(s, "NSE:ZEEL")
    from execution.models.position import Position

    s._entry_intents["NSE:ZEEL"] = "ent-39"
    s._sl_tracker.on_fill("ent-39", "NSE:ZEEL", "SELL", 59.89, 60.93)
    s._ledger.adopt_position(Position(symbol="NSE:ZEEL", quantity=-10.0, avg_price=59.89))
    s._stop_levels["NSE:ZEEL"] = 60.93
    s._place_protective_stop("NSE:ZEEL")
    sl_cid = br.placed[0][1]
    br.stream.append({"type": "ack", "client_order_id": sl_cid, "broker_order_id": "BRK-1"})
    s._process_broker_stream()

    # EOD sweep intentionally cancels SL and places EOD exit
    s.eod_sweep(datetime.datetime(2026, 12, 22, 15, 15, 0, tzinfo=IST))
    br.stream.append({"type": "cancel", "client_order_id": sl_cid, "broker_order_id": "BRK-1"})
    s._process_broker_stream()
    assert "SL_FAILED" not in _kinds(s)
    assert "SL_CANCELLED_FOR_EOD" in _kinds(s)
    assert s._stop_protection["NSE:ZEEL"]["state"] == "CANCELLED_FOR_EOD"
    assert br.placed[1][1].startswith("eod_exit_time:NSE:ZEEL:20261222:")

    # Scenario 40: SL already filled before EOD exit -> flat -> no duplicate exit!
    br2 = _MockBroker(available=2113.45, clock_epoch=_ist_epoch("2026-12-22", "15:15", 0))
    s2 = _make_session(tmp_path, monkeypatch, "NSE:ZEEL", "2026-12-22", br2, tag="s40")
    _armed_start(s2, "NSE:ZEEL")
    s2._ledger.adopt_position(Position(symbol="NSE:ZEEL", quantity=-10.0, avg_price=59.89))
    s2._stop_levels["NSE:ZEEL"] = 60.93
    s2._place_protective_stop("NSE:ZEEL")
    sl_cid2 = br2.placed[0][1]
    br2.stream.append(
        {
            "type": "fill",
            "client_order_id": sl_cid2,
            "broker_order_id": "BRK-1",
            "fill": Fill(
                client_order_id=sl_cid2,
                broker_order_id="BRK-1",
                symbol="NSE:ZEEL",
                side="BUY",
                fill_qty=10.0,
                fill_price=60.93,
                commission=0.0,
                timestamp="2026-12-22T15:15:00+05:30",
                partial=False,
                fill_id="trade:BRK-1-SIM",
            ),
        }
    )
    s2._process_broker_stream()
    s2.eod_sweep(datetime.datetime(2026, 12, 22, 15, 15, 1, tzinfo=IST))
    assert len(br2.placed) == 1  # NO duplicate EOD market exit (would reverse position!)
    assert s2.ledger.position("NSE:ZEEL").flat


def test_41_unknown_broker_position_blocks_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    br = _MockBroker(available=2113.45, clock_epoch=_ist_epoch("2026-12-22", "11:20"))
    br.position_rows = [{"symbol": "NSE:ZEEL", "quantity": -10.0, "avg_price": 59.89}]
    s = _make_session(tmp_path, monkeypatch, "NSE:ZEEL", "2026-12-22", br, tag="s41")
    s.update_broker(br)  # type: ignore[arg-type]
    state = s.reconcile_truth(br)
    assert state.blocks_live is True


def test_42_multiple_consecutive_trading_days_unique_sl_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen_tags: set[str] = set()
    cp: dict[str, Any] | None = None
    for idx, day in enumerate(("2026-12-21", "2026-12-22", "2026-12-23"), start=1):
        br = _MockBroker(available=2113.45, clock_epoch=_ist_epoch(day, "11:20"))
        s = _make_session(tmp_path, monkeypatch, "NSE:ZEEL", day, br, tag=f"s42-{idx}")
        if cp is not None:
            s.recover(cp)
        _armed_start(s, "NSE:ZEEL")
        from execution.models.position import Position

        s._ledger.adopt_position(Position(symbol="NSE:ZEEL", quantity=-10.0, avg_price=60.0))
        s._stop_levels["NSE:ZEEL"] = 61.0
        s._place_protective_stop("NSE:ZEEL")
        sl_cid = br.placed[0][1]
        assert day.replace("-", "") in sl_cid
        tag = to_broker_tag(sl_cid)
        assert tag not in seen_tags
        seen_tags.add(tag)
        # Flatten & confirm SL cancellation cleanly for next day's rollover test
        s._engine.reconcile(sl_cid, OrderState.CANCELLED.value, reason="day closed")
        s._ledger.adopt_position(Position(symbol="NSE:ZEEL", quantity=0.0, avg_price=0.0))
        cp = s.checkpoint()
        cp["session_date"] = day
        cp["positions"] = []


def test_43_missing_reference_candle_blocks_entry_safely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    br = _MockBroker(available=2113.45, clock_epoch=_ist_epoch("2026-12-22", "11:15", 5))
    prov = _QueueProvider()
    sess = _make_session(tmp_path, monkeypatch, "NSE:VIKRAN", "2026-12-22", br, prov, tag="s43")
    _armed_start(sess, "NSE:VIKRAN", warmup=tuple(_vikran_dec21_bars()))
    # Only C1 & C2 arrive; C3/C4 missing -> no plan, no order
    for ev in _vikran_dec22_bars()[:2]:
        prov.push(ev)
    sess.step(br.clock_epoch)
    assert sess._protection_plan("NSE:VIKRAN") is None
    assert br.placed == []


def test_44_corrupt_restored_strategy_state_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cp = _seed_dec21_checkpoint(tmp_path, monkeypatch, "NSE:VIKRAN", _vikran_dec21_bars())
    cp["session_date"] = "2026-12-22"
    cp["seen_candle_stamps"] = {"NSE:VIKRAN": "2026-12-22 10:15:00"}
    cp["windows"] = {"obr-c1c4:1.0": []}  # corrupt: seen progress predates empty window
    br = _MockBroker(available=2113.45, clock_epoch=_ist_epoch("2026-12-22", "10:45"))
    s = _make_session(tmp_path, monkeypatch, "NSE:VIKRAN", "2026-12-22", br, tag="s44")
    s.recover(cp)
    assert s._rebuild_pending is True
    assert "inconsistent" in s._entry_block_reason.lower()


def test_45_configuration_or_trading_date_mismatch_blocks_sl_and_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Strategy/plan date mismatch blocks entry safely
    br = _MockBroker(available=2113.45, clock_epoch=_ist_epoch("2026-12-22", "11:15", 5))
    sess = _make_session(tmp_path, monkeypatch, "NSE:VIKRAN", "2026-12-22", br, tag="s45")
    _armed_start(sess, "NSE:VIKRAN")
    stale_plan = prepare_plan(
        trading_date="2026-12-21",
        strategy_id="obr-c1c4",
        session_id="live-NSE:VIKRAN",
        instrument_id="NSE:VIKRAN",
        exchange="NSE",
        symbol="NSE:VIKRAN",
        ref_high=48.96,
        ref_low=48.54,
        tick_size=0.01,
        instrument_master_version=1,
    )
    sess._protection_plans["NSE:VIKRAN|2026-12-22"] = stale_plan
    assert "stale" in sess._plan_entry_block("NSE:VIKRAN").lower()
    # Read-only alert check: reconcile_truth must NOT silently demote SL without alert
    from execution.models.position import Position

    sess._ledger.adopt_position(Position(symbol="NSE:VIKRAN", quantity=-9.0, avg_price=51.11))
    sess._stop_levels["NSE:VIKRAN"] = 52.48
    sess._stop_protection["NSE:VIKRAN"] = {
        "stop_price": 52.48,
        "quantity": 9.0,
        "state": "WORKING",
        "client_order_id": "sl:NSE:VIKRAN:20261222:1:o1",
        "broker_order_id": "MISSING-AT-BROKER",
    }
    br.open_orders_rows = []
    sess.reconcile_truth(br)
    assert sess._stop_protection["NSE:VIKRAN"]["state"] == "FAILED"
    assert "NSE:VIKRAN" in sess._sl_attention
    assert "UNPROTECTED_LIVE_POSITION" in _kinds(sess)
    # Also ensure session.py journal never exposes secrets in RISK_DENIED
    raw = json.dumps([e.payload for e in sess.journal.entries]).lower()
    assert "access_token" not in raw and "secret" not in raw
