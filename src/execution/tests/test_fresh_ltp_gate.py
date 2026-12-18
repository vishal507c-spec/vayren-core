"""Real-time fresh LTP gate + dynamic tick-size blocks (dispatch time).

Drives the real LiveSession SL-M placement path with a market-state-capable
provider. A candle close is NEVER accepted as a fresh LTP when the provider
declares market-state capability; faces without that capability (offline
reference harness) keep their reference semantics.
"""

from __future__ import annotations

import importlib.util
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from broker.market_state import SymbolMarketState
from execution.runtime.session import ist_session_date

IST = timezone(timedelta(hours=5, minutes=30))
_SPEC = importlib.util.spec_from_file_location(
    "slm_harness", Path(__file__).with_name("test_v53_slm_entry.py")
)
assert _SPEC is not None and _SPEC.loader is not None
slm: Any = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(slm)
SYMBOL = slm.SYMBOL
TRIGGER = slm.TRIGGER


def _today_epoch(hour: int = 10, minute: int = 0) -> float:
    day = datetime.fromisoformat(ist_session_date())
    return day.replace(hour=hour, minute=minute, tzinfo=IST).timestamp()


def _state(**overrides: Any) -> SymbolMarketState:
    base: dict[str, Any] = {
        "symbol": SYMBOL,
        "price": 121.80,
        "tick_size": 0.01,
        "exchange_ts": _today_epoch(),
        "last_trade_ts": "t",
        "recv_mono": time.monotonic(),
        "generation": 1,
        "update_seq": 1,
        "valid": True,
        "feed_healthy": True,
    }
    base.update(overrides)
    return SymbolMarketState(**base)


class _StateProvider(slm._Provider):
    """Harness provider + market_snapshot capability (production shape)."""

    def __init__(self) -> None:
        super().__init__()
        self.state: SymbolMarketState | None = None
        self.calls = 0

    def market_snapshot(self, _symbol: str) -> SymbolMarketState | None:
        self.calls += 1
        return self.state


def _armed(state: SymbolMarketState | None, tick: float | None = 0.01):
    venue, _plain, logic = slm._Venue(), None, slm._ArmLogic()
    provider = _StateProvider()
    provider.state = state
    session = slm._session(venue, provider, logic)
    # Production wiring injects the registry callable; here we pin it
    # (None return = tick size unavailable, never a 0.01 default).
    session._tick_size_for = lambda _s: tick
    session._subscribed_symbols = (SYMBOL,)
    logic.armed = True
    return venue, provider, logic, session


def _kinds(session: Any) -> list[str]:
    return [e.kind for e in session.journal.entries]


def test_fresh_ltp_places_slm() -> None:
    venue, _p, _l, session = _armed(_state())
    _p.feed(slm._candle(1, 121.60))
    session.step(slm._bar_epoch(1))
    assert len(venue.placed) == 1
    assert venue.placed[0].stop_price == TRIGGER


def test_stale_ltp_blocks_entry() -> None:
    venue, p, _l, session = _armed(_state(recv_mono=time.monotonic() - 500.0))
    p.feed(slm._candle(1, 121.60))
    session.step(slm._bar_epoch(1))
    assert venue.placed == []
    assert "ENTRY_BLOCKED_STALE_LTP" in _kinds(session)
    assert "stale LTP" in session._last_entry_block[SYMBOL]


def test_disconnected_feed_blocks_entry() -> None:
    venue, p, _l, session = _armed(_state(feed_healthy=False))
    p.feed(slm._candle(1, 121.60))
    session.step(slm._bar_epoch(1))
    assert venue.placed == []
    assert "market feed not healthy" in session._last_entry_block[SYMBOL]


def test_previous_session_exchange_ts_blocks_entry() -> None:
    venue, p, _l, session = _armed(_state(exchange_ts=_today_epoch() - 86_400))
    p.feed(slm._candle(1, 121.60))
    session.step(slm._bar_epoch(1))
    assert venue.placed == []
    assert "not in today" in session._last_entry_block[SYMBOL]


def test_future_exchange_ts_blocks_entry() -> None:
    venue, p, _l, session = _armed(_state(exchange_ts=time.time() + 3600))
    p.feed(slm._candle(1, 121.60))
    session.step(slm._bar_epoch(1))
    assert venue.placed == []
    assert "future" in session._last_entry_block[SYMBOL]


def test_no_state_yet_blocks_entry() -> None:
    venue, p, _l, session = _armed(None)
    p.feed(slm._candle(1, 121.60))
    session.step(slm._bar_epoch(1))
    assert venue.placed == []
    assert "no market state" in session._last_entry_block[SYMBOL]


def test_invalid_state_blocks_entry() -> None:
    venue, p, _l, session = _armed(_state(valid=False))
    p.feed(slm._candle(1, 121.60))
    session.step(slm._bar_epoch(1))
    assert venue.placed == []
    assert "invalid" in session._last_entry_block[SYMBOL]


def test_no_capability_keeps_reference_semantics() -> None:
    """Offline reference faces (no market-state capability) keep the
    reference dispatch price; the strict gate is a broker-feed rule."""
    venue, provider, logic, session = slm._armed_session()
    logic.armed = True
    provider.feed(slm._candle(1, 121.60))
    session.step(slm._bar_epoch(1))
    assert len(venue.placed) == 1


def test_tick_unavailable_blocks_entry() -> None:
    venue, p, _l, session = _armed(_state(), tick=None)
    p.feed(slm._candle(1, 121.60))
    session.step(slm._bar_epoch(1))
    assert venue.placed == []
    assert "tick size unavailable" in session._last_entry_block[SYMBOL]


def test_offgrid_trigger_blocks_instead_of_silent_round() -> None:
    venue, p, _l, session = _armed(_state(), tick=0.05)
    p.feed(slm._candle(1, 121.60))  # trigger 121.41 is off a 0.05 grid
    session.step(slm._bar_epoch(1))
    assert venue.placed == []
    assert "not aligned to tick" in session._last_entry_block[SYMBOL]


def test_ongrid_trigger_with_coarse_tick_places() -> None:
    venue, p, logic, session = _armed(_state(), tick=0.05)
    logic.engine.ccSellLow = 121.40  # exactly on the 0.05 grid
    p.feed(slm._candle(1, 121.60))
    session.step(slm._bar_epoch(1))
    assert len(venue.placed) == 1
    assert venue.placed[0].stop_price == 121.40


def test_protective_stop_aligned_to_tick_and_journaled() -> None:
    """Protective stop is NEVER blocked by metadata: off-grid stop is
    floored to the tick grid (earlier trigger = at least as protective)
    and the change is journaled, not silent."""
    from execution.models.order import Fill

    venue, _p, _l, session = _armed(_state(), tick=0.05)
    session._ledger.apply_fill(
        Fill(
            client_order_id="c0",
            broker_order_id="b0",
            symbol=SYMBOL,
            side="SELL",
            fill_qty=10.0,
            fill_price=50.0,
            commission=0.0,
            timestamp="t0",
        ),
        fill_id="F-SEED",
    )
    session._stop_levels[SYMBOL] = 50.41  # off a 0.05 grid
    session._place_protective_stop(SYMBOL)
    assert venue.placed, "protective stop must still be placed"
    plan = venue.placed[-1]
    assert abs((plan.stop_price / 0.05) - round(plan.stop_price / 0.05)) < 1e-6
    assert plan.stop_price <= 50.41, "floor = earlier trigger = at least as protective"
    assert "SL_TICK_ALIGNED" in _kinds(session)
