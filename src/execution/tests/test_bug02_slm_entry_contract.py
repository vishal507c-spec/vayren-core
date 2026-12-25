"""BUG-02 regression tests: enforce original v5.3.0 SELL SL-M entry contract for OBR C1C4.

Covers all 12 required scenarios using isolated mocked broker/provider/engine:
1. Normal valid breakdown -> SELL STOP_MARKET (SL-M)
2. Stale price -> Entry blocked (ENTRY_BLOCKED_STALE_LTP)
3. Stale price followed by candle close -> NO LIMIT / MARKET fallback
4. Break Low already crossed -> No late entry
5. Price returns from below -> No LIMIT entry
6. Reference High touched -> Pending entry cancelled
7. Adaptive confidence REDUCED -> SL-M only (never LIMIT) if otherwise valid
8. Broker rejects SL-M -> No automatic conversion
9. Duplicate signal -> No duplicate order
10. Entry filled -> Correct protective SL (BUY STOP_MARKET at refHigh)
11. Replay Dec 24 SAGILITY incident (11:15 stale -> 11:45 stale -> 12:15 close -> 12:40)
12. Non-OBR strategy remains unaffected (can still use LIMIT under REDUCED posture)
"""

from __future__ import annotations

import datetime
import time
from typing import Any

from broker.market_state import SymbolMarketState
from execution.events import CandleEvent
from execution.models.contract import StrategyRuntimeContract
from execution.models.intent import StrategySignal
from execution.models.order import Fill, OrderPlan
from execution.modes import ExecutionMode, LiveArm
from execution.runtime.lifecycle import LifecycleState
from execution.runtime.session import LiveSession, SessionConfig
from execution.runtime.strategy_runtime import StrategyContext
from risk import RiskPolicy
from strategy import StrategyParameters
from strategy.models.signal import Signal, SignalKind
from strategy.obr_c1c4_engine import Strategy as RealObrStrategy

IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
SYM = "NSE:SAGILITY"


def _day() -> datetime.date:
    # Pin to Thursday 2026-12-24 (the reference incident trading session),
    # avoiding weekend/holiday dependence when tests run on Dec 25 (Christmas).
    return datetime.date(2026, 12, 24)


def _dt(hour: int, minute: int) -> datetime.datetime:
    return datetime.datetime.combine(_day(), datetime.time(hour, minute), tzinfo=IST)


class _Broker:
    name = "mock-fyers"

    def __init__(self, *, reject_slm: bool = False) -> None:
        self.placed: list[OrderPlan] = []
        self.cancelled: list[str] = []
        self._events: list[dict[str, Any]] = []
        self._seq = 0
        self.reject_slm = reject_slm

    @property
    def capabilities(self) -> tuple[str, ...]:
        return ("orders.market", "orders.limit", "orders.stop", "account.funds")

    def connect(self) -> None: ...
    def disconnect(self) -> None: ...
    def health(self) -> tuple[bool, str]:
        return True, "ok"

    def order_stream_health(self) -> tuple[bool, str]:
        return True, "ok"

    def account(self) -> dict[str, Any]:
        return {"account_id": "ACC1", "mode": "LIVE"}

    def funds(self) -> dict[str, Any]:
        return {"available": 200_000.0, "used": 0.0, "total": 200_000.0}

    def positions(self) -> list[dict[str, Any]]:
        return []

    def open_orders(self) -> list[dict[str, Any]]:
        return []

    def place_order(self, plan: OrderPlan, client_order_id: str) -> str:
        self.placed.append(plan)
        if self.reject_slm and plan.order_type == "STOP_MARKET":
            raise RuntimeError("venue rejected SL-M order")
        self._seq += 1
        oid = f"FY-{self._seq:04d}"
        self._events.append(
            {"type": "ack", "client_order_id": client_order_id, "broker_order_id": oid}
        )
        return oid

    def cancel_order(self, broker_order_id: str) -> bool:
        self.cancelled.append(broker_order_id)
        return True

    def modify_order(self, _bid: str, _qty: float | None, _px: float | None) -> bool:
        return True

    def stream_events(self) -> tuple[dict[str, Any], ...]:
        out = tuple(self._events)
        self._events.clear()
        return out

    def on_market_price(self, _sym: str, _px: float, _ts: str) -> None: ...
    def reference_spread(self, _sym: str) -> float | None:
        return None

    def now_epoch(self) -> float:
        return _dt(11, 15).timestamp()


