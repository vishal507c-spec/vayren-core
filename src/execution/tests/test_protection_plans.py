"""Precomputed protection plans + event-driven protective SL hardening.

Drives the real LiveSession harness with the OBR-shaped stub engine:
plan prepared once at REF close, exact REF HIGH (no rounding), partial-fill
supplementary protection, duplicate-fill safety, SL rejection retry,
emergency exit when price is already beyond an unplaceable stop, and
checkpoint/restart without duplicate protective orders.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import pytest

from execution.models.order import Fill
from execution.protection import ProtectionState, advance, prepare_plan

_SPEC = importlib.util.spec_from_file_location(
    "slm_harness", Path(__file__).with_name("test_v53_slm_entry.py")
)
assert _SPEC is not None and _SPEC.loader is not None
slm: Any = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(slm)
SYMBOL = slm.SYMBOL
REF_HIGH = slm.REF_HIGH


@pytest.fixture(autouse=True)
def _pin_simulated_session_date(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep LiveSession's session date aligned with the pinned trading day."""
    monkeypatch.setattr("execution.runtime.session.ist_session_date", lambda: slm.SESSION_DATE)


def _session(tick: float | None = 0.01):
    venue, provider, logic = slm._Venue(), slm._Provider(), slm._ArmLogic()
    session = slm._session(venue, provider, logic)
    session._tick_size_for = lambda _s: tick
    session._subscribed_symbols = (SYMBOL,)
    return venue, provider, logic, session


def _place_entry(venue, provider, logic, session, close: float = 121.60):
    logic.armed = True
    provider.feed(slm._candle(1, close))
    session.step(slm._bar_epoch(1))
    assert len(venue.placed) == 1
    return session.engine.open_orders()[0]


def _fill_event(cid: str, qty: float, price: float, fill_id: str, partial: bool = True) -> dict:
    return {
        "type": "fill",
        "client_order_id": cid,
        "fill_id": fill_id,
        "fill": Fill(
            client_order_id=cid,
            broker_order_id="VENUE-ENTRY",
            symbol=SYMBOL,
            side="SELL",
            fill_qty=qty,
            fill_price=price,
            commission=0.0,
            timestamp=slm._bar_iso(1),
            partial=partial,
        ),
    }


def _kinds(session) -> list[str]:
    return [e.kind for e in session.journal.entries]


def test_plan_prepared_once_at_ref_close_with_exact_ref_high() -> None:
    venue, provider, logic, session = _session()
    for seq in range(1, 4):
        provider.feed(slm._candle(seq, 121.60))
        session.step(slm._bar_epoch(seq))
        if seq == 1:
            logic.engine.refHigh = REF_HIGH
            logic.engine.refLow = 121.54
    plans = list(session._protection_plans.values())
    assert len(plans) == 1, "exactly one plan per symbol/day"
    plan = plans[0]
    assert plan.ref_high == 122.0, "REF HIGH preserved exactly"
    assert plan.protective_trigger == 122.0
    assert plan.tick_size == 0.01
    assert plan.validation_status == "VALID"
    assert plan.protective_side == "BUY"
    assert plan.protective_order_type == "STOP_MARKET"
    prepared = _kinds(session).count("PROTECTION_PLAN_PREPARED")
    provider.feed(slm._candle(4, 121.60))
    session.step(slm._bar_epoch(4))
    assert _kinds(session).count("PROTECTION_PLAN_PREPARED") == prepared, (
        "plan must never be rebuilt per candle"
    )


def test_plan_invalid_for_missing_tick_and_offgrid_ref() -> None:
    plan = prepare_plan(
        trading_date="2026-12-18",
        strategy_id="OBR C1C4",
        session_id="s1",
        instrument_id="NSE:KEC",
        exchange="NSE",
        symbol="NSE:KEC",
        ref_high=122.0,
        ref_low=121.54,
        tick_size=None,
    )
    assert not plan.valid and "tick size unavailable" in plan.validation_reason
    plan2 = prepare_plan(
        trading_date="2026-12-18",
        strategy_id="OBR C1C4",
        session_id="s1",
        instrument_id="NSE:KEC",
        exchange="NSE",
        symbol="NSE:KEC",
        ref_high=122.0,
        ref_low=121.54,
        tick_size=0.05,
    )
    assert not plan2.valid and "REF LOW 121.54 off tick grid" in plan2.validation_reason
    plan3 = prepare_plan(
        trading_date="2026-12-18",
        strategy_id="OBR C1C4",
        session_id="s1",
        instrument_id="NSE:KEC",
        exchange="NSE",
        symbol="NSE:KEC",
        ref_high=122.0,
        ref_low=121.55,
        tick_size=0.05,
    )
    assert plan3.valid and plan3.protective_trigger == 122.0


