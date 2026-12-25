"""Broker-neutral market-data fan-out over one upstream connection.

A venue market-data face is often a *shared* object (``StaticPlugin`` returns
the same FYERS WebSocket adapter for every symbol). Its ``poll()`` was
destructive: whichever session polled first drained every quote, handed the
foreign symbols to its own candle builder, and those were discarded. With
22 sessions polling sequentially at 1 Hz, only the first symbol in the list
could ever receive ticks.

This module is the safe adapter for that shape. One upstream face is pumped
exactly once into a bounded append-only history; every consumer keeps an
independent cursor and reads only its subscribed symbols. Polling order is
therefore irrelevant, a slow consumer cannot steal or destroy another's
events, and overflow is counted per consumer instead of being silent.

Design constraints:

* no broker SDK or execution-domain imports — the face is duck-typed;
* one pump path, bounded memory, non-blocking ``poll``;
* per-consumer drop/lag counters and a machine-readable ``stats()``;
* the upstream is venue-owned: teardown unsubscribes and disconnects it, and
  only an explicitly owning fan-out may ``close()`` it.

A consumer is typically one symbol (the live service creates one candle
provider per symbol), but the API does not assume that.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from itertools import islice
from typing import Any

logger = logging.getLogger(__name__)


def _parse_strict_identity(s: str) -> tuple[str, str, str] | None:
    """Return ``(exchange, base, series)`` preserving exchange & non-EQ series.

    Never strips ``-BE``, ``-BZ``, ``-SM``, ``-ST``, ``-INDEX``, etc.
    An unsuffixed symbol defaults to series ``EQ`` only for plain cash tickers.
    """
    text = str(s or "").strip().upper()
    if not text:
        return None
    if ":" in text:
        exchange, _, ticker = text.partition(":")
        exchange = exchange.strip()
        ticker = ticker.strip()
        if not exchange or not ticker:
            return None
    else:
        exchange = ""
        ticker = text
    if ticker.endswith("-EQ") and len(ticker) > 3:
        return exchange, ticker[:-3], "EQ"
    if "-" in ticker:
        base, _, series = ticker.rpartition("-")
        return exchange, base, series
    return exchange, ticker, "EQ"


def _symbol_matches(subscribed: str, quote_symbol: str) -> bool:
    """Match exact identity or same-exchange ``BASE`` <-> ``BASE-EQ`` only.

    Never merges ``-EQ`` with ``-BE``/``-BZ``/``-SM``/``-ST`` or ``NSE`` with ``BSE``.
    """
    sub = str(subscribed or "").strip().upper()
    quo = str(quote_symbol or "").strip().upper()
    if not sub or not quo:
        return False
    if sub == quo:
        return True
    parsed_sub = _parse_strict_identity(sub)
    parsed_quo = _parse_strict_identity(quo)
    if parsed_sub is None or parsed_quo is None:
        return False
    s_ex, s_base, s_ser = parsed_sub
    q_ex, q_base, q_ser = parsed_quo
    if s_base != q_base or s_ser != q_ser:
        return False
    if s_ex and q_ex:
        return s_ex == q_ex
    # Bare (exchange-less) symbol matches NSE cash equity only.
    return (s_ex in ("", "NSE")) and (q_ex in ("", "NSE"))


@dataclass
class ConsumerState:
    """One consumer's independent position in the shared history."""

    consumer_id: str
    symbols: set[str] = field(default_factory=set)
    cursor: int = 0
    delivered: int = 0
    delivered_by_symbol: dict[str, int] = field(default_factory=dict)
    dropped: int = 0
    last_delivery_epoch: float | None = None
    last_drop_mono: float | None = None
    paused: bool = False