class _StateProvider:
    capabilities = ("candles",)

    def __init__(self) -> None:
        self._q: list[CandleEvent] = []
        self.state: SymbolMarketState | None = None
        self.overflow_dropped = 0
        self.last_overflow_mono: float | None = None
        self.consumer_dropped = 0
        self.last_drop_mono: float | None = None

    def open(self, _symbols: tuple[str, ...], _tf: str) -> None: ...
    def feed(self, ev: CandleEvent) -> None:
        self._q.append(ev)

    def poll(self) -> tuple[CandleEvent, ...]:
        out = tuple(self._q)
        self._q.clear()
        return out

    def market_snapshot(self, _sym: str) -> SymbolMarketState | None:
        return self.state


def _fresh_state(price: float, dt: datetime.datetime, *, age_s: float = 0.0) -> SymbolMarketState:
    return SymbolMarketState(
        symbol=f"{SYM}-EQ",
        price=price,
        tick_size=0.05,
        exchange_ts=dt.timestamp() - min(age_s, 30.0),
        last_trade_ts=dt.isoformat(),
        recv_mono=time.monotonic() - age_s,
        generation=1,
        update_seq=1,
        valid=True,
        feed_healthy=True,
    )


def _build_session(
    logic: Any,
    strategy_id: str = "OBR C1C4",
    *,
    reject_slm: bool = False,
    tick: float = 0.05,
) -> tuple[_Broker, _StateProvider, LiveSession]:
    broker = _Broker(reject_slm=reject_slm)
    provider = _StateProvider()
    session = LiveSession(
        SessionConfig(mode=ExecutionMode.LIVE, journal_path=None, memory_path=None),
        provider,  # type: ignore[arg-type]
        RiskPolicy(),
        request_id="bug02-test",
        tick_size_for=lambda _s: tick,
    )
    session._mode = ExecutionMode.LIVE
    session._armed = LiveArm.ARMED
    session._broker = broker  # type: ignore[assignment]
    session._subscribed_symbols = (SYM,)
    session._active_trading_date = _day().isoformat()
    for st in (
        LifecycleState.VALIDATING,
        LifecycleState.WARMING_UP,
        LifecycleState.READY,
        LifecycleState.RUNNING,
    ):
        session._lifecycle.transition(st, reason="test")
    ctx = StrategyContext(
        strategy_id=strategy_id,
        strategy_version="1",
        logic=logic,
        params=StrategyParameters({}),
        contract=StrategyRuntimeContract(
            strategy_id=strategy_id, strategy_version="1", instruments=(SYM,)
        ),
    )
    for st in (
        LifecycleState.VALIDATING,
        LifecycleState.WARMING_UP,
        LifecycleState.READY,
        LifecycleState.RUNNING,
    ):
        ctx.lifecycle.transition(st, reason="test")
    session._contexts[f"{strategy_id}:1"] = ctx
    return broker, provider, session


def _candle(
    seq: int,
    day: datetime.date,
    hour: int,
    minute: int,
    o: float,
    h: float,
    lo: float,
    c: float,
) -> CandleEvent:
    ts = datetime.datetime.combine(day, datetime.time(hour, minute), tzinfo=IST)
    return CandleEvent(
        symbol=SYM,
        timestamp=ts.isoformat(),
        seq=seq,
        source="test",
        open=o,
        high=h,
        low=lo,
        close=c,
        volume=1000,
        timeframe="30m",
        is_closed=True,
    )


def _feed_setup_bars(
    provider: _StateProvider, session: LiveSession, *, break_low: float = 41.50
) -> None:
    d = _day()
    prev_d = d - datetime.timedelta(days=1)
    while prev_d.weekday() >= 5:
        prev_d -= datetime.timedelta(days=1)
    # Seed prevDayClose via engine directly (avoid LIVE wrong-session skip on prev day).
    ctx = next(iter(session._contexts.values()))
    eng = getattr(ctx.logic, "engine")  # noqa: B009
    eng.lastBarClose = 42.50
    session._ensure_trading_day(d.isoformat())

    # C1 (09:15): range 1.00 / 42.50 = 2.35% >= 0.35%
    c1 = _candle(1, d, 9, 15, 42.50, 43.00, 42.00, 42.40)
    # C2 (09:45)
    c2 = _candle(2, d, 9, 45, 42.40, 42.60, 42.10, 42.30)
    # C3 REF (10:15): refHigh=42.80, refLow=42.00
    c3 = _candle(3, d, 10, 15, 42.30, 42.80, 42.00, 42.20)
    # C4 break candle (10:45): range 1.20 / 42.50 = 2.82% >= 0.45%, breaks below 42.00
    c4 = _candle(4, d, 10, 45, 42.20, 42.70, break_low, 41.90)
    for bar in (c1, c2, c3):
        provider.feed(bar)
        session.step(datetime.datetime.fromisoformat(bar.timestamp).timestamp())
    provider.feed(c4)