def test_lifecycle_transitions_are_deterministic_and_idempotent() -> None:
    s = ProtectionState
    assert advance(s.WAITING_FOR_REFERENCE, s.PROTECTION_PREPARED) == s.PROTECTION_PREPARED
    assert advance(s.PROTECTION_PREPARED, s.PROTECTION_PREPARED) == s.PROTECTION_PREPARED
    # Illegal jump is refused (fail closed), not forced.
    assert advance(s.WAITING_FOR_REFERENCE, s.PROTECTED) == s.WAITING_FOR_REFERENCE
    assert advance(s.PROTECTION_FAILED, s.SL_SUBMITTING) == s.SL_SUBMITTING
    assert advance(s.POSITION_CLOSED, s.PROTECTED) == s.POSITION_CLOSED


def test_partial_fills_8_5_8_coverage_tracks_position() -> None:
    """Case C: after EVERY partial fill the working protection covers the
    filled quantity exactly (never over the position, never lagging behind)."""
    venue, provider, logic, session = _session()
    entry = _place_entry(venue, provider, logic, session)
    cid = entry.client_order_id
    expected = 0.0
    for qty, fill_id in ((8.0, "F1"), (5.0, "F2"), (8.0, "F3")):
        expected += qty
        venue._events.append(_fill_event(cid, qty, 121.41, fill_id))
        session.step(slm._bar_epoch(1))
        covered = session._working_protection_qty(SYMBOL)
        pos = abs(session._ledger.position(SYMBOL).quantity)
        assert pos == expected
        assert covered <= pos, (covered, pos)
        assert covered == expected, f"protection lagged after fill {fill_id}: {covered} < {pos}"
    assert abs(session._ledger.position(SYMBOL).quantity) == 21.0
    assert session._working_protection_qty(SYMBOL) == 21.0


def test_unconfirmed_cancel_never_stacks_stop_and_retries() -> None:
    """A declined cancel must NOT put a second stop on an order the venue
    may still be working (double-hedge risk); the per-step retry resolves
    it within the 2s backoff once the venue confirms."""
    venue, provider, logic, session = _session()
    venue.modify_order = None  # type: ignore[method-assign] - no native resize
    entry = _place_entry(venue, provider, logic, session)
    cid = entry.client_order_id
    venue._events.append(_fill_event(cid, 8.0, 121.41, "G1"))
    session.step(slm._bar_epoch(1))
    assert session._working_protection_qty(SYMBOL) == 8.0
    venue.cancel_order = lambda _bid: False  # type: ignore[method-assign]
    venue._events.append(_fill_event(cid, 5.0, 121.41, "G2"))
    session.step(slm._bar_epoch(1))
    buy_stops = [
        o
        for o in session.engine.open_orders()
        if str(o.order_type).upper() == "STOP_MARKET" and o.side == "BUY"
    ]
    assert len(buy_stops) == 1, "no second stop while the old one is unconfirmed"
    assert session._working_protection_qty(SYMBOL) == 8.0
    # Once the venue confirms the cancel, the full-size replacement covers
    # the whole position (no unprotected gap in the record: old stop stayed
    # live until the confirmation).
    venue.cancel_order = lambda _bid: True  # type: ignore[method-assign]
    session._place_protective_stop(SYMBOL)
    assert session._working_protection_qty(SYMBOL) == 13.0


def test_duplicate_fill_event_adds_no_protection() -> None:
    venue, provider, logic, session = _session()
    entry = _place_entry(venue, provider, logic, session)
    cid = entry.client_order_id
    venue._events.append(_fill_event(cid, 8.0, 121.41, "FDUP"))
    session.step(slm._bar_epoch(1))
    covered = session._working_protection_qty(SYMBOL)
    venue._events.append(_fill_event(cid, 8.0, 121.41, "FDUP"))  # retransmission
    session.step(slm._bar_epoch(1))
    assert session._working_protection_qty(SYMBOL) == covered, "no duplicate protection"
    buy_stops = [
        o
        for o in session.engine.open_orders()
        if str(o.order_type).upper() == "STOP_MARKET" and o.side == "BUY"
    ]
    assert len(buy_stops) == 1


