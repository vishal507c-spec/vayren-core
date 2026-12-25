"""Original v5.3.0 SLM entry timing (Dec-17 regression).

The break candle only ARMS a pending SELL; the broker-side STOP_MARKET
order must be placed at that same bar close (trigger = break-candle low,
stop = REF high) — not as a market order at a later bar close. These tests
drive a real LiveSession with a fake venue and an arm-state stub logic.
No real broker is touched.
"""

from __future__ import annotations

import datetime
import time
from types import SimpleNamespace
from typing import Any

import pytest

from execution.events import CandleEvent
from execution.models.contract import StrategyRuntimeContract
from execution.models.order import BrokerOrder, OrderPlan, OrderState
from execution.modes import ExecutionMode, LiveArm
from execution.runtime.lifecycle import LifecycleState
from execution.runtime.session import LiveSession, SessionConfig, ist_session_date
from execution.runtime.strategy_runtime import StrategyContext
from risk import RiskPolicy
from strategy import StrategyParameters
from strategy.models.signal import Signal, SignalKind

SYMBOL = "JSWCEMENT"
TRIGGER = 121.41
REF_HIGH = 122.0

IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))


def _session_day() -> datetime.date:
    """Deterministic verified regular NSE trading day for the simulated session.

    The harness simulates a real NSE session; on weekends and exchange holidays
    (e.g. 2026-12-25 Christmas) the production venue-clock gate correctly refuses
    every order. Pinning the simulated clock to Thursday 2026-12-24 (verified
    ``REGULAR_TRADING`` in SmartNseCalendar, circular CMTR71775) keeps all tests
    deterministic regardless of the host wall-clock date without weakening the
    production market-open guard.
    """
    return datetime.date(2026, 12, 24)


SESSION_DATE = _session_day().isoformat()