def _kinds(session: LiveSession) -> list[str]:
    return [e.kind for e in session.journal.entries]


def test_sagility_dec24_replay_no_limit_fallback_after_stale_ltp(monkeypatch: Any) -> None:
    """Replay Dec 24 SAGILITY: 11:15 stale -> 11:45 stale -> 12:15 bar-close signal.
    MUST place zero LIMIT/MARKET orders and suppress the bar-close fallback."""
    monkeypatch.setattr("execution.runtime.session.ist_session_date", lambda: "2026-12-24")
    logic = RealObrStrategy()
    logic.SUPPORTS_LIVE = True  # type: ignore[attr-defined]
    broker, provider, session = _build_session(logic)
    d = _day()
    # Stale LTP frozen since 10:02:42 (4337.5s old at 11:15)
    provider.state = _fresh_state(42.50, _dt(11, 15), age_s=4337.5)
    _feed_setup_bars(provider, session, break_low=41.50)
    session.step(_dt(11, 15).timestamp())
    assert broker.placed == []
    assert "ENTRY_BLOCKED_STALE_LTP" in _kinds(session)

    # 11:45 still stale
    provider.state = _fresh_state(42.50, _dt(11, 45), age_s=6137.2)
    provider.feed(_candle(5, d, 11, 15, 41.90, 42.10, 41.20, 41.60))
    session.step(_dt(11, 45).timestamp())
    assert broker.placed == []
    assert "ENTRY_OBR_BAR_CLOSE_SUPPRESSED" in _kinds(session)

    # 12:15 price recovers above trigger, bar closes below break low previously
    provider.state = _fresh_state(41.80, _dt(12, 15), age_s=0.5)
    provider.feed(_candle(6, d, 11, 45, 41.60, 41.95, 41.30, 41.75))
    session.step(_dt(12, 15).timestamp())
    assert broker.placed == []
    assert all(p.order_type != "LIMIT" for p in broker.placed)
    assert all(p.order_type != "MARKET" for p in broker.placed)


def test_normal_valid_breakdown_places_sell_slm_even_when_reduced(monkeypatch: Any) -> None:
    """Adaptive confidence REDUCED (blind session baseline) must STILL place
    SELL STOP_MARKET — never LIMIT — with valid protective SL on fill."""
    monkeypatch.setattr("execution.runtime.session.ist_session_date", lambda: "2026-12-24")
    logic = RealObrStrategy()
    logic.SUPPORTS_LIVE = True  # type: ignore[attr-defined]
    broker, provider, session = _build_session(logic)
    provider.state = _fresh_state(41.90, _dt(11, 15), age_s=0.5)
    _feed_setup_bars(provider, session, break_low=41.50)
    session.step(_dt(11, 15).timestamp())

    assert len(broker.placed) == 1
    plan = broker.placed[0]
    assert plan.side == "SELL"
    assert plan.order_type == "STOP_MARKET"
    assert plan.stop_price == 41.50
    assert plan.limit_price is None

    # Entry fill triggers protective BUY STOP_MARKET at refHigh (42.80)
    tracked = session.engine.open_orders()[0]
    broker._events.append(
        {
            "type": "fill",
            "client_order_id": tracked.client_order_id,
            "fill": Fill(
                client_order_id=tracked.client_order_id,
                broker_order_id=tracked.broker_order_id,
                symbol=SYM,
                side="SELL",
                fill_qty=plan.quantity,
                fill_price=41.50,
                commission=0.0,
                timestamp=_dt(11, 20).isoformat(),
            ),
        }
    )
    session._process_broker_stream()
    assert len(broker.placed) == 2
    sl = broker.placed[1]
    assert sl.side == "BUY"
    assert sl.order_type == "STOP_MARKET"
    assert sl.stop_price == 42.80
    assert sl.quantity == plan.quantity


def test_crossed_trigger_and_return_from_below_never_limit(monkeypatch: Any) -> None:
    monkeypatch.setattr("execution.runtime.session.ist_session_date", lambda: "2026-12-24")
    logic = RealObrStrategy()
    logic.SUPPORTS_LIVE = True  # type: ignore[attr-defined]
    broker, provider, session = _build_session(logic)
    d = _day()
    # Dispatch price already strictly below break low 41.50
    provider.state = _fresh_state(41.20, _dt(11, 15), age_s=0.5)
    _feed_setup_bars(provider, session, break_low=41.50)
    session.step(_dt(11, 15).timestamp())
    assert broker.placed == []
    assert "ENTRY_SLm_SKIPPED_CROSSED" in _kinds(session)

    # Price bounces back above 41.50 on next candle -> still NO LIMIT / late order
    provider.state = _fresh_state(41.80, _dt(11, 45), age_s=0.5)
    provider.feed(_candle(5, d, 11, 15, 41.20, 41.90, 41.10, 41.80))
    session.step(_dt(11, 45).timestamp())
    assert broker.placed == []