def test_sl_rejection_flagged_and_retried_with_backoff() -> None:
    venue, provider, logic, session = _session()
    _place_entry(venue, provider, logic, session)
    calls = {"n": 0}
    orig = venue.place_order

    def _reject_stop(plan, client_order_id):
        if plan.order_type == "STOP_MARKET" and plan.side == "BUY":
            calls["n"] += 1
            raise RuntimeError("venue rejected protective stop")
        return orig(plan, client_order_id)

    venue.place_order = _reject_stop  # type: ignore[method-assign]
    # Seed a short position via a fill of the entry order.
    entry_cid = session.engine.open_orders()[0].client_order_id
    venue._events.append(_fill_event(entry_cid, 21.0, 121.41, "FREJ"))
    session.step(slm._bar_epoch(1))
    assert session._stop_protection[SYMBOL]["state"] == "FAILED"
    assert SYMBOL in session._sl_attention
    first_calls = calls["n"]
    # Backoff blocks immediate storm...
    session._retry_missing_protection()
    assert calls["n"] == first_calls
    # ...and after the window elapses a retry re-attempts (bounded, 2s).
    session._protection_retry_after[SYMBOL] = 0.0
    venue.place_order = orig  # venue heals
    session._retry_missing_protection()
    assert session._stop_protection[SYMBOL]["state"] in ("SENT", "ACKNOWLEDGED", "WORKING")


def test_emergency_exit_when_price_beyond_stop_without_protection() -> None:
    from execution.models.order import Fill as OrderFill

    venue, provider, logic, session = _session()
    session._ledger.apply_fill(
        OrderFill(
            client_order_id="c0",
            broker_order_id="b0",
            symbol=SYMBOL,
            side="SELL",
            fill_qty=10.0,
            fill_price=50.0,
            commission=0.0,
            timestamp="t0",
        ),
        fill_id="F-SEED2",
    )
    session._stop_levels[SYMBOL] = 50.40
    session._last_tick_price[SYMBOL] = 50.90  # above the BUY stop -> invalid stop
    session._place_protective_stop(SYMBOL)
    kinds = _kinds(session)
    assert "EMERGENCY_PROTECTION_EXIT" in kinds
    assert "EOD_EXIT_SENT" in kinds
    market_orders = [p for p in venue.placed if p.order_type == "MARKET"]
    assert market_orders and market_orders[-1].side == "BUY"
    assert session._protection_lifecycle[f"{SYMBOL}|{slm.SESSION_DATE}"] == str(
        ProtectionState.EMERGENCY_EXIT_PENDING
    )


def test_checkpoint_restores_plan_and_no_duplicate_sl() -> None:
    venue, provider, logic, session = _session()
    entry = _place_entry(venue, provider, logic, session)
    venue._events.append(_fill_event(entry.client_order_id, 21.0, 121.41, "FCP", partial=False))
    session.step(slm._bar_epoch(1))
    assert session._working_protection_qty(SYMBOL) == 21.0
    cp = session.checkpoint()

    venue2, _p2, _l2, session2 = _session()
    session2.recover(cp)
    plans = list(session2._protection_plans.values())
    assert plans and plans[0].ref_high == REF_HIGH
    placed_before = len(venue2.placed)
    session2.step(slm._bar_epoch(1))
    assert len(venue2.placed) == placed_before, "restart must not duplicate the working SL"


def test_partial_fill_prefers_broker_modify_no_cancel_gap() -> None:
    """Supported modify: coverage grows WITHOUT cancelling the working stop
    (no protection gap), and the record mirrors the broker-confirmed qty."""
    venue, provider, logic, session = _session()
    entry = _place_entry(venue, provider, logic, session)
    cid = entry.client_order_id
    venue._events.append(_fill_event(cid, 8.0, 121.41, "M1"))
    session.step(slm._bar_epoch(1))
    session.step(slm._bar_epoch(1))  # drain the SL ack -> WORKING
    assert session._stop_protection[SYMBOL]["state"] in ("SENT", "ACKNOWLEDGED", "WORKING")
    modify_calls: list[tuple] = []
    venue.modify_order = lambda bid, qty, price: (  # type: ignore[method-assign]
        modify_calls.append((bid, qty, price)) or True
    )
    cancel_calls: list[str] = []
    orig_cancel = venue.cancel_order

    def _cancel(bid: str) -> bool:
        cancel_calls.append(bid)
        return orig_cancel(bid)

    venue.cancel_order = _cancel  # type: ignore[method-assign]
    venue._events.append(_fill_event(cid, 5.0, 121.41, "M2"))
    session.step(slm._bar_epoch(1))
    assert modify_calls, "working stop must be resized via modify when supported"
    assert cancel_calls == [], "no cancel during a native resize (no gap)"
    assert session._working_protection_qty(SYMBOL) == 13.0
    assert "SL_MODIFIED" in _kinds(session)