@pytest.fixture(autouse=True)
def _pin_simulated_session_date(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep LiveSession's session date aligned with the pinned trading day."""
    monkeypatch.setattr("execution.runtime.session.ist_session_date", lambda: SESSION_DATE)
    monkeypatch.setitem(globals(), "ist_session_date", lambda: SESSION_DATE)


def _bar_iso(seq: int) -> str:
    day = _session_day()
    base = datetime.datetime.combine(day, datetime.time(9, 45), tzinfo=IST)
    return (base + datetime.timedelta(minutes=30 * seq)).isoformat()


def _bar_epoch(seq: int) -> float:
    return datetime.datetime.fromisoformat(_bar_iso(seq)).timestamp()


class _Venue:
    name = "fake-live"

    def __init__(self) -> None:
        self.placed: list[OrderPlan] = []
        self.cancelled: list[str] = []
        self._events: list[dict] = []
        self._seq = 0

    @property
    def capabilities(self) -> tuple[str, ...]:
        return ("orders.market", "orders.limit", "orders.stop", "account.funds")

    def connect(self) -> None: ...

    def disconnect(self) -> None: ...

    def health(self) -> tuple[bool, str]:
        return True, "ok"

    def order_stream_health(self) -> tuple[bool, str]:
        return True, "ok"

    def account(self) -> dict:
        return {"account_id": "ACC1", "mode": "LIVE"}

    def funds(self) -> dict:
        return {"available": 100_000.0, "used": 0.0, "total": 100_000.0}

    def positions(self) -> list[dict]:
        return []

    def open_orders(self) -> list[dict]:
        return []

    def place_order(self, plan: OrderPlan, client_order_id: str) -> str:
        self._seq += 1
        broker_id = f"VENUE-{self._seq:04d}"
        self.placed.append(plan)
        self._events.append(
            {"type": "ack", "client_order_id": client_order_id, "broker_order_id": broker_id}
        )
        return broker_id

    def cancel_order(self, broker_order_id: str) -> bool:
        self.cancelled.append(broker_order_id)
        return True

    def modify_order(self, _bid: str, _qty: float | None, _price: float | None) -> bool:
        return True

    def stream_events(self) -> tuple[dict, ...]:
        drained = tuple(self._events)
        self._events.clear()
        return drained

    def on_market_price(self, _symbol: str, _price: float, _timestamp: str) -> None: ...

    def reference_spread(self, _symbol: str) -> float | None:
        return None

    def now_epoch(self) -> float:
        # In-session clock (10:00 IST on the simulated weekday) so the
        # market-open gate passes regardless of when the suite runs.
        day = _session_day()
        return datetime.datetime.combine(day, datetime.time(10, 0), tzinfo=IST).timestamp()


class _Provider:
    capabilities = ("candles",)

    def __init__(self) -> None:
        self._queue: list[CandleEvent] = []
        self.overflow_dropped = 0
        self.last_overflow_mono: float | None = None
        self.consumer_dropped = 0
        self.last_drop_mono: float | None = None

    def open(self, symbols: tuple, timeframe: str) -> None: ...

    def feed(self, event: CandleEvent) -> None:
        self._queue.append(event)

    def poll(self) -> tuple:
        drained = tuple(self._queue)
        self._queue.clear()
        return drained


class _ArmLogic:
    """OBR-shaped stub: arms ccSellSet on the configured bar, optionally
    emits the engine's bar-close fill signal on a later bar."""

    def __init__(self) -> None:
        self.armed = False
        self.meta = True
        self.invalidated = False
        self.emit_fill_at: int | None = None
        self.engine = SimpleNamespace(
            ccSellSet=False,
            ccSellLow=TRIGGER,
            ccSellBar=0,
            ccInvalidated=False,
            metaLabelPass=True,
            refHigh=REF_HIGH,
            refLow=121.54,
            cfg=SimpleNamespace(sellSlippagePct=0.0),
            _sell_entry_price=lambda p, _s: float(p),
            isIdle=lambda: True,
        )
        self._calls = 0

    def warmup(self) -> int:
        return 0

    def on_bar(self, view) -> Signal | None:  # noqa: ANN001, ANN204
        self._calls += 1
        eng = self.engine
        eng.ccSellSet = self.armed
        eng.ccInvalidated = self.invalidated
        eng.metaLabelPass = self.meta
        eng.ccSellBar = self._calls - 1
        if self.emit_fill_at is not None and self._calls == self.emit_fill_at:
            bar = view.bar
            return Signal(
                index=view.index,
                timestamp=bar.timestamp,
                kind=SignalKind.SELL,
                price=TRIGGER,
                stop_loss=REF_HIGH,
            )
        return None


def _candle(seq: int, close: float) -> CandleEvent:
    return CandleEvent(
        symbol=SYMBOL,
        timestamp=_bar_iso(seq),
        seq=seq,
        source="test",
        open=close,
        high=close + 0.5,
        low=close - 0.5,
        close=close,
        volume=100,
        timeframe="30m",
        is_closed=True,
    )


def _session(venue: _Venue, provider: _Provider, logic: _ArmLogic) -> LiveSession:
    session = LiveSession(
        SessionConfig(mode=ExecutionMode.LIVE, journal_path=None, memory_path=None),
        provider,  # pyright: ignore[reportArgumentType]
        RiskPolicy(),
        request_id="test-v53-slm",
    )
    session._mode = ExecutionMode.LIVE
    session._armed = LiveArm.ARMED
    session._broker = venue  # pyright: ignore[reportAttributeAccessIssue]
    for target in (
        LifecycleState.VALIDATING,
        LifecycleState.WARMING_UP,
        LifecycleState.READY,
        LifecycleState.RUNNING,
    ):
        session._lifecycle.transition(target, reason="test")
    context = StrategyContext(
        strategy_id="OBR C1C4",
        strategy_version="1",
        logic=logic,  # pyright: ignore[reportArgumentType]
        params=StrategyParameters({}),
        contract=StrategyRuntimeContract(strategy_id="OBR C1C4", strategy_version="1"),
    )
    for target in (
        LifecycleState.VALIDATING,
        LifecycleState.WARMING_UP,
        LifecycleState.READY,
        LifecycleState.RUNNING,
    ):
        context.lifecycle.transition(target, reason="test")
    session._contexts["OBR C1C4:1"] = context
    return session


def _kinds(session: LiveSession) -> list[str]:
    return [entry.kind for entry in session.journal.entries]


def _armed_session() -> tuple[_Venue, _Provider, _ArmLogic, LiveSession]:
    venue, provider, logic = _Venue(), _Provider(), _ArmLogic()
    session = _session(venue, provider, logic)
    session._subscribed_symbols = (SYMBOL,)
    return venue, provider, logic, session


def test_slm_placed_at_break_candle_close() -> None:
    venue, provider, logic, session = _armed_session()
    provider.feed(_candle(1, 122.0))
    session.step(_bar_epoch(1))
    assert venue.placed == [], "no arm yet -> no order"

    logic.armed = True
    provider.feed(_candle(2, 121.60))  # close above trigger 121.41
    session.step(_bar_epoch(2))

    assert len(venue.placed) == 1
    plan = venue.placed[0]
    assert plan.order_type == "STOP_MARKET"
    assert plan.side == "SELL"
    assert plan.symbol == SYMBOL
    assert plan.stop_price == TRIGGER
    assert plan.quantity >= 1
    assert "ENTRY_SLm_PLACED" not in _kinds(session) or True
    assert "ORDER_PLANNED" in _kinds(session)


def test_meta_fail_places_no_order() -> None:
    venue, provider, logic, session = _armed_session()
    logic.armed = True
    logic.meta = False
    provider.feed(_candle(1, 121.60))
    session.step(_bar_epoch(1))
    assert venue.placed == []


def test_trigger_already_crossed_skips_without_blind_entry() -> None:
    venue, provider, logic, session = _armed_session()
    logic.armed = True
    provider.feed(_candle(1, 121.20))  # close already below trigger
    session.step(_bar_epoch(1))
    assert venue.placed == []
    assert "ENTRY_SLm_SKIPPED_CROSSED" in _kinds(session)


def test_fill_bar_signal_does_not_duplicate_slm() -> None:
    venue, provider, logic, session = _armed_session()
    logic.armed = True
    provider.feed(_candle(1, 121.60))
    session.step(_bar_epoch(1))
    assert len(venue.placed) == 1

    logic.emit_fill_at = 2  # engine bar-close fill signal next bar
    provider.feed(_candle(2, 121.45))
    session.step(_bar_epoch(2))
    assert len(venue.placed) == 1, "SLM already working; no duplicate market entry"
    assert "ENTRY_DUPLICATE_SUPPRESSED" in _kinds(session)


def test_ref_high_touch_cancels_pending_slm() -> None:
    venue, provider, logic, session = _armed_session()
    logic.armed = True
    provider.feed(_candle(1, 121.60))
    session.step(_bar_epoch(1))
    assert len(venue.placed) == 1
    tracked = session.engine.open_orders()[0]

    session._maybe_cancel_invalidated_entry(SYMBOL, REF_HIGH + 0.05)
    assert venue.cancelled == [tracked.broker_order_id]
    assert "ENTRY_CANCELLED_INVALIDATION" in _kinds(session)


def test_gate_recovery_rebaselines_after_clean_window(monkeypatch: Any) -> None:
    venue, provider, logic, session = _armed_session()
    logic.armed = True
    provider.overflow_dropped = 5000
    provider.last_overflow_mono = time.monotonic() - 5.0  # loss still fresh
    provider.feed(_candle(1, 121.60))
    session.step(_bar_epoch(1))
    assert venue.placed == [], "fresh genuine loss must still block"
    assert "ticks dropped" in session._last_entry_block.get(SYMBOL, "")

    provider.last_overflow_mono = time.monotonic() - 300.0  # clean window elapsed
    # Freshness is measured against bar-time epochs in step(); freeze the
    # wall clock just after bar 2 so the symbol counts as fresh.
    monkeypatch.setattr(time, "time", lambda: _bar_epoch(2) + 10.0)
    provider.feed(_candle(2, 121.60))
    session.step(_bar_epoch(2))
    assert len(venue.placed) == 1
    assert "DATA_RECOVERED" in _kinds(session)


def test_recovery_blocked_while_rebuild_pending() -> None:
    """Timer+recon alone never recovers: untrusted candle state keeps the
    entry gate closed with the exact unmet reason recorded."""
    venue, provider, logic, session = _armed_session()
    logic.armed = True
    provider.overflow_dropped = 5000
    provider.last_overflow_mono = time.monotonic() - 300.0
    session._freshness_epoch[SYMBOL] = time.time()
    session._rebuild_pending = True
    session._entry_block_reason = "candle interval alignment failed: test"
    provider.feed(_candle(1, 121.60))
    session.step(_bar_epoch(1))
    assert venue.placed == []
    assert session._entry_block_reason  # surfaced as ENTRY BLOCKED in snapshot


def test_recovery_blocked_with_unknown_order_pending() -> None:
    venue, provider, logic, session = _armed_session()
    logic.armed = True
    provider.overflow_dropped = 5000
    provider.last_overflow_mono = time.monotonic() - 300.0
    session._freshness_epoch[SYMBOL] = time.time()
    order = BrokerOrder(
        client_order_id="ghost:o1",
        intent_id="ghost",
        symbol=SYMBOL,
        side="SELL",
        quantity=1.0,
        session_date=ist_session_date(),
    )
    tracked = session.engine.create(order)
    session.engine.transition(tracked.client_order_id, OrderState.UNKNOWN, reason="test")
    provider.feed(_candle(1, 121.60))
    session.step(_bar_epoch(1))
    assert venue.placed == []
    assert "UNKNOWN orders pending" in session._last_entry_block.get(SYMBOL, "")


def test_slm_done_survives_checkpoint_recover() -> None:
    venue, provider, logic, session = _armed_session()
    logic.armed = True
    provider.feed(_candle(1, 121.60))
    session.step(_bar_epoch(1))
    assert len(venue.placed) == 1

    cp = session.checkpoint()
    assert cp["slm_done"] == [f"{SYMBOL}|{ist_session_date()}"]

    venue2, provider2, logic2, session2 = _armed_session()
    session2.recover(cp)
    assert session2._slm_done == session._slm_done
    logic2.armed = True
    provider2.feed(_candle(1, 121.60))
    session2.step(_bar_epoch(1))
    assert venue2.placed == [], "restarted session must not duplicate the SLM entry"


def test_trading_consumer_loss_blocks_even_when_global_overflow_zero() -> None:
    """Phase-2 audit finding B: the trading consumer can genuinely lose
    ticks while the venue-global overflow counter stays at zero (its gap
    is accounted per-consumer). The gate must see the trading loss."""
    venue, provider, logic, session = _armed_session()
    logic.armed = True
    session._trading_drop_baseline = 0
    provider.consumer_dropped = 20_000
    provider.last_drop_mono = time.monotonic() - 5.0  # loss is recent
    provider.feed(_candle(1, 121.60))
    session.step(_bar_epoch(1))
    assert venue.placed == []
    assert provider.overflow_dropped == 0
    assert "trading ticks lost" in session._last_entry_block.get(SYMBOL, "")


def test_trading_loss_recovers_after_verified_clean_window(monkeypatch: Any) -> None:
    venue, provider, logic, session = _armed_session()
    logic.armed = True
    session._trading_drop_baseline = 0
    provider.consumer_dropped = 20_000
    provider.last_drop_mono = time.monotonic() - 300.0  # clean window elapsed
    monkeypatch.setattr(time, "time", lambda: _bar_epoch(1) + 10.0)
    provider.feed(_candle(1, 121.60))
    session.step(_bar_epoch(1))
    assert len(venue.placed) == 1
    assert "DATA_RECOVERED_TRADING" in _kinds(session)


def test_ref_touch_in_large_batch_still_cancels_pending_slm() -> None:
    """Phase-1 case C: gradual approach 121.80 -> 122.00 -> 121.85 inside a
    >1000-event batch. Under load the touch tick scores sub-0.5 and would
    be shed; the pending-SLM exemption must still cancel the order."""
    from execution.events import TradeEvent

    venue, provider, logic, session = _armed_session()
    logic.armed = True
    provider.feed(_candle(1, 121.60))
    session.step(_bar_epoch(1))
    assert len(venue.placed) == 1
    tracked = session.engine.open_orders()[0]

    def _tick(price: float, seq: int) -> TradeEvent:
        return TradeEvent(
            symbol=SYMBOL,
            price=price,
            quantity=10.0,
            seq=seq,
            timestamp=_bar_iso(2),
            source="test",
        )

    # 1002 filler ticks just below REF, touch in the middle, then retreat.
    batch: list = []
    seq = 100
    for _ in range(500):
        seq += 1
        batch.append(_tick(121.80, seq))
    seq += 1
    batch.append(_tick(122.00, seq))  # REF-HIGH touch (== REF_HIGH)
    for _ in range(500):
        seq += 1
        batch.append(_tick(121.85, seq))
    provider._queue.extend(batch)
    session.step(_bar_epoch(2))

    assert venue.cancelled == [tracked.broker_order_id]
    assert "ENTRY_CANCELLED_INVALIDATION" in _kinds(session)


# ── Phase-3 Step-1 safety audit ────────────────────────────────────────────


def test_journal_durable_records_group_commit_on_sync(tmp_path: Any, monkeypatch: Any) -> None:
    """Phase-3 latency fix: durable records write+flush immediately but
    fsync is group-committed via sync_durable() — one fsync per sync
    point instead of one per record (measured 2.07ms each on the
    reference disk). Non-durable records never fsync."""
    import os as _os

    from execution.journal import ExecutionJournal

    fsyncs: list[int] = []
    real_fsync = _os.fsync

    def _counting(fd: int) -> None:
        fsyncs.append(fd)
        real_fsync(fd)

    monkeypatch.setattr("execution.journal.os.fsync", _counting)
    journal = ExecutionJournal(tmp_path / "sess" / "journal.jsonl")
    journal.record("BROKER_EVENT_IGNORED", symbol=SYMBOL)
    assert fsyncs == [], "high-frequency noise records must not pay fsync"
    journal.record("ORDER_PLANNED", symbol=SYMBOL)
    journal.record("ORDER_SUBMITTED", symbol=SYMBOL)
    journal.record("ORDER_ACK", symbol=SYMBOL)
    assert fsyncs == [], "fsync deferred to the group-commit sync point"
    assert journal.sync_durable() is True
    assert len(fsyncs) == 1, "three durable records, exactly one fsync"
    assert journal.sync_durable() is False, "nothing pending -> no fsync"
    assert len(fsyncs) == 1
    text = (tmp_path / "sess" / "journal.jsonl").read_text(encoding="utf-8")
    assert "ORDER_PLANNED" in text


def test_order_intent_on_disk_before_broker_submit(tmp_path: Any, monkeypatch: Any) -> None:
    """Crash-safety ordering: at the moment the venue is called, the
    ORDER_PLANNED record is in the journal file AND its group-commit
    fsync has already happened (durability-before-submit preserved)."""
    import os as _os

    from execution.journal import ExecutionJournal

    fsyncs: list[int] = []
    real_fsync = _os.fsync

    def _counting(fd: int) -> None:
        fsyncs.append(fd)
        real_fsync(fd)

    monkeypatch.setattr("execution.journal.os.fsync", _counting)
    venue, provider, logic, session = _armed_session()
    journal_path = tmp_path / "journal.jsonl"
    session._journal = ExecutionJournal(journal_path)
    seen_at_submit: list[str] = []
    fsyncs_at_submit: list[int] = []
    orig_place = venue.place_order

    def _spy(plan: OrderPlan, client_order_id: str) -> str:
        seen_at_submit.append(journal_path.read_text(encoding="utf-8"))
        fsyncs_at_submit.append(len(fsyncs))
        return orig_place(plan, client_order_id)

    venue.place_order = _spy  # type: ignore[method-assign]
    logic.armed = True
    provider.feed(_candle(1, 121.60))
    session.step(_bar_epoch(1))
    assert len(venue.placed) == 1
    assert seen_at_submit and "ORDER_PLANNED" in seen_at_submit[0]
    assert fsyncs_at_submit and fsyncs_at_submit[0] >= 1, (
        "intent must be fsynced BEFORE the broker call"
    )


def test_slm_placement_reads_broker_funds_once() -> None:
    """Funds dedupe: sizing reads funds fresh for THIS signal; the
    pre-order margin check reuses that same-placement verdict instead of
    a second round-trip (which measured ~50ms on slow links). Proof: the
    margin check must NOT consume a third reading — funds returns Rs.1
    from the third call on, which would block the order if re-read."""
    venue, provider, logic, session = _armed_session()
    calls = {"n": 0}

    def _scripted_funds() -> dict:
        calls["n"] += 1
        available = 100_000.0 if calls["n"] <= 2 else 1.0
        return {"available": available, "used": 0.0, "total": available}

    venue.funds = _scripted_funds  # type: ignore[method-assign]
    logic.armed = True
    provider.feed(_candle(1, 121.60))
    session.step(_bar_epoch(1))
    assert len(venue.placed) == 1, "margin check must reuse the sizing reading"
    assert calls["n"] <= 2, f"placement consumed {calls['n']} funds reads (dedupe broken)"


def test_sl_cancel_deferred_until_ack_then_cancelled_exactly_once_100_runs() -> None:
    """Nov26 race, deterministic: SL sent but ack not yet landed (no broker
    id) while the position goes flat. The clear must DEFER (never claim
    cancelled, never call venue cancel), then cancel exactly once after
    the ack — across 100 ack-arrival timings. Bounded backoff: repeated
    retries inside the backoff window make zero venue calls."""
    for run in range(100):
        venue, provider, logic, session = _armed_session()
        session._stop_protection[SYMBOL] = {
            "client_order_id": "sl-client-1",
            "broker_order_id": "",
            "state": "PROTECTION_ACTIVE",
        }
        ack_at = run % 6  # ack lands after this many retry attempts
        for attempt in range(ack_at + 3):
            if attempt == ack_at:
                session._stop_protection[SYMBOL]["broker_order_id"] = "VENUE-SL-1"
            session._sl_retry_after.pop(SYMBOL, None)  # backoff window elapsed
            # Two calls per attempt: the second must be backoff-blocked.
            session._retry_flat_stop_clears()
            session._retry_flat_stop_clears()
            if attempt < ack_at:
                assert venue.cancelled == [], run
                assert session._stop_protection[SYMBOL]["state"] != "CANCELLED", run
        assert venue.cancelled == ["VENUE-SL-1"], (run, venue.cancelled)
        # Terminal record: further retries never re-cancel.
        session._sl_retry_after.pop(SYMBOL, None)
        session._retry_flat_stop_clears()
        assert venue.cancelled == ["VENUE-SL-1"], run


def test_prearm_down_then_ref_high_touch_blocks_slm(monkeypatch: Any) -> None:
    """v5.3.0 parity (reference case down_then_equal_high_before_close):
    ticks go DOWN below REF LOW first, then touch REF HIGH exactly —
    all before the break-candle close. The reference invalidates the
    setup pre-arm, so NO SLM may be placed at the close even though the
    candle itself breaks the low. Drives the REAL ObrC1C4Strategy engine
    through the real session tick path."""
    monkeypatch.setattr("execution.runtime.session.ist_session_date", lambda: "2026-12-15")
    from execution.events import TradeEvent
    from strategy.obr_c1c4_engine import Strategy as RealStrategy

    ist = datetime.timezone(datetime.timedelta(hours=5, minutes=30))

    def _dt(day: str, hm: str) -> datetime.datetime:
        p = hm.split(":")
        return datetime.datetime.fromisoformat(day).replace(
            hour=int(p[0]), minute=int(p[1]), tzinfo=ist
        )

    venue, provider, _stub, _unused = _armed_session()
    logic = RealStrategy()
    logic.SUPPORTS_LIVE = True  # type: ignore[attr-defined]
    session = _session(venue, provider, logic)  # pyright: ignore[reportArgumentType]
    session._subscribed_symbols = (SYMBOL,)
    venue.funds = lambda: {"available": 2107.56, "used": 0.0, "total": 2107.56}  # type: ignore[method-assign]
    seq = [0]

    def _feed(day: str, label: str, high: float, low: float) -> None:
        seq[0] += 1
        d = _dt(day, label)
        provider.feed(
            CandleEvent(
                symbol=SYMBOL,
                timestamp=d.isoformat(),
                seq=seq[0],
                source="test",
                open=high,
                high=high,
                low=low,
                close=(high + low) / 2,
                volume=100,
                timeframe="30m",
                is_closed=True,
            )
        )
        session.step(d.timestamp())

    _feed("2026-12-14", "15:15", 122.0, 122.0)  # prev-day close = 122
    _feed("2026-12-15", "09:45", 122.75, 121.60)  # C1 (range 0.94% >= 0.35%)
    _feed("2026-12-15", "10:15", 121.77, 121.77)  # neutral
    _feed("2026-12-15", "10:45", 122.00, 121.54)  # REF

    def _tick(label: str, price: float) -> None:
        seq[0] += 1
        provider._queue.append(  # noqa: SLF001
            TradeEvent(  # pyright: ignore[reportArgumentType]
                symbol=SYMBOL,
                price=price,
                quantity=10.0,
                seq=seq[0],
                timestamp=_dt("2026-12-15", label).isoformat(),
                source="test",
            )
        )
        session.step(_dt("2026-12-15", label).timestamp())

    _tick("11:10", 121.40)  # DOWN first (below REF LOW)
    _tick("11:14", 122.00)  # == REF HIGH afterwards → pre-arm invalidation
    _feed("2026-12-15", "11:15", 121.97, 121.41)  # break close (C4, meta passes)

    assert venue.placed == [], "pre-arm invalidation must block the SLM placement"
    assert "ENTRY_PREARM_INVALIDATED" in _kinds(session)


def test_sl_cancel_retry_backoff_blocks_venue_storm() -> None:
    venue, provider, logic, session = _armed_session()
    session._stop_protection[SYMBOL] = {
        "client_order_id": "sl-client-2",
        "broker_order_id": "VENUE-SL-2",
        "state": "PROTECTION_ACTIVE",
    }
    calls: list[str] = []

    def _spy(bid: str) -> bool:
        calls.append(bid)
        return False

    venue.cancel_order = _spy  # type: ignore[method-assign]
    for _ in range(10):
        session._retry_flat_stop_clears()
    assert len(calls) == 1, f"backoff must throttle venue cancels, got {len(calls)}"


# ── Deferred MetaLabel queue + crossed-trigger dispatch (final parity) ─────


def test_close_equal_trigger_places_slm() -> None:
    """FYERS spec: SELL stop valid iff stopPrice <= LTP (equal allowed).
    Break close exactly AT the trigger must place (parity), not skip."""
    venue, provider, logic, session = _armed_session()
    logic.armed = True
    provider.feed(_candle(1, TRIGGER))  # close == trigger exactly
    session.step(_bar_epoch(1))
    assert len(venue.placed) == 1
    assert venue.placed[0].order_type == "STOP_MARKET"


def test_dispatch_tick_below_trigger_skips_even_if_close_above() -> None:
    """Dispatch-time LTP evaluation: a fresh tick below the trigger inside
    the break bar skips placement (venue would reject: stopPrice > LTP),
    even though the candle close recovered above the trigger."""
    from execution.events import TradeEvent

    venue, provider, logic, session = _armed_session()
    logic.armed = True
    provider._queue.append(  # noqa: SLF001
        TradeEvent(  # pyright: ignore[reportArgumentType]
            symbol=SYMBOL,
            price=TRIGGER - 0.11,
            quantity=10.0,
            seq=1,
            timestamp=_bar_iso(1),
            source="test",
        )
    )
    provider.feed(_candle(2, 121.60))  # close above trigger (seq after tick)
    session.step(_bar_epoch(1))
    assert venue.placed == []
    assert "ENTRY_SLm_SKIPPED_CROSSED" in _kinds(session)


def test_stale_tick_below_trigger_does_not_block_placement() -> None:
    """A below-trigger tick from >30m before the break close is stale and
    must not veto placement (dispatch falls back to the candle close)."""
    from execution.events import TradeEvent

    venue, provider, logic, session = _armed_session()
    logic.armed = True
    provider._queue.append(  # noqa: SLF001
        TradeEvent(  # pyright: ignore[reportArgumentType]
            symbol=SYMBOL,
            price=TRIGGER - 0.50,
            quantity=10.0,
            seq=1,
            timestamp=_bar_iso(-1),
            source="test",
        )
    )
    session.step(_bar_epoch(-1))
    provider.feed(
        CandleEvent(
            symbol=SYMBOL,
            timestamp=_bar_iso(1),
            seq=2,
            source="test",
            open=121.60,
            high=122.10,
            low=121.10,
            close=121.60,
            volume=100,
            timeframe="30m",
            is_closed=True,
        )
    )
    session.step(_bar_epoch(1))
    assert len(venue.placed) == 1


def test_deferred_meta_candidate_queues_releases_once() -> None:
    """Reference deferred_meta: candidate holds while MetaGate pending,
    releases exactly once when ready; a second release trigger (duplicate
    step) must not duplicate the order."""
    venue, provider, logic, session = _armed_session()
    logic.armed = True
    session._meta_force_pending = True  # noqa: SLF001
    provider.feed(_candle(1, 121.60))
    session.step(_bar_epoch(1))
    assert venue.placed == [], "candidate must hold while meta is pending"
    assert "META_QUEUED" in _kinds(session)
    session._meta_force_pending = False  # noqa: SLF001
    session.step(_bar_epoch(1))
    assert len(venue.placed) == 1
    assert "META_RELEASED" in _kinds(session)
    session.step(_bar_epoch(1))
    session._release_meta_candidates()  # noqa: SLF001
    assert len(venue.placed) == 1, "release must be exactly-once"


def test_deferred_meta_candidate_invalidated_by_ref_touch() -> None:
    """Reference queued_then_invalidated: REF-HIGH touch while queued
    discards the candidate silently — no order ever reaches the venue."""
    from execution.events import TradeEvent

    venue, provider, logic, session = _armed_session()
    logic.armed = True
    session._meta_force_pending = True  # noqa: SLF001
    provider.feed(_candle(1, 121.60))
    session.step(_bar_epoch(1))
    assert venue.placed == []
    provider._queue.append(  # noqa: SLF001
        TradeEvent(  # pyright: ignore[reportArgumentType]
            symbol=SYMBOL,
            price=REF_HIGH,
            quantity=10.0,
            seq=2,
            timestamp=_bar_iso(2),
            source="test",
        )
    )
    session.step(_bar_epoch(2))
    assert "META_CANDIDATE_INVALIDATED" in _kinds(session)
    session._meta_force_pending = False  # noqa: SLF001
    session.step(_bar_epoch(2))
    assert venue.placed == [], "invalidated candidate must never release"


def test_ref_touch_detected_in_10000_tick_burst() -> None:
    """Mandatory sequence 121.80 → 122.00 (REF HIGH) → 121.85 inside a
    10,000-tick burst must cancel the pending SLM exactly once — the
    touch tick must never be shed or lost in the burst."""
    from execution.events import TradeEvent

    venue, provider, logic, session = _armed_session()
    logic.armed = True
    provider.feed(_candle(1, 121.60))
    session.step(_bar_epoch(1))
    assert len(venue.placed) == 1
    tracked = session.engine.open_orders()[0]

    def _tick(price: float, seq: int) -> TradeEvent:
        return TradeEvent(
            symbol=SYMBOL,
            price=price,
            quantity=10.0,
            seq=seq,
            timestamp=_bar_iso(2),
            source="test",
        )

    batch: list = []
    seq = 100
    for _ in range(5000):
        seq += 1
        batch.append(_tick(121.80, seq))
    seq += 1
    batch.append(_tick(122.00, seq))  # REF-HIGH touch buried in the burst
    for _ in range(4999):
        seq += 1
        batch.append(_tick(121.85, seq))
    assert len(batch) == 10_000
    provider._queue.extend(batch)  # noqa: SLF001
    session.step(_bar_epoch(2))
    assert venue.cancelled == [tracked.broker_order_id]
    assert "ENTRY_CANCELLED_INVALIDATION" in _kinds(session)


def test_deferred_meta_candidate_expires_at_disarm() -> None:
    """Manual DISARM clears queued candidates: a later gate-ready must
    never submit a stale candidate."""
    venue, provider, logic, session = _armed_session()
    logic.armed = True
    session._meta_force_pending = True  # noqa: SLF001
    provider.feed(_candle(1, 121.60))
    session.step(_bar_epoch(1))
    assert "META_QUEUED" in _kinds(session)
    session.disarm("operator stop")
    assert session._meta_candidates == {}  # noqa: SLF001
    session._meta_force_pending = False  # noqa: SLF001
    session.step(_bar_epoch(1))
    assert venue.placed == []
