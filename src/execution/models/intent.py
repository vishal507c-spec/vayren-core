"""Execution intent chain — signal → intent → plan. All frozen and traceable."""

from __future__ import annotations

from dataclasses import dataclass

from execution.native_execution import native_intent_id


@dataclass(frozen=True)
class StrategySignal:
    """A strategy decision normalized for the live pipeline.

    Built from a backtest-compatible :class:`Signal` plus live context, so
    the same strategy code feeds both paths without modification.
    """

    signal_id: str
    strategy_id: str
    strategy_version: str
    timestamp: str
    event_seq: int
    symbol: str
    side: str  # "BUY" or "SELL"
    price: float  # reference price at signal time
    stop_loss: float | None = None
    take_profit: float | None = None
    reason: str = ""
    confidence: float = 1.0


def make_intent_id(strategy_id: str, strategy_version: str, event_seq: int, intent_seq: int) -> str:
    """Deterministic idempotency key: same input events always yield same ids.

    The key's spelling is the Rust kernel's (`execution::make_intent_id`);
    this asks for the string, it does not format it.
    """
    return native_intent_id(strategy_id, strategy_version, event_seq, intent_seq)


def make_session_intent_id(
    strategy_id: str,
    strategy_version: str,
    session_date: str,
    event_seq: int,
    intent_seq: int,
    symbol: str = "",
) -> str:
    """Session- and symbol-qualified idempotency key for a strategy intent.

    The session date (and optional instrument symbol) are appended as suffixes
    so the first ``:``-segment remains the strategy id (``strategy_of_intent``
    in Python and Rust both read it), while multi-symbol sibling sessions
    sharing one broker adapter never collide on identical order tags.
    Empty ``session_date`` and empty ``symbol`` returns the legacy id.
    """
    base = make_intent_id(strategy_id, strategy_version, event_seq, intent_seq)
    stamp = str(session_date or "").replace("-", "").strip()
    clean_sym = str(symbol or "").strip().upper()
    parts = [base]
    if stamp:
        parts.append(stamp)
    if clean_sym:
        parts.append(clean_sym)
    return ":".join(parts)


@dataclass(frozen=True)
class ExecutionIntent:
    """What the strategy wants, before risk has spoken. Never an order yet."""

    intent_id: str
    strategy_id: str
    strategy_version: str
    signal_id: str
    timestamp: str
    event_seq: int
    symbol: str
    side: str  # "BUY" or "SELL"
    target_position_qty: float  # signed desired end state
    quantity: float  # absolute policed quantity to trade now
    urgency: str = "normal"  # patient | normal | urgent
    preferred_order_type: str = "MARKET"  # MARKET | LIMIT
    reason: str = ""
    confidence: float = 1.0