def test_manual_position_reduction_resizes_stop_down() -> None:
    """A reduced position must never leave an oversized protective stop
    (that could reverse the position when triggered)."""
    from execution.models.order import Fill as OrderFill

    venue, provider, logic, session = _session()
    entry = _place_entry(venue, provider, logic, session)
    cid = entry.client_order_id
    venue._events.append(_fill_event(cid, 21.0, 121.41, "R1", partial=False))
    session.step(slm._bar_epoch(1))
    session.step(slm._bar_epoch(1))
    assert abs(session._ledger.position(SYMBOL).quantity) == 21.0
    # Manual exit of 15 shares: position 6, stop still 21 -> must resize down.
    session._ledger.apply_fill(
        OrderFill(
            client_order_id="manual-exit",
            broker_order_id="M0",
            symbol=SYMBOL,
            side="BUY",
            fill_qty=15.0,
            fill_price=121.0,
            commission=0.0,
            timestamp="t1",
        ),
        fill_id="F-MAN",
    )
    session._place_protective_stop(SYMBOL)
    assert session._working_protection_qty(SYMBOL) <= 6.0


def test_plan_revalidated_when_registry_version_changes() -> None:
    """A tick-master refresh (registry version bump) revalidates plans safely:
    metadata replaced, working orders untouched, invalid plan blocks entries."""
    venue, provider, logic, session = _session(tick=0.01)
    version = {"v": 1}
    session._tick_metadata_version = lambda: version["v"]
    logic.engine.refHigh = 122.0
    logic.engine.refLow = 121.54
    provider.feed(slm._candle(1, 121.60))
    session.step(slm._bar_epoch(1))
    plan1 = list(session._protection_plans.values())[0]
    assert plan1.valid and plan1.instrument_master_version == 1

    version["v"] = 2
    session._tick_size_for = lambda _s: 0.05  # new master says 0.05
    cancel_calls = {"n": 0}
    orig_cancel = venue.cancel_order

    def _counting_cancel(bid: str) -> bool:
        cancel_calls["n"] += 1
        return orig_cancel(bid)

    venue.cancel_order = _counting_cancel  # type: ignore[method-assign]
    provider.feed(slm._candle(2, 121.60))
    session.step(slm._bar_epoch(2))
    plan2 = list(session._protection_plans.values())[0]
    assert plan2.instrument_master_version == 2
    assert plan2.valid is False, "121.54 is off the 0.05 grid"
    assert "PROTECTION_PLAN_REVALIDATED" in _kinds(session)
    assert cancel_calls["n"] == 0, "revalidation must never cancel working orders"

    logic.armed = True
    provider.feed(slm._candle(3, 121.60))
    session.step(slm._bar_epoch(3))
    assert venue.placed == [], "invalid revalidated plan blocks the new entry"


def test_priced_entry_block_exact_tick_validation() -> None:
    """Limit/stop prices are validated exactly; nothing is silently rounded."""
    from types import SimpleNamespace

    _v, _p, _l, session = _session(tick=0.05)
    plan = lambda **kw: SimpleNamespace(symbol=SYMBOL, **kw)  # noqa: E731
    assert session._priced_entry_block(plan(limit_price=None, stop_price=None)) is None
    assert session._priced_entry_block(plan(limit_price=121.40, stop_price=None)) is None
    field_name, reason = session._priced_entry_block(plan(limit_price=121.41, stop_price=None))
    assert field_name == "limit_price" and "not aligned" in reason
    field_name, reason = session._priced_entry_block(plan(limit_price=None, stop_price=121.43))
    assert field_name == "stop_price" and "not aligned" in reason
    # Two-decimal binary float noise stays valid on a 0.01 grid.
    _v2, _p2, _l2, session2 = _session(tick=0.01)
    assert (
        session2._priced_entry_block(plan(limit_price=121.41000000000001, stop_price=None)) is None
    )
    # Three decimals on a 0.01 grid is genuinely off-grid.
    assert session2._priced_entry_block(plan(limit_price=121.415, stop_price=None)) is not None
    # Unknown tick metadata blocks priced entries (fail closed, no default).
    _v3, _p3, _l3, session3 = _session(tick=None)
    blocked = session3._priced_entry_block(plan(limit_price=121.41, stop_price=None))
    assert blocked is not None and blocked[0] == "tick"


def test_exact_ref_high_never_rounded_when_on_grid() -> None:
    venue, provider, logic, session = _session()
    logic.engine.refHigh = 122.00
    logic.engine.refLow = 121.54
    provider.feed(slm._candle(1, 121.60))
    session.step(slm._bar_epoch(1))
    plan = list(session._protection_plans.values())[0]
    assert plan.protective_trigger == REF_HIGH
    assert "SL_TICK_ALIGNED" not in _kinds(session)
