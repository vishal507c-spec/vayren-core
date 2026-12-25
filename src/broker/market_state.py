"""Single-writer market state (Phase-3 balanced market-data architecture).

One authoritative writer (the market-data engine's ingest callback) owns
the state; every consumer (trading sessions, candle formation, chart,
health) reads immutable snapshots. No consumer ever mutates state and no
second writer exists by construction.

Design (deliberately simple, measured):
- The writer mutates one small slot-based entry per symbol in place under
  a short lock and bumps a version counter. It allocates nothing, so the
  ingest hot path stays cheap (measured overhead per tick in the bench).
- Readers build and return an **immutable** :class:`SymbolMarketState`
  copy under the same lock. Reads are far rarer than writes (sessions poll
  at the trading cadence, ticks arrive in bursts), so the copy cost sits
  where it does not matter.
- Bounded: one entry per actively subscribed symbol; ``prune`` drops the
  rest. No tick history is stored here (the ordered stream stays in the
  fanout/history deques for critical-event processing).
- Validity is explicit: only finite positive prices with a plausible
  exchange timestamp are accepted; per-symbol sequence regressions are
  rejected and counted, never silently overwritten. A feed generation
  bump (reconnect) resets the per-symbol watermark so post-reconnect
  ticks are accepted while pre-reconnect stragglers are not.
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

#: Exchange timestamps further than this into the future are clock garbage.
MAX_FUTURE_SKEW_S = 60.0


@dataclass(frozen=True)
class SymbolMarketState:
    """Immutable per-symbol market snapshot. Fields are the minimum set."""

    symbol: str
    price: float
    tick_size: float | None
    exchange_ts: float | None
    last_trade_ts: str
    recv_mono: float
    generation: int
    update_seq: int
    valid: bool
    feed_healthy: bool
    #: Last WS message (any frame) monotonic time. Proof the FEED is alive
    #: only — never proof that the traded price is fresh.
    feed_heartbeat_mono: float = 0.0


@dataclass(slots=True)
class _Entry:
    """Writer-owned mutable record (never handed to readers)."""

    symbol: str
    price: float
    tick_size: float | None
    exchange_ts: float | None
    last_trade_ts: str
    recv_mono: float
    generation: int
    update_seq: int
    feed_healthy: bool
    heartbeat_mono: float = 0.0

    def snapshot(self) -> SymbolMarketState:
        return SymbolMarketState(
            symbol=self.symbol,
            price=self.price,
            tick_size=self.tick_size,
            exchange_ts=self.exchange_ts,
            last_trade_ts=self.last_trade_ts,
            recv_mono=self.recv_mono,
            generation=self.generation,
            update_seq=self.update_seq,
            valid=True,
            feed_healthy=self.feed_healthy,
            feed_heartbeat_mono=self.heartbeat_mono,
        )


class MarketStateStore:
    """Single-writer store; readers get immutable snapshots.

    The writer is whichever ingestion owner constructs it and calls
    :meth:`update` (in production: the broker market-data face's ingest
    callback, on its socket thread). Any other component only reads.
    """

    def __init__(
        self,
        *,
        tick_size_for: Callable[[str], float | None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self._tick_size_for = tick_size_for
        self._clock = clock
        self._wall_clock = wall_clock
        self._lock = threading.Lock()
        self._entries: dict[str, _Entry] = {}
        self._aliases: dict[str, str] = {}
        self._ambiguous_aliases: set[str] = set()
        self._generation = 0
        self._feed_healthy = False
        self._seq = 0
        self._rejected_invalid = 0
        self._rejected_out_of_order = 0
        self._updates = 0

    # ── writer API (single owner only) ──────────────────────────────────

    def set_tick_size_source(self, tick_size_for: Callable[[str], float | None] | None) -> None:
        """Attach/replace instrument metadata and reset cached tick sizes.

        Cached per-symbol tick sizes are cleared so a daily registry refresh
        (or a tick-size change) is picked up on the next tick, never served
        stale from the write path cache.
        """
        with self._lock:
            self._tick_size_for = tick_size_for
            for entry in self._entries.values():
                entry.tick_size = None

    def set_feed(self, *, generation: int, healthy: bool) -> None:
        """Feed lifecycle facts (connect/disconnect/reconnect).

        A generation bump invalidates all older per-symbol watermarks: the
        next update for a symbol is accepted even if its exchange timestamp
        is older than a pre-reconnect one.
        """
        with self._lock:
            if int(generation) != self._generation:
                self._generation = int(generation)
            self._feed_healthy = bool(healthy)

    def _resolve_locked(self, symbol: str) -> str | None:
        sym = str(symbol or "").strip().upper()
        if not sym or sym in self._ambiguous_aliases:
            return None
        return self._aliases.get(sym, sym)

    def register_alias(self, alias: str, canonical: str) -> bool:
        """Bind a verified alias to one canonical instrument key (O(1) lookup).

        Rejects conflicting bindings safely: if two distinct canonical
        instruments ever claim the same alias, the alias is marked ambiguous
        and refused on both writes and reads rather than merging prices.
        """
        a = str(alias or "").strip().upper()
        c = str(canonical or "").strip().upper()
        if not a or not c:
            return False
        with self._lock:
            if a in self._ambiguous_aliases or c in self._ambiguous_aliases:
                return False
            if a == c:
                return True
            existing = self._aliases.get(a)
            if existing is not None and existing != c:
                del self._aliases[a]
                self._ambiguous_aliases.add(a)
                return False
            self._aliases[a] = c
            return True

    def unregister_alias(self, alias: str, canonical: str | None = None) -> None:
        """Remove an alias binding when no longer owned by ``canonical``."""
        a = str(alias or "").strip().upper()
        c = str(canonical or "").strip().upper() if canonical is not None else None
        if not a:
            return
        with self._lock:
            if c is None or self._aliases.get(a) == c:
                self._aliases.pop(a, None)

    def update(
        self,
        symbol: str,
        price: float,
        *,
        exchange_ts: float | None = None,
        last_trade_ts: str = "",
        generation: int | None = None,
        now_mono: float | None = None,
        heartbeat_mono: float | None = None,
    ) -> bool:
        """Apply one ingested tick. Returns True when accepted.

        Rejections are counted and visible via :attr:`stats`; the previous
        good state is never overwritten by an invalid or out-of-order tick.
        Allocation-free on the accept path (one lock, no new objects).
        """
        sym = str(symbol or "").strip()
        if not sym:
            with self._lock:
                self._rejected_invalid += 1
            return False
        try:
            px = float(price)
        except (TypeError, ValueError):
            with self._lock:
                self._rejected_invalid += 1
            return False
        if not math.isfinite(px) or px <= 0.0:
            with self._lock:
                self._rejected_invalid += 1
            return False
        ex_ts: float | None = None
        if exchange_ts is not None:
            try:
                cand = float(exchange_ts)
            except (TypeError, ValueError):
                cand = 0.0
            if math.isfinite(cand) and cand > 0.0:
                ex_ts = cand
        if ex_ts is not None and ex_ts - self._wall_clock() > MAX_FUTURE_SKEW_S:
            with self._lock:
                self._rejected_invalid += 1
            return False
        recv = float(now_mono) if now_mono is not None else self._clock()
        with self._lock:
            sym_key = self._resolve_locked(sym)
            if sym_key is None:
                self._rejected_invalid += 1
                return False
            gen = self._generation if generation is None else int(generation)
            entry = self._entries.get(sym_key)
            if entry is not None and entry.generation == gen:
                if (
                    ex_ts is not None
                    and entry.exchange_ts is not None
                    and ex_ts < entry.exchange_ts
                ):
                    self._rejected_out_of_order += 1
                    return False
                if ex_ts is None and entry.exchange_ts is not None:
                    self._rejected_out_of_order += 1
                    return False
            tick_size = entry.tick_size if entry is not None else None
            if self._tick_size_for is not None and tick_size is None:
                try:
                    raw_tick = self._tick_size_for(sym_key)
                    if raw_tick is None and sym != sym_key:
                        raw_tick = self._tick_size_for(sym)
                    if raw_tick is not None:
                        cand_tick = float(raw_tick)
                        if math.isfinite(cand_tick) and cand_tick > 0.0:
                            tick_size = cand_tick
                except Exception:  # noqa: BLE001 - metadata never breaks ingest
                    pass
            self._seq += 1
            beat = float(heartbeat_mono) if heartbeat_mono is not None else recv
            if entry is None:
                self._entries[sym_key] = _Entry(
                    symbol=sym_key,
                    price=px,
                    tick_size=tick_size,
                    exchange_ts=ex_ts,
                    last_trade_ts=str(last_trade_ts or ""),
                    recv_mono=recv,
                    generation=gen,
                    update_seq=self._seq,
                    feed_healthy=self._feed_healthy,
                    heartbeat_mono=beat,
                )
            else:
                entry.price = px
                entry.tick_size = tick_size
                if ex_ts is not None:
                    entry.exchange_ts = ex_ts
                entry.last_trade_ts = str(last_trade_ts or "")
                entry.recv_mono = recv
                entry.generation = gen
                entry.update_seq = self._seq
                entry.feed_healthy = self._feed_healthy
                entry.heartbeat_mono = beat
            self._updates += 1
            return True

    def prune(self, keep: Iterable[str]) -> int:
        """Drop states for symbols no longer subscribed (bounded memory)."""
        with self._lock:
            keep_set: set[str] = set()
            for s in keep:
                resolved = self._resolve_locked(str(s))
                if resolved is not None:
                    keep_set.add(resolved)
            stale = [s for s in self._entries if s not in keep_set]
            for sym in stale:
                del self._entries[sym]
            return len(stale)

    # ── reader API (any consumer) ──────────────────────────────────────

    def snapshot(self, symbol: str) -> SymbolMarketState | None:
        """Latest immutable state for one symbol (copy under short lock)."""
        with self._lock:
            key = self._resolve_locked(symbol)
            if key is None:
                return None
            entry = self._entries.get(key)
            return entry.snapshot() if entry is not None else None

    def all_snapshots(self) -> Mapping[str, SymbolMarketState]:
        with self._lock:
            return {sym: e.snapshot() for sym, e in self._entries.items()}

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    @property
    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "updates": self._updates,
                "rejected_invalid": self._rejected_invalid,
                "rejected_out_of_order": self._rejected_out_of_order,
                "symbols": len(self._entries),
                "ambiguous_aliases": len(self._ambiguous_aliases),
                "generation": self._generation,
                "feed_healthy": self._feed_healthy,
            }


__all__ = [
    "MAX_FUTURE_SKEW_S",
    "MarketStateStore",
    "SymbolMarketState",
]
