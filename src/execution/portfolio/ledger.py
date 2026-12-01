"""Position ledger — fills in, positions and PnL out. Deterministic."""

from __future__ import annotations

from typing import Any

from execution.models.order import Fill
from execution.models.position import AccountSnapshot, Position
from execution.native_execution import (
    native_ledger_apply_fill,
    native_ledger_snapshot,
    native_position_state,
)


class PositionLedger:
    """Execution-owned book. One writer (the session); no shared state."""

    def __init__(self, starting_capital: float) -> None:
        if starting_capital <= 0:
            raise ValueError("starting capital must be positive")
        self._starting_capital = float(starting_capital)
        self._positions: dict[str, Position] = {}
        self._realized: dict[str, float] = {}
        self._day_pnl = 0.0
        self._seen_fill_ids: set[str] = set()

    def apply_fill(self, fill: Fill, *, fill_id: str = "") -> Position:
        """Fold a fill into the ledger once per ``fill_id``; returns the updated position."""
        dedup_key = str(fill_id or getattr(fill, "fill_id", "") or "").strip()
        if dedup_key and dedup_key in self._seen_fill_ids:
            return self.position(fill.symbol)
        pos = self._positions.get(fill.symbol, Position(symbol=fill.symbol))
        new_qty, avg_price, realized_pnl, pnl_delta = native_ledger_apply_fill(
            pos.quantity,
            pos.avg_price,
            pos.realized_pnl,
            fill.side,
            fill.fill_qty,
            fill.fill_price,
            fill.commission,
        )
        if dedup_key:
            self._seen_fill_ids.add(dedup_key)
        if pnl_delta != 0.0:
            self._realized[fill.symbol] = self._realized.get(fill.symbol, 0.0) + pnl_delta
            self._day_pnl += pnl_delta
        updated = Position(
            symbol=fill.symbol,
            quantity=new_qty,
            avg_price=avg_price,
            realized_pnl=realized_pnl,
        )
        if updated.flat:
            self._positions.pop(fill.symbol, None)
        else:
            self._positions[fill.symbol] = updated
        return self._positions.get(fill.symbol, updated)

    def export_seen_fill_ids(self) -> tuple[str, ...]:
        """Return persisted broker fill identifiers already applied to the ledger."""
        return tuple(sorted(self._seen_fill_ids))

    def restore_seen_fill_ids(self, fill_ids: Any) -> None:
        """Restore persisted broker fill identifiers after restart/recovery."""
        if not isinstance(fill_ids, (list, tuple, set)):
            return
        for item in fill_ids:
            text = str(item or "").strip()
            if text:
                self._seen_fill_ids.add(text)

    def export_pnl_state(self) -> tuple[dict[str, float], float]:
        """Export per-symbol realized PnL and day PnL for same-day recovery."""
        return (dict(self._realized), float(self._day_pnl))

    def restore_pnl_state(self, realized_by_symbol: Any, day_pnl: Any) -> None:
        """Restore same-day realized PnL counters without altering fill dedup."""
        if isinstance(realized_by_symbol, dict):
            self._realized = {
                str(k): float(v)
                for k, v in realized_by_symbol.items()
                if k and isinstance(v, (int, float))
            }
        try:
            if day_pnl is not None:
                self._day_pnl = float(day_pnl)
        except (TypeError, ValueError):
            pass

    def position(self, symbol: str) -> Position:
        return self._positions.get(symbol, Position(symbol=symbol))

    def all_positions(self) -> tuple[Position, ...]:
        return tuple(self._positions.values())

    def adopt_position(self, pos: Position | Any) -> None:
        """Adopt authoritative position from broker truth (self-healing)."""
        if not isinstance(pos, Position):
            pos = Position(
                symbol=str(getattr(pos, "symbol", "")),
                quantity=float(getattr(pos, "quantity", 0.0)),
                avg_price=float(getattr(pos, "avg_price", 0.0)),
            )
        if pos.flat:
            self._positions.pop(pos.symbol, None)
        else:
            self._positions[pos.symbol] = pos

    def reseed_capital(self, total_equity: float) -> bool:
        """Adopt the venue's own cash truth as the ledger basis.

        Allowed ONLY while the book is fully flat: with open positions the
        venue number mixes margin into the reading, so adopting it would
        double-count. On success the realized/day-PnL accumulators reset —
        they are folded into the new basis, otherwise equity would count
        them twice. Returns ``False`` (and changes nothing) otherwise.
        """
        equity = float(total_equity)
        if not equity > 0.0 or any(not p.flat for p in self._positions.values()):
            return False
        self._starting_capital = equity
        self._realized.clear()
        self._day_pnl = 0.0
        return True

    def adopt_positions(self, positions: list[Position] | tuple[Position, ...]) -> None:
        """Reset and replace all positions with authoritative broker positions."""
        self._positions.clear()
        for p in positions:
            if not p.flat:
                self._positions[p.symbol] = p

    def clear_positions(self) -> None:
        """Clear all active positions."""
        self._positions.clear()

    def snapshot(self, marks: dict[str, float] | None = None) -> AccountSnapshot:
        """Account view: starting capital + realized + unrealized at marks."""
        marks = marks or {}
        pos_tuples = [
            (p.quantity, p.avg_price, marks.get(p.symbol, p.avg_price))
            for p in self._positions.values()
        ]
        realized = sum(self._realized.values())
        equity, available, day_pnl = native_ledger_snapshot(
            self._starting_capital,
            realized,
            self._day_pnl,
            pos_tuples,
        )
        return AccountSnapshot(equity=equity, available_capital=available, day_pnl=day_pnl)

    def strategy_state_for(self, symbol: str) -> tuple[float, str | None, float | None]:
        """(signed qty, side, avg entry) for BarView position state."""
        pos = self.position(symbol)
        flat, side = native_position_state(pos.quantity)
        if flat:
            return 0.0, None, None
        return pos.quantity, side, pos.avg_price