class MarketDataFanout:
    """Fan one destructively-polled market-data face out to N consumers."""

    def __init__(
        self,
        upstream: Any,
        *,
        max_buffer: int = 50_000,
        clock: Any = None,
        close_upstream_when_empty: bool = False,
    ) -> None:
        if max_buffer < 1:
            raise ValueError("max_buffer must be positive")
        self._upstream = upstream
        self._max_buffer = int(max_buffer)
        self._clock = clock or time.time
        # The face normally belongs to the venue registration (StaticPlugin
        # hands the same object to every run), not to this adapter. Tearing
        # down the fan-out must leave that face reusable; only an owner that
        # explicitly opts in may close it.
        self._close_upstream_when_empty = bool(close_upstream_when_empty)
        self._history: deque[tuple[int, dict[str, Any], float]] = deque(maxlen=self._max_buffer)
        self._seq = 0
        self._consumers: dict[str, ConsumerState] = {}
        self._state_lock = threading.RLock()
        self._pump_lock = threading.Lock()
        self._pump_errors = 0
        self._last_error = ""
        self._overflow_dropped = 0
        self._closed = False
        self._connected = False
        self._connect_lock = threading.Lock()
        self._last_reconnect_epoch = 0.0
        self._reconnect_lock = threading.Lock()
        # Bounded, symbol-scoped recovery. A global reconnect re-subscribes all
        # 22 names and cannot repair a single silent symbol; a stale symbol is
        # re-requested at most `_max_resubscribe_per_symbol` times with a
        # cooldown, so a venue fault can never produce a retry storm.
        self._resubscribe_epoch: dict[str, float] = {}
        self._resubscribe_attempts: dict[str, int] = {}
        self._resubscribe_cooldown_s = 60.0
        self._max_resubscribe_per_symbol = 3
        self._pump_thread: threading.Thread | None = None
        # Optional activity callback (event-driven wakeup): invoked from
        # the pump thread after new quotes are appended. Must be cheap and
        # non-blocking (e.g. set an Event); exceptions are suppressed.
        self._activity_callback: Any = None
        # Optional cross-process mirror (Phase-3 IPC): when set, every
        # pumped quote is also written to the shared-memory tick ring for
        # independent consumer processes (candle engine). Default None =
        # in-process distribution only, zero behavior change.
        self._ring_producer: Any = None
        # Wakeable pump sleep: the upstream face signals ingest activity
        # here, so the pump drains immediately instead of waiting out the
        # full poll interval. The interval stays as a heartbeat fallback.
        self._pump_wake = threading.Event()
        register = getattr(upstream, "set_activity_callback", None)
        if callable(register):
            with contextlib.suppress(Exception):
                register(self.wake_pump)

    def wake_pump(self) -> None:
        """Interrupt the pump sleep (called by the face on ingest)."""
        self._pump_wake.set()

    def set_activity_callback(self, callback: Any) -> None:
        self._activity_callback = callback

    def set_ring_producer(self, producer: Any) -> None:
        self._ring_producer = producer

    def start_background_pump(self, interval_s: float = 0.1) -> None:
        """Continuous pump of the upstream face into the shared history.

        Without this, history only advances when a consumer polls — the
        BoundedHistoryParser overlay of our previous cost (MARKET_QUEUE_
        OVERFLOW). With it, the venue-side deques drain at a fixed cadence
        while sessions poll independently on their own timeline.
        """
        interval_s = max(0.05, float(interval_s or 0.1))
        with self._state_lock:
            if self._closed or self._pump_thread is not None:
                return
            thread = threading.Thread(
                target=self._pump_loop,
                args=(interval_s,),
                daemon=True,
                name="md-fanout-pump",
            )
            self._pump_thread = thread
        thread.start()

    def _pump_loop(self, interval_s: float) -> None:
        while True:
            with self._state_lock:
                if self._closed:
                    return
            with contextlib.suppress(Exception):
                self._pump()
            if self._pump_wake.wait(timeout=interval_s):
                self._pump_wake.clear()

    # ── consumer lifecycle ──────────────────────────────────────────────

    def subscription(
        self, consumer_id: str, symbols: tuple[str, ...] = ()
    ) -> MarketDataSubscription:
        """Create one independent consumer view over the shared stream."""
        if not consumer_id:
            raise ValueError("consumer_id must be non-empty")
        with self._state_lock:
            if self._closed:
                raise RuntimeError("fan-out is closed")
            if consumer_id not in self._consumers:
                self._consumers[consumer_id] = ConsumerState(
                    consumer_id=consumer_id,
                    cursor=self._seq,
                )
        # Symbols supplied at creation must still be forwarded upstream. The
        # old code pre-populated ``state.symbols`` here, so ``subscribe()``
        # below computed an empty delta and the shared face was never told to
        # subscribe at all.
        if symbols:
            self.subscribe(consumer_id, symbols)
        return MarketDataSubscription(self, consumer_id)

    def subscriptions_batch(
        self, consumer_specs: list[tuple[str, tuple[str, ...]]]
    ) -> dict[str, MarketDataSubscription]:
        """Create multiple subscriptions and issue AT MOST ONE upstream subscribe call."""
        result: dict[str, MarketDataSubscription] = {}
        with self._state_lock:
            if self._closed:
                raise RuntimeError("fan-out is closed")
            before = set().union(*(c.symbols for c in self._consumers.values()))
            for consumer_id, symbols in consumer_specs:
                if not consumer_id:
                    raise ValueError("consumer_id must be non-empty")
                if consumer_id not in self._consumers:
                    self._consumers[consumer_id] = ConsumerState(
                        consumer_id=consumer_id,
                        cursor=self._seq,
                    )
                self._consumers[consumer_id].symbols.update(symbols)
                result[consumer_id] = MarketDataSubscription(self, consumer_id)
            after = set().union(*(c.symbols for c in self._consumers.values()))
            needed = tuple(sorted(after - before))
        if needed:
            self._call_upstream("subscribe", needed)
        return result

    def consumer(self, consumer_id: str) -> ConsumerState:
        with self._state_lock:
            try:
                return self._consumers[consumer_id]
            except KeyError as exc:
                raise KeyError(f"unknown market-data consumer: {consumer_id}") from exc

    def remove_consumer(self, consumer_id: str) -> None:
        """Detach one consumer; stop the shared transport when none remain."""
        should_close = False
        with self._state_lock:
            state = self._consumers.pop(consumer_id, None)
            if state is None:
                return
            still_used = set().union(*(c.symbols for c in self._consumers.values()))
            released = tuple(sorted(state.symbols - still_used))
            should_close = not self._consumers
        if released:
            self._call_upstream("unsubscribe", released)
        if should_close:
            self.close()

    # ── upstream connection ─────────────────────────────────────────────

    def connect(self) -> None:
        """Connect the shared upstream once (idempotent at this layer).

        Unlike teardown calls, a connect failure is propagated: the feed
        provider must fail closed instead of believing it holds a live
        socket because a fan-out swallowed the venue's exception.
        """
        with self._connect_lock:
            with self._state_lock:
                if self._closed:
                    raise RuntimeError("fan-out is closed")
                already = self._connected
                self._connected = True
            if not already:
                try:
                    self._call_upstream_strict("connect")
                except Exception:
                    with self._state_lock:
                        self._connected = False
                    raise

    def disconnect(self) -> None:
        """Disconnect the shared upstream (operator/session teardown)."""
        with self._state_lock:
            self._connected = False
        self._call_upstream("disconnect")

    def pause(self, consumer_id: str) -> None:
        """Pause one consumer without touching any other consumer or the socket."""
        with self._state_lock:
            state = self._consumers.get(consumer_id)
            if state is not None:
                state.paused = True

    def resume(self, consumer_id: str) -> None:
        """Resume one consumer at the live head, without replaying its pause gap.

        Market data is perishable: a consumer that was paused through a
        reconnect must not receive quotes from before the pause as if they
        were current. The skipped rows stay in the shared history for other
        consumers and are counted as lag for this one.
        """
        with self._state_lock:
            state = self._consumers.get(consumer_id)
            if state is None:
                raise KeyError(f"unknown market-data consumer: {consumer_id}")
            target = self._history[-1][0] if self._history else self._seq
            if state.cursor < target:
                state.dropped += target - state.cursor
                state.cursor = target
            state.paused = False

    def reconnect(self) -> None:
        """Single-flight explicit recovery; rapid per-consumer calls coalesce.

        A failed upstream reconnect is reported to the caller and resets the
        coalescing window so the next session can genuinely retry instead of
        being told a socket is live when it is not.
        """
        with self._reconnect_lock:
            now = time.monotonic()
            if now - self._last_reconnect_epoch < 1.0:
                return
            self._last_reconnect_epoch = now
            try:
                self._call_upstream_strict("reconnect")
            except Exception as exc:
                self._last_reconnect_epoch = 0.0
                with self._state_lock:
                    self._connected = False
                    self._last_error = f"upstream reconnect failed: {exc}"
                raise
            self._last_reconnect_epoch = time.monotonic()
        with self._state_lock:
            self._connected = True
            self._last_error = ""

    def close(self, disconnect_upstream: bool = True) -> None:
        """Release every cursor and optionally stop the shared transport.

        Symbols this fan-out subscribed are released first, so a venue-owned
        face is clean for the next run. By default the face is disconnected,
        not closed: a StaticPlugin hands the same object to the next START.
        Pass disconnect_upstream=False to release consumer subscriptions while
        leaving the upstream transport connected for immediate reuse.
        """
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
            self._connected = False
            symbols = (
                sorted(set().union(*(state.symbols for state in self._consumers.values())))
                if self._consumers
                else []
            )
            self._consumers.clear()
            self._history.clear()
        # The background pump may be inside upstream.poll() right now. Wait
        # for that drain to finish before unsubscribing/disconnecting the
        # venue-owned face, so teardown can never race a live poll.
        with self._pump_lock:
            pass
        if symbols:
            self._call_upstream("unsubscribe", tuple(symbols))
        if self._close_upstream_when_empty:
            self._call_upstream("close")
        elif disconnect_upstream:
            self._call_upstream("disconnect")

    # ── subscriptions ───────────────────────────────────────────────────

    def subscribe(self, consumer_id: str, symbols: tuple[str, ...]) -> None:
        """Subscribe one consumer and forward only newly needed upstream symbols."""
        with self._state_lock:
            state = self._consumers.get(consumer_id)
            if state is None:
                raise KeyError(f"unknown market-data consumer: {consumer_id}")
            before = set().union(*(c.symbols for c in self._consumers.values()))
            state.symbols.update(symbols)
            after = set().union(*(c.symbols for c in self._consumers.values()))
            needed = tuple(sorted(after - before))
        if needed:
            self._call_upstream("subscribe", needed)

    def unsubscribe(self, consumer_id: str, symbols: tuple[str, ...]) -> None:
        """Remove symbols from one consumer; drop upstream only when unneeded."""
        with self._state_lock:
            state = self._consumers.get(consumer_id)
            if state is None:
                return
            state.symbols.difference_update(symbols)
            still_used = set().union(*(c.symbols for c in self._consumers.values()))
            released = tuple(sorted(set(symbols) - still_used))
        if released:
            self._call_upstream("unsubscribe", released)

    # ── delivery ────────────────────────────────────────────────────────

    def _prune_consumed_locked(self) -> None:
        """Drop history every active cursor has advanced past.

        Paused consumers are excluded: ``resume()`` fast-forwards them and
        counts their gap, so they must not pin the shared buffer forever.
        With no active consumer the buffer legitimately accumulates and
        real overflow is still reported.
        """
        cursors = [s.cursor for s in self._consumers.values() if not s.paused]
        if not cursors or not self._history:
            return
        floor = min(cursors)
        while self._history and self._history[0][0] <= floor:
            self._history.popleft()

    def poll(self, consumer_id: str) -> tuple[dict[str, Any], ...]:
        """Pump the upstream once, then return only this consumer's new quotes."""
        self._pump()
        with self._state_lock:
            state = self._consumers.get(consumer_id)
            if state is None or state.paused:
                return ()
            oldest_seq = self._history[0][0] if self._history else self._seq + 1
            if state.cursor < oldest_seq - 1:
                missed = oldest_seq - 1 - state.cursor
                state.dropped += missed
                state.last_drop_mono = time.monotonic()
                state.cursor = oldest_seq - 1
            quotes: list[dict[str, Any]] = []
            # Index-sliced read: history seqs are consecutive, so this
            # consumer's window starts at a computable deque offset instead
            # of scanning the whole 50k buffer on every poll (Phase-1 audit:
            # per-poll O(buffer) scan measured ~4.3ms; sliced read visits
            # only this consumer's undelivered tail).
            start_idx = max(0, state.cursor - (oldest_seq - 1))
            for seq, quote, received_at in islice(self._history, start_idx, None):
                if seq <= state.cursor:
                    continue
                symbol = str(quote.get("symbol", "") or "")
                if any(_symbol_matches(wanted, symbol) for wanted in state.symbols):
                    quotes.append(quote)
                    state.delivered += 1
                    state.delivered_by_symbol[symbol] = state.delivered_by_symbol.get(symbol, 0) + 1
                    state.last_delivery_epoch = received_at
                state.cursor = seq
            if self._history:
                state.cursor = max(state.cursor, self._history[-1][0])
            self._prune_consumed_locked()
            return tuple(quotes)

    def _pump(self) -> None:
        """One non-blocking drain of the upstream, appended to shared history."""
        with self._pump_lock:
            with self._state_lock:
                if self._closed:
                    return
            try:
                quotes = self._upstream.poll() or ()
            except Exception as exc:  # noqa: BLE001 - upstream is untrusted
                with self._state_lock:
                    self._pump_errors += 1
                    self._last_error = f"upstream poll failed: {exc}"
                return
            if not quotes:
                return
            received_at = self._clock()
            with self._state_lock:
                if self._closed:
                    return
                self._prune_consumed_locked()
                for quote in quotes:
                    if not isinstance(quote, dict):
                        continue
                    if len(self._history) >= self._max_buffer:
                        self._overflow_dropped += 1
                    self._seq += 1
                    self._history.append((self._seq, quote, received_at))
            ring = self._ring_producer
            if ring is not None:
                for quote in quotes:
                    if not isinstance(quote, dict):
                        continue
                    with contextlib.suppress(Exception):
                        exch = quote.get("exchange_timestamp")
                        ring.write(
                            str(quote.get("symbol", "") or ""),
                            float(quote.get("price") or 0.0),
                            float(quote.get("volume") or 0.0),
                            int(float(exch)) if exch else int(received_at),
                            flags=1 if quote.get("volume_kind") == "cumulative_day" else 0,
                        )
            callback = self._activity_callback
            if callback is not None:
                with contextlib.suppress(Exception):
                    callback()

    # ── health / observability ──────────────────────────────────────────

    def health(self) -> tuple[bool, str]:
        """Upstream transport health only; candle freshness stays downstream."""
        try:
            return self._upstream.health()
        except Exception as exc:  # noqa: BLE001
            return False, f"upstream health failed: {exc}"

    def market_snapshot(self, symbol: str) -> Any:
        """Latest market state from the upstream single-writer store.

        None when the upstream face exposes no market state (replay,
        SQLite and test faces) — callers must treat that as "capability
        absent", not as stale data.
        """
        snapshot = getattr(self._upstream, "market_snapshot", None)
        if not callable(snapshot):
            return None
        try:
            return snapshot(symbol)
        except Exception:  # noqa: BLE001 - readers never break on state errors
            return None

    @property
    def upstream_overflow_dropped(self) -> int:
        """Venue-side tick drops, proxied for downstream fail-closed gates."""
        try:
            return max(0, int(getattr(self._upstream, "overflow_dropped", 0) or 0))
        except (TypeError, ValueError):
            return 0

    def per_symbol_stats(self) -> dict[str, dict[str, Any]]:
        """Delivered-tick evidence keyed by the configured symbol.

        Aggregated across consumers: a symbol with a consumer but zero
        deliveries is the exact condition that produced 0 candles on 27-Nov.
        """
        with self._state_lock:
            rows: dict[str, dict[str, Any]] = {}
            for state in self._consumers.values():
                for wanted in state.symbols:
                    key = str(wanted)
                    row = rows.setdefault(
                        key,
                        {"delivered": 0, "consumers": 0, "last_delivery_epoch": None},
                    )
                    row["consumers"] += 1
                    for received_symbol, count in state.delivered_by_symbol.items():
                        if _symbol_matches(key, received_symbol):
                            row["delivered"] += int(count)
                    epoch = state.last_delivery_epoch
                    if epoch is not None and (
                        row["last_delivery_epoch"] is None or epoch > row["last_delivery_epoch"]
                    ):
                        row["last_delivery_epoch"] = epoch
            return rows

    def upstream_diagnostics(self) -> dict[str, Any]:
        """Vendor raw/decoded counters when the upstream exposes them."""
        fn = getattr(self._upstream, "diagnostics", None)
        if not callable(fn):
            return {}
        try:
            result = fn()
        except Exception as exc:  # noqa: BLE001 - diagnostics must never break a snapshot
            return {"error": f"{type(exc).__name__}: {exc}"}
        return result if isinstance(result, dict) else {}

    def resubscribe_stale(
        self, symbols: tuple[str, ...], now_epoch: float | None = None
    ) -> list[str]:
        """Re-request ONLY stale symbols, bounded by cooldown + attempt cap.

        Returns the symbols actually re-requested. It never replays history or
        synthesizes ticks, so no duplicate candle or retroactive signal can be
        produced by a recovery.
        """
        now = now_epoch if now_epoch is not None else self._clock()
        due: list[str] = []
        with self._state_lock:
            for sym in symbols:
                key = str(sym)
                attempts = int(self._resubscribe_attempts.get(key, 0))
                if attempts >= self._max_resubscribe_per_symbol:
                    continue
                last = self._resubscribe_epoch.get(key, 0.0)
                if now - last < self._resubscribe_cooldown_s:
                    continue
                self._resubscribe_epoch[key] = now
                self._resubscribe_attempts[key] = attempts + 1
                due.append(key)
        if due:
            logger.warning(
                "MARKET_STALE_RESUBSCRIBE symbols=%s attempts=%s",
                due,
                [self._resubscribe_attempts[s] for s in due],
            )
            self._call_upstream("subscribe", tuple(due))
        return due

    def stats(self) -> dict[str, Any]:
        """Machine-readable delivery/lag counters for the live snapshot."""
        with self._state_lock:
            consumers = {
                cid: {
                    "symbols": sorted(state.symbols),
                    "cursor": state.cursor,
                    "delivered": state.delivered,
                    "dropped": state.dropped,
                    "last_drop_mono": state.last_drop_mono,
                    "paused": state.paused,
                    "last_delivery_epoch": state.last_delivery_epoch,
                }
                for cid, state in self._consumers.items()
            }
            return {
                "published": self._seq,
                "buffer_depth": len(self._history),
                "max_buffer": self._max_buffer,
                "overflow_dropped": self._overflow_dropped,
                "upstream_overflow_dropped": self.upstream_overflow_dropped,
                "pump_errors": self._pump_errors,
                "last_error": self._last_error,
                "closed": self._closed,
                "consumers": consumers,
            }

    def _call_upstream(self, method: str, *args: Any) -> None:
        try:
            self._call_upstream_strict(method, *args)
        except Exception as exc:  # noqa: BLE001 - never let teardown crash a session
            with self._state_lock:
                self._last_error = f"upstream {method} failed: {exc}"
            logger.warning("MARKET_FANOUT_UPSTREAM_%s_FAILED reason=%s", method.upper(), exc)

    def _call_upstream_strict(self, method: str, *args: Any) -> None:
        fn = getattr(self._upstream, method, None)
        if not callable(fn):
            return
        if method in ("subscribe", "unsubscribe"):
            try:
                fn(*args, owner=f"fanout:{id(self)}")
                return
            except TypeError:
                pass
        fn(*args)