def test_broker_slm_reject_never_converts_order_type(monkeypatch: Any) -> None:
    monkeypatch.setattr("execution.runtime.session.ist_session_date", lambda: "2026-12-24")
    logic = RealObrStrategy()
    logic.SUPPORTS_LIVE = True  # type: ignore[attr-defined]
    broker, provider, session = _build_session(logic, reject_slm=True)
    provider.state = _fresh_state(41.90, _dt(11, 15), age_s=0.5)
    _feed_setup_bars(provider, session, break_low=41.50)
    session.step(_dt(11, 15).timestamp())
    assert len(broker.placed) == 1
    assert broker.placed[0].order_type == "STOP_MARKET"
    assert "ORDER_REJECTED" in _kinds(session)


def test_direct_handle_signal_non_slm_blocked_for_obr(monkeypatch: Any) -> None:
    """Even a direct caller passing force_stop_market=False cannot submit LIMIT/MARKET."""
    monkeypatch.setattr("execution.runtime.session.ist_session_date", lambda: "2026-12-24")
    logic = RealObrStrategy()
    logic.SUPPORTS_LIVE = True  # type: ignore[attr-defined]
    broker, _provider, session = _build_session(logic)
    ctx = next(iter(session._contexts.values()))
    sig = StrategySignal(
        signal_id="rogue:1",
        strategy_id=ctx.strategy_id,
        strategy_version=ctx.strategy_version,
        timestamp=_dt(12, 15).isoformat(),
        event_seq=99,
        symbol=SYM,
        side="SELL",
        price=41.50,
        stop_loss=42.80,
    )
    session._handle_signal(ctx, sig, _dt(12, 15).timestamp(), force_stop_market=False)
    assert broker.placed == []
    assert "ENTRY_BLOCKED_NON_SLM_PATH" in _kinds(session)


def test_duplicate_signal_and_ref_high_cancel_and_other_strategy_unaffected(
    monkeypatch: Any,
) -> None:
    monkeypatch.setattr("execution.runtime.session.ist_session_date", lambda: "2026-12-24")
    logic = RealObrStrategy()
    logic.SUPPORTS_LIVE = True  # type: ignore[attr-defined]
    broker, provider, session = _build_session(logic)
    provider.state = _fresh_state(41.90, _dt(11, 15), age_s=0.5)
    _feed_setup_bars(provider, session, break_low=41.50)
    session.step(_dt(11, 15).timestamp())
    assert len(broker.placed) == 1

    # Duplicate signal with same event_seq ignored
    ctx = next(iter(session._contexts.values()))
    dup = StrategySignal(
        signal_id="dup:1",
        strategy_id=ctx.strategy_id,
        strategy_version=ctx.strategy_version,
        timestamp=_dt(11, 15).isoformat(),
        event_seq=4,
        symbol=SYM,
        side="SELL",
        price=41.50,
        stop_loss=42.80,
    )
    session._handle_signal(ctx, dup, _dt(11, 15).timestamp(), force_stop_market=True)
    assert len(broker.placed) == 1

    # Reference High touched -> pending SELL SL-M cancelled
    tracked = session.engine.open_orders()[0]
    session._maybe_cancel_invalidated_entry(SYM, 42.80)
    assert broker.cancelled == [tracked.broker_order_id]

    # Non-OBR strategy remains unaffected (can still place LIMIT when REDUCED)
    class _OtherLogic:
        def warmup(self) -> int:
            return 0

        def on_bar(self, view: Any) -> Signal | None:
            return Signal(
                index=view.index,
                timestamp=view.bar.timestamp,
                kind=SignalKind.SELL,
                price=100.0,
                stop_loss=105.0,
            )

    b2, p2, s2 = _build_session(_OtherLogic(), strategy_id="other-momentum")
    p2.state = _fresh_state(100.0, _dt(11, 15), age_s=0.5)
    p2.feed(_candle(1, _day(), 10, 45, 100.0, 101.0, 99.0, 100.0))
    s2.step(_dt(11, 15).timestamp())
    assert len(b2.placed) == 1
    assert b2.placed[0].order_type == "LIMIT"
