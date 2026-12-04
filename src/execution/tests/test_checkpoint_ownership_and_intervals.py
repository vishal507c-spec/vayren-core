"""Checkpoint ownership, interval-anchored C1/REF/C4, and recovery safety.

Reproduces the 04-Dec-2026 failure mechanics with synthetic fixtures only:

* an execution-only inspection session persisted ``windows: {}`` while
  keeping seen-candle keys, so catchup skipped the real C1/REF candles and
  the engine anchored REF to the 11:15 bar;
* the recovery path trusted seen keys without validating the retained window.

The contract pinned here: strategy-owned candle state survives execution
reconciliation, missing required intervals are reported (never substituted),
and a rebuild reconstructs state without submitting historical signals.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from typing import Any, cast

import pytest

from broker.capabilities import CapabilitySet, Caps, Domain
from broker.faces import FactoryPlugin
from broker.registry import BrokerRecord, default_registry
from execution.market_data.health_policy import session_interval_index
from execution.models.intent import StrategySignal
from execution.modes import ExecutionMode, ModeGates
from execution.runtime import session as session_module
from execution.runtime.session import (
    LiveSession,
    SessionConfig,
    _validated_session_history,
)
from market import Bar
from risk import RiskPolicy
from strategy import StrategyDefinition, StrategyParameters
from strategy.language.compiler import compile_strategy
from strategy.obr_source import OBR_C1C4_SOURCE

DAY = "2026-12-04"
SYMBOL = "NSE:KAYNES"


def _bar(stamp: str, o: float, h: float, low: float, c: float, tf: str = "30m") -> Bar:
    return Bar(
        symbol=SYMBOL,
        open=o,
        high=h,
        low=low,
        close=c,
        volume=1000,
        timestamp=stamp,
        bar_size=tf,
        source="test",
    )


def _session_bars() -> tuple[Bar, ...]:
    """Canonical 30m OBR session: C1, C2, REF (10:15), C4 (10:45)."""
    return (
        _bar(f"{DAY} 09:15:00", 100, 105, 95, 102),
        _bar(f"{DAY} 09:45:00", 102, 108, 101, 106),
        _bar(f"{DAY} 10:15:00", 106, 110, 100, 109),
        _bar(f"{DAY} 10:45:00", 109, 112, 107, 111),
    )


def _break_bars() -> tuple[Bar, ...]:
    """Same session with a C4 down-break that would signal a SELL if executed."""
    return (
        _bar(f"{DAY} 09:15:00", 100, 105, 95, 102),
        _bar(f"{DAY} 09:45:00", 102, 108, 101, 106),
        _bar(f"{DAY} 10:15:00", 106, 110, 100, 109),
        _bar(f"{DAY} 10:45:00", 109, 110, 99, 101),
    )


def _checkpoint_bar(bar: Bar) -> dict[str, Any]:
    return {
        "symbol": bar.symbol,
        "open": bar.open,
        "high": bar.high,
        "low": bar.low,
        "close": bar.close,
        "volume": bar.volume,
        "timestamp": bar.timestamp,
        "bar_size": bar.bar_size,
    }


def _seen_keys(bars: tuple[Bar, ...]) -> list[list[str]]:
    return [[b.symbol, b.bar_size, b.timestamp] for b in bars]


class _DummyProvider:
    capabilities = ("trades", "quotes", "candles", "candle-close")

    def open(self, symbols: tuple[str, ...], timeframe: str) -> None:  # noqa: ARG002
        pass

    def close(self) -> None:
        pass

    def poll(self, now_epoch: float) -> list[Any]:  # noqa: ARG002
        return []


class _FakeBroker:
    name = "test-own-fake"
    capabilities = ("orders.market", "account.funds")

    def connect(self) -> None:
        pass

    def disconnect(self) -> None:
        pass

    def health(self) -> tuple[bool, str]:
        return True, "ok"

    def funds(self) -> dict[str, Any]:
        return {"available": 10_000.0, "used": 0.0, "equity": 10_000.0, "currency": "INR"}

    def account(self) -> dict[str, Any]:
        return {"equity": 10_000.0, "currency": "INR"}

    def place_order(self, plan: Any, client_order_id: str) -> str:  # noqa: ARG002
        raise AssertionError("recovery must not submit an order")

    def cancel_order(self, broker_order_id: str) -> bool:  # noqa: ARG002
        return False

    def modify_order(self, broker_order_id: str, quantity=None, price=None) -> bool:  # noqa: ARG002
        return False

    def stream_events(self) -> tuple[()]:
        return ()

    def on_market_price(self, symbol: str, price: float, timestamp: str) -> None:  # noqa: ARG002
        pass

    def reference_spread(self, symbol: str) -> float | None:  # noqa: ARG002
        return 0.0

    def positions(self) -> list[Any]:
        return []

    def open_orders(self) -> list[Any]:
        return []


def _register_fake_broker() -> None:
    registry = default_registry()
    if "test-own-fake" in registry:
        registry.unregister("test-own-fake")
    caps = CapabilitySet(domains=(Domain.TRADING,), items=frozenset([Caps.ORDERS_MARKET]))
    registry.register(
        BrokerRecord(
            name="test-own-fake",
            display_name="test-own-fake",
            plugin=FactoryPlugin(
                name="test-own-fake",
                display_name="test-own-fake",
                factories={Domain.TRADING: lambda: _FakeBroker()},
                capabilities=caps,
            ),
            capabilities=caps,
            faces=(Domain.TRADING,),
        )
    )


def _register_obr(session: LiveSession) -> None:
    compiled = compile_strategy(OBR_C1C4_SOURCE)
    params = StrategyParameters(compiled.param_defaults)

    def _factory() -> Any:
        logic = cast(Any, compiled.create_logic(params))
        logic.SUPPORTS_LIVE = True
        return logic

    definition = StrategyDefinition(
        id="obr-c1c4", name="obr-c1c4", version="1.0", kind="live", params=params
    )
    session.register_strategy("obr-c1c4", "1.0", _factory, params, definition)


class _AlwaysSellDriver:
    """Deterministic stand-in that emits one SELL signal per completed candle."""

    def __init__(self, context: Any) -> None:
        self._context = context

    def warmup(self, bars: Any = ()) -> int:  # noqa: ARG002 - stand-in
        return 0

    def on_candle(self, event: Any) -> StrategySignal:
        context = self._context
        return StrategySignal(
            signal_id=f"{context.strategy_id}:{event.seq}",
            strategy_id=context.strategy_id,
            strategy_version="1.0",
            timestamp=event.timestamp,
            event_seq=event.seq,
            symbol=event.symbol,
            side="SELL",
            price=99.5,
            stop_loss=110.0,
        )


def _new_session() -> LiveSession:
    _register_fake_broker()
    session = LiveSession(
        SessionConfig(
            mode=ExecutionMode.LIVE,
            gates=ModeGates(True, True, True, True, True),
            adapter_name="test-own-fake",
            session_start="09:15",
            session_end="15:30",
        ),
        cast(Any, _DummyProvider()),
        RiskPolicy(),
    )
    _register_obr(session)
    return session


def _start(session: LiveSession, warmup: tuple[Bar, ...] = ()) -> None:
    report = session.start((SYMBOL,), "30m", {"obr-c1c4": warmup} if warmup else None)
    assert report.ready, report.reasons


def _engine(session: LiveSession) -> Any:
    ctx = next(iter(session._contexts.values()))
    return cast(Any, ctx.logic).engine


def test_interval_index_is_exchange_clock_not_received_ordinal() -> None:
    assert (
        session_interval_index(f"{DAY} 09:15:00", session_start="09:15", interval_seconds=1800) == 0
    )
    assert (
        session_interval_index(f"{DAY} 10:15:00", session_start="09:15", interval_seconds=1800) == 2
    )
    # 10:15 IST == 04:45 UTC; host timezone must not change the slot.
    assert (
        session_interval_index(
            "2026-12-04T04:45:00+00:00", session_start="09:15", interval_seconds=1800
        )
        == 2
    )


def test_missing_reference_interval_is_reported_not_substituted() -> None:
    missing_ref = (
        _bar(f"{DAY} 09:15:00", 100, 105, 95, 102),
        _bar(f"{DAY} 09:45:00", 102, 108, 101, 106),
        _bar(f"{DAY} 10:45:00", 109, 112, 107, 111),
        _bar(f"{DAY} 11:15:00", 111, 113, 108, 110),
    )
    aligned, reason = _validated_session_history(
        missing_ref,
        session_start="09:15",
        interval_seconds=1800,
        ref_index=3,
        session_date=DAY,
    )
    assert aligned == []
    assert "10:15" in reason
    assert "missing required exchange-session candle" in reason

    missing_c1 = missing_ref[1:]
    aligned_c1, reason_c1 = _validated_session_history(
        missing_c1,
        session_start="09:15",
        interval_seconds=1800,
        ref_index=3,
        session_date=DAY,
    )
    assert aligned_c1 == []
    assert "09:15" in reason_c1

    # UTC-stamped candles normalize to the same IST exchange slots.
    utc_bars = (
        _bar("2026-12-04T03:45:00+00:00", 100, 105, 95, 102),
        _bar("2026-12-04T04:15:00+00:00", 102, 108, 101, 106),
        _bar("2026-12-04T04:45:00+00:00", 106, 110, 100, 109),
        _bar("2026-12-04T05:15:00+00:00", 109, 112, 107, 111),
    )
    aligned_utc, reason_utc = _validated_session_history(
        utc_bars,
        session_start="09:15",
        interval_seconds=1800,
        ref_index=3,
        session_date=DAY,
    )
    assert reason_utc == ""
    assert [b.timestamp for b in aligned_utc] == [b.timestamp for b in utc_bars]


def test_empty_window_with_seen_keys_rebuilds_reference_without_orders(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(session_module, "ist_session_date", lambda: DAY)
    session = _new_session()
    canonical = _session_bars()
    checkpoint = {
        "mode": "live",
        "session_date": DAY,
        "windows": {},
        # This is the incident signature: seen progress survived, window did not.
        "seen_candle_keys": _seen_keys(canonical),
        "seen_candle_stamps": {SYMBOL: canonical[-1].timestamp},
    }

    session.recover(checkpoint)
    assert session._rebuild_pending is True
    assert session._recovery_consistency
    assert session.journal.of_kind("CHECKPOINT_INCONSISTENT")
    assert not session._seen_candle_keys
    assert session._entry_block_reason

    warmup = (
        _bar("2026-12-03 09:15:00", 90, 100, 89, 99),
        _bar("2026-12-03 15:00:00", 99, 105, 98, 104),
    )
    _start(session, warmup)
    session.catchup_session_candles(canonical)

    engine = _engine(session)
    assert engine.candleCount == 3
    assert engine.refHigh == 110 and engine.refLow == 100  # 10:15 bar
    assert engine.c4High == 112 and engine.c4Low == 107  # 10:45 bar
    assert session.journal.of_kind("STRATEGY_STATE_REBUILT")
    assert session._entry_block_reason == ""
    assert not session.engine.open_orders()
    assert not session.journal.of_kind("RECOVERED_SIGNAL_VALIDATED")

    # Recovered state must equal an uninterrupted run fed the same bars.
    fresh = _new_session()
    _start(fresh, warmup)
    fresh.catchup_session_candles(canonical)
    fresh_engine = _engine(fresh)
    assert engine.refHigh == fresh_engine.refHigh
    assert engine.refLow == fresh_engine.refLow
    assert engine.c4High == fresh_engine.c4High
    assert engine.candleCount == fresh_engine.candleCount
    assert engine.prevDayClose == fresh_engine.prevDayClose == 104
    assert engine.metaLabelPass == fresh_engine.metaLabelPass

    # Repeated recovery is idempotent: no re-feed, no second trade action.
    rebuilt = len(session.journal.of_kind("STRATEGY_STATE_REBUILT"))
    replayed = session.catchup_session_candles(canonical)
    assert replayed == 0
    assert len(session.journal.of_kind("STRATEGY_STATE_REBUILT")) == rebuilt
    assert engine.candleCount == 3
    assert not session.engine.open_orders()


def test_rebuild_does_not_submit_would_be_breakout_signal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(session_module, "ist_session_date", lambda: DAY)
    session = _new_session()
    bars = _break_bars()
    checkpoint = {
        "mode": "live",
        "session_date": DAY,
        "windows": {},
        "seen_candle_keys": _seen_keys(bars[:3]),
        "seen_candle_stamps": {SYMBOL: bars[2].timestamp},
    }
    session.recover(checkpoint)
    _start(session)
    session.catchup_session_candles(bars)

    assert session.journal.of_kind("STRATEGY_STATE_REBUILT")
    assert not session.journal.of_kind("RECOVERED_SIGNAL_DETECTED")
    assert not session.engine.open_orders()
    assert not session.journal.of_kind("RECOVERED_SIGNAL_VALIDATED")


def test_late_start_without_required_history_blocks_entries_and_never_shifts_ref(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(session_module, "ist_session_date", lambda: DAY)
    session = _new_session()
    _start(session)
    partial = _session_bars()[2:]  # starts at 10:15, missing C1 and 09:45
    replayed = session.catchup_session_candles(partial)

    engine = _engine(session)
    assert replayed == 0
    assert engine.candleCount == 0
    assert engine.refHigh is None
    assert "missing required exchange-session candle" in session._entry_block_reason
    assert session.journal.of_kind("STRATEGY_REBUILD_BLOCKED")

    ctx = next(iter(session._contexts.values()))
    signal = StrategySignal(
        signal_id="obr-c1c4:1.0:1",
        strategy_id="obr-c1c4",
        strategy_version="1.0",
        timestamp=f"{DAY} 10:45:00",
        event_seq=4,
        symbol=SYMBOL,
        side="SELL",
        price=101.0,
        stop_loss=110.0,
        take_profit=None,
        reason="test",
    )
    session._handle_signal(ctx, signal, time.time())
    assert session.journal.of_kind("ENTRY_BLOCKED_RECOVERY")
    assert not session.engine.open_orders()


def test_window_starting_after_c1_rebuilds_reference_without_reusing_stale_logic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(session_module, "ist_session_date", lambda: DAY)
    session = _new_session()
    canonical = _session_bars()
    checkpoint = {
        "mode": "live",
        "session_date": DAY,
        # Bounded-window eviction (or the incident's lost C1): today's window
        # now starts at 10:15 while seen progress claims 09:15/09:45 ran.
        "windows": {"obr-c1c4:1.0": [_checkpoint_bar(canonical[2])]},
        "seen_candle_keys": _seen_keys(canonical[:3]),
        "seen_candle_stamps": {SYMBOL: canonical[2].timestamp},
    }
    session.recover(checkpoint)

    assert session._rebuild_pending is True
    assert SYMBOL in session._recovery_consistency
    assert "rebuild" in session._recovery_consistency[SYMBOL]
    # restore_window fed the 10:15 bar into the logic before rejection; the
    # rebuild must not treat that candleCount as today's C1.
    engine = _engine(session)
    assert engine.candleCount == 0
    assert not session._contexts["obr-c1c4:1.0"].bars

    _start(session)
    session.catchup_session_candles(canonical[:3])  # through the 10:15 REF close

    engine = _engine(session)
    assert engine.candleCount == 2
    assert engine.refHigh == 110 and engine.refLow == 100
    assert engine.c4High is None and engine.c4Low is None
    assert session._entry_block_reason == ""
    assert session.journal.of_kind("STRATEGY_STATE_REBUILT")
    assert not session.engine.open_orders()

    # C4 is still open at 10:47: the next completed interval must complete it.
    session.catchup_session_candles(canonical[3:])
    assert engine.candleCount == 3
    assert engine.c4High == 112 and engine.c4Low == 107


def test_live_gap_reset_rebuilds_from_clean_logic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(session_module, "ist_session_date", lambda: DAY)
    session = _new_session()
    canonical = _session_bars()
    _start(session)

    # A live stream that jumps C1 -> 10:15 is refused (never re-anchored) and
    # leaves the logic holding only the pre-gap candle.
    blocked = session.catchup_session_candles((canonical[0], canonical[2]))
    assert blocked == 0
    assert session._rebuild_pending is True
    assert session.journal.of_kind("CATCHUP_INTERVAL_MISALIGNED")
    assert "missing required exchange-session candle" in session._entry_block_reason

    # The complete history rebuilds from a fresh instance: no double-counting
    # of C1 and the reference lands on the 10:15 interval.
    session.catchup_session_candles(canonical[:3])
    engine = _engine(session)
    assert engine.candleCount == 2
    assert engine.refHigh == 110 and engine.refLow == 100
    assert session._entry_block_reason == ""


def test_repeated_recovery_converges_without_duplicate_actions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(session_module, "ist_session_date", lambda: DAY)
    session = _new_session()
    canonical = _session_bars()
    checkpoint = {
        "mode": "live",
        "session_date": DAY,
        "windows": {},
        "seen_candle_keys": _seen_keys(canonical[:3]),
        "seen_candle_stamps": {SYMBOL: canonical[2].timestamp},
    }

    # Recover several times on the same instance before startup; the final
    # rebuild must depend only on validated history, not on prior attempts.
    for _ in range(3):
        session.recover(checkpoint)
    assert session._rebuild_pending is True
    _start(session)
    session.catchup_session_candles(canonical[:3])
    first = _engine(session)
    assert first.candleCount == 2 and first.refHigh == 110 and first.refLow == 100
    assert not session.engine.open_orders()

    # Simulate a later restart from the checkpoint this run produced.
    post_run = session.checkpoint()
    session.recover(post_run)
    _start(session)
    replayed = session.catchup_session_candles(canonical[:3])
    second = _engine(session)
    assert replayed == 0
    assert second.candleCount == first.candleCount
    assert second.refHigh == first.refHigh and second.refLow == first.refLow
    assert second.c4High == first.c4High and second.c4Low == first.c4Low
    assert not session.engine.open_orders()


def test_previous_day_window_does_not_supply_today_reference(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(session_module, "ist_session_date", lambda: DAY)
    session = _new_session()
    yesterday_ref = _bar("2026-12-03 10:15:00", 50, 60, 40, 55)
    today = _session_bars()[:3]
    checkpoint = {
        "mode": "live",
        "session_date": DAY,
        "windows": {
            "obr-c1c4:1.0": [_checkpoint_bar(yesterday_ref)] + [_checkpoint_bar(b) for b in today],
        },
        "seen_candle_keys": [
            [yesterday_ref.symbol, yesterday_ref.bar_size, yesterday_ref.timestamp],
            *[k for b in today for k in _seen_keys((b,))],
        ],
        "seen_candle_stamps": {SYMBOL: today[-1].timestamp},
    }
    session.recover(checkpoint)
    assert not session._rebuild_pending
    _start(session)

    engine = _engine(session)
    # Day rollover consumed today's C1/C2; yesterday's REF must be replaced.
    session.catchup_session_candles(_session_bars()[:3])
    assert engine.refHigh == 110 and engine.refLow == 100
    assert engine.candleCount == 2


def test_catchup_audits_but_never_submits_historical_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A recovered breakout is journaled for audit, never sent to the broker.

    ``_FakeBroker.place_order`` raises, so this test passing at all proves the
    catchup path did not submit. Replaying the same history must also add no
    second decision and no new journal record.
    """
    monkeypatch.setattr(session_module, "LiveStrategyDriver", _AlwaysSellDriver)
    session = _new_session()
    _start(session)
    bars = _break_bars()
    ist = timezone(timedelta(hours=5, minutes=30))
    now_epoch = datetime(2026, 12, 4, 11, 0, tzinfo=ist).timestamp()

    replayed = session.catchup_session_candles(bars, now_epoch=now_epoch, current_quote=99.5)

    assert replayed == len(bars)
    assert session.journal.of_kind("RECOVERED_SIGNAL_DETECTED")
    assert session.journal.of_kind("RECOVERED_SIGNAL_VALIDATED")
    suppressed = session.journal.of_kind("RECOVERED_SIGNAL_SUPPRESSED")
    assert suppressed
    assert all(
        entry.payload["reason"] == "historical entry is not re-submitted as a live order"
        for entry in suppressed
    )
    assert not session.engine.open_orders()
    assert session._seen_candle_stamps[SYMBOL] == bars[-1].timestamp

    # Duplicate/stale replay: same bars cannot re-create the decision.
    again = session.catchup_session_candles(bars, now_epoch=now_epoch, current_quote=99.5)
    assert again == 0
    assert len(session.journal.of_kind("RECOVERED_SIGNAL_SUPPRESSED")) == len(suppressed)
    assert not session.engine.open_orders()