class MarketDataSubscription:
    """One consumer's face-shaped view; safe to hand to a feed provider."""

    def __init__(self, fanout: MarketDataFanout, consumer_id: str) -> None:
        self._fanout = fanout
        self.consumer_id = consumer_id
        self._closed = False
        self._removed = False

    @property
    def name(self) -> str:
        return f"fanout:{getattr(self._fanout._upstream, 'name', 'market-data')}"

    @property
    def capabilities(self) -> tuple[str, ...]:
        return tuple(getattr(self._fanout._upstream, "capabilities", ()))

    @property
    def state(self) -> str:
        return str(getattr(self._fanout._upstream, "state", ""))

    def connect(self) -> None:
        self._fanout.connect()

    def subscribe(self, symbols: tuple[str, ...]) -> None:
        self._fanout.subscribe(self.consumer_id, symbols)

    def unsubscribe(self, symbols: tuple[str, ...]) -> None:
        self._fanout.unsubscribe(self.consumer_id, symbols)

    def poll(self) -> tuple[dict[str, Any], ...]:
        return self._fanout.poll(self.consumer_id)

    def health(self) -> tuple[bool, str]:
        return self._fanout.health()

    @property
    def overflow_dropped(self) -> int:
        """Venue drops seen by BrokerFeedProvider's fail-closed order gate."""
        return self._fanout.upstream_overflow_dropped

    @property
    def consumer_dropped(self) -> int:
        """Ticks THIS consumer missed (its own cursor gap since subscribe)."""
        with self._fanout._state_lock:
            state = self._fanout._consumers.get(self.consumer_id)
            return int(state.dropped) if state is not None else 0

    @property
    def last_drop_mono(self) -> float | None:
        """Monotonic time of this consumer's most recent counted gap."""
        with self._fanout._state_lock:
            state = self._fanout._consumers.get(self.consumer_id)
            return state.last_drop_mono if state is not None else None

    def market_snapshot(self, symbol: str) -> Any:
        """Read-only latest market state (single-writer store on the face).

        Returns None when the upstream face has no market-state store
        (replay/SQLite/test faces), so callers can distinguish "no
        capability" from "no data yet for this symbol".
        """
        return self._fanout.market_snapshot(symbol)

    def disconnect(self) -> None:
        """Pause this consumer without disconnecting every other consumer."""
        self._closed = True
        self._fanout.pause(self.consumer_id)

    def reconnect(self) -> None:
        if self._removed:
            raise RuntimeError("market-data subscription is closed")
        self._closed = False
        self._fanout.resume(self.consumer_id)
        self._fanout.reconnect()

    def close(self) -> None:
        if self._removed:
            return
        self._removed = True
        self._closed = True
        self._fanout.remove_consumer(self.consumer_id)

    def stats(self) -> dict[str, Any]:
        return self._fanout.stats()

    def __repr__(self) -> str:
        return f"MarketDataSubscription({self.consumer_id!r})"
