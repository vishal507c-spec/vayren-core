"""Precomputed protective-stop plans and their lifecycle (Phase 3 SL).

At 10:45 IST the REF candle is final: REF HIGH (protective stop trigger)
and REF LOW (breakout reference) are immutable for the day. This module
builds ONE immutable plan per symbol/day from those values with exact
decimal tick validation, and defines the deterministic lifecycle states
the session advances through.

Rules encoded here (never re-derived at order time):
- REF HIGH is preserved EXACTLY; it is never silently floored/ceil'd.
- Tick alignment is validated with :class:`decimal.Decimal` (no binary
  float tolerance games). A missing or mismatching tick size marks the
  plan INVALID with an exact reason, which blocks NEW entries for that
  symbol (protection for an existing position still proceeds).
- The plan is metadata only: no token, request id or quantity is
  precomputed. Quantity binds to the actual fill.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any

PROTECTION_PLAN_VERSION = 1


class ProtectionState(StrEnum):
    """Deterministic protection lifecycle (idempotent transitions)."""

    WAITING_FOR_REFERENCE = "WAITING_FOR_REFERENCE"
    PROTECTION_PREPARED = "PROTECTION_PREPARED"
    ENTRY_PENDING = "ENTRY_PENDING"
    ENTRY_PARTIALLY_FILLED = "ENTRY_PARTIALLY_FILLED"
    ENTRY_FILLED = "ENTRY_FILLED"
    SL_SUBMITTING = "SL_SUBMITTING"
    SL_CONFIRMATION_PENDING = "SL_CONFIRMATION_PENDING"
    PARTIALLY_PROTECTED = "PARTIALLY_PROTECTED"
    PROTECTED = "PROTECTED"
    PROTECTION_FAILED = "PROTECTION_FAILED"
    RECONCILIATION_REQUIRED = "RECONCILIATION_REQUIRED"
    EMERGENCY_EXIT_PENDING = "EMERGENCY_EXIT_PENDING"
    POSITION_CLOSED = "POSITION_CLOSED"


#: Allowed forward transitions. Anything not listed is refused (fail
#: closed: the caller keeps the current state and journals the refusal).
_TRANSITIONS: dict[ProtectionState, frozenset[ProtectionState]] = {
    ProtectionState.WAITING_FOR_REFERENCE: frozenset(
        {ProtectionState.PROTECTION_PREPARED, ProtectionState.POSITION_CLOSED}
    ),
    ProtectionState.PROTECTION_PREPARED: frozenset(
        {ProtectionState.ENTRY_PENDING, ProtectionState.POSITION_CLOSED}
    ),
    ProtectionState.ENTRY_PENDING: frozenset(
        {
            ProtectionState.ENTRY_PARTIALLY_FILLED,
            ProtectionState.ENTRY_FILLED,
            ProtectionState.POSITION_CLOSED,
        }
    ),
    ProtectionState.ENTRY_PARTIALLY_FILLED: frozenset(
        {
            ProtectionState.ENTRY_PARTIALLY_FILLED,
            ProtectionState.ENTRY_FILLED,
            ProtectionState.SL_SUBMITTING,
            ProtectionState.PARTIALLY_PROTECTED,
            ProtectionState.POSITION_CLOSED,
        }
    ),
    ProtectionState.ENTRY_FILLED: frozenset(
        {
            ProtectionState.SL_SUBMITTING,
            ProtectionState.PARTIALLY_PROTECTED,
            ProtectionState.PROTECTED,
            ProtectionState.POSITION_CLOSED,
        }
    ),
    ProtectionState.SL_SUBMITTING: frozenset(
        {
            ProtectionState.SL_CONFIRMATION_PENDING,
            ProtectionState.PARTIALLY_PROTECTED,
            ProtectionState.PROTECTED,
            ProtectionState.PROTECTION_FAILED,
            ProtectionState.POSITION_CLOSED,
        }
    ),
    ProtectionState.SL_CONFIRMATION_PENDING: frozenset(
        {
            ProtectionState.PARTIALLY_PROTECTED,
            ProtectionState.PROTECTED,
            ProtectionState.PROTECTION_FAILED,
            ProtectionState.RECONCILIATION_REQUIRED,
            ProtectionState.POSITION_CLOSED,
        }
    ),
    ProtectionState.PARTIALLY_PROTECTED: frozenset(
        {
            ProtectionState.PARTIALLY_PROTECTED,
            ProtectionState.PROTECTED,
            ProtectionState.SL_CONFIRMATION_PENDING,
            ProtectionState.PROTECTION_FAILED,
            ProtectionState.POSITION_CLOSED,
        }
    ),
    ProtectionState.PROTECTED: frozenset(
        {
            ProtectionState.PARTIALLY_PROTECTED,
            ProtectionState.PROTECTION_FAILED,
            ProtectionState.POSITION_CLOSED,
        }
    ),
    ProtectionState.PROTECTION_FAILED: frozenset(
        {
            ProtectionState.SL_SUBMITTING,
            ProtectionState.RECONCILIATION_REQUIRED,
            ProtectionState.EMERGENCY_EXIT_PENDING,
            ProtectionState.POSITION_CLOSED,
        }
    ),
    ProtectionState.RECONCILIATION_REQUIRED: frozenset(
        {
            ProtectionState.SL_SUBMITTING,
            ProtectionState.PARTIALLY_PROTECTED,
            ProtectionState.PROTECTED,
            ProtectionState.EMERGENCY_EXIT_PENDING,
            ProtectionState.POSITION_CLOSED,
        }
    ),
    ProtectionState.EMERGENCY_EXIT_PENDING: frozenset(
        {ProtectionState.POSITION_CLOSED, ProtectionState.RECONCILIATION_REQUIRED}
    ),
    ProtectionState.POSITION_CLOSED: frozenset(),
}


#: Safety states reachable from ANY state: emergency exit and closure must
#: never be blocked by the lifecycle table.
_ALWAYS_REACHABLE = frozenset(
    {ProtectionState.EMERGENCY_EXIT_PENDING, ProtectionState.POSITION_CLOSED}
)


def advance(current: ProtectionState, target: ProtectionState) -> ProtectionState:
    """Idempotent deterministic transition; refuses illegal moves."""
    if current == target:
        return current
    if target in _ALWAYS_REACHABLE or target in _TRANSITIONS.get(current, frozenset()):
        return target
    return current


def can_advance(current: ProtectionState, target: ProtectionState) -> bool:
    return current == target or target in _TRANSITIONS.get(current, frozenset())


@dataclass(frozen=True)
class ProtectionPlan:
    """Immutable per-symbol/day protection metadata (built once at 10:45)."""

    trading_date: str
    strategy_id: str
    session_id: str
    instrument_id: str
    exchange: str
    symbol: str
    ref_high: float
    ref_low: float
    tick_size: float | None
    protective_trigger: float
    protective_side: str = "BUY"
    protective_order_type: str = "STOP_MARKET"
    product_type: str = "INTRADAY"
    validation_status: str = "VALID"
    validation_reason: str = ""
    market_state_generation: int = 0
    instrument_master_version: int = 0
    version: int = PROTECTION_PLAN_VERSION

    @property
    def valid(self) -> bool:
        return self.validation_status == "VALID"

    def to_checkpoint(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_checkpoint(cls, raw: dict[str, Any]) -> ProtectionPlan | None:
        try:
            known = {k: raw[k] for k in cls.__dataclass_fields__ if k in raw}
            return cls(**known)
        except (TypeError, KeyError):
            return None


def _on_grid(price: float, tick: float) -> bool:
    """Exact decimal grid membership (no binary float epsilon)."""
    try:
        return Decimal(str(price)) % Decimal(str(tick)) == 0
    except (InvalidOperation, ValueError):
        return False


def prepare_plan(
    *,
    trading_date: str,
    strategy_id: str,
    session_id: str,
    instrument_id: str,
    exchange: str,
    symbol: str,
    ref_high: float,
    ref_low: float,
    tick_size: float | None,
    market_state_generation: int = 0,
    instrument_master_version: int = 0,
) -> ProtectionPlan:
    """Build the immutable protection plan with exact validation.

    INVALID outcomes (exact reasons, new entries blocked for the symbol):
    missing/non-positive tick size; REF HIGH or REF LOW off the tick grid
    (re-verify master + raw candle before trading this symbol);
    non-finite or non-positive reference values.
    """
    status, reason = "VALID", ""
    rh, rl = float(ref_high), float(ref_low)
    if not (rh > 0 and rl > 0) or rh < rl:
        status, reason = "INVALID", f"implausible REF range high={rh} low={rl}"
    elif tick_size is None or not float(tick_size) > 0:
        status, reason = "INVALID", "tick size unavailable for symbol"
    elif not _on_grid(rh, float(tick_size)):
        status, reason = "INVALID", f"REF HIGH {rh} off tick grid {tick_size}"
    elif not _on_grid(rl, float(tick_size)):
        status, reason = "INVALID", f"REF LOW {rl} off tick grid {tick_size}"
    return ProtectionPlan(
        trading_date=trading_date,
        strategy_id=strategy_id,
        session_id=session_id,
        instrument_id=instrument_id,
        exchange=exchange,
        symbol=symbol,
        ref_high=rh,
        ref_low=rl,
        tick_size=float(tick_size) if tick_size else None,
        protective_trigger=rh,
        validation_status=status,
        validation_reason=reason,
        market_state_generation=int(market_state_generation),
        instrument_master_version=int(instrument_master_version),
    )


__all__ = [
    "PROTECTION_PLAN_VERSION",
    "ProtectionPlan",
    "ProtectionState",
    "advance",
    "can_advance",
    "prepare_plan",
]
