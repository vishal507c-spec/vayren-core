"""Priority-based, single-flight, resource-aware background backtest scheduler.

Supports P0 user selection ahead of speculative P1-P4 neighbor preloading,
cooperative cancellation via generation IDs, deduplication of identical
in-flight calculations, bounded queue size, clean shutdown, and lightweight
Windows/stdlib memory awareness. Strictly local: never calls broker APIs.
"""

from __future__ import annotations

import heapq
import threading
import time
from collections import Counter
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any

from app.services.memory_probe import available_memory_ratio

P0_SELECTED = 0
P1_RECENT = 1
P2_NEIGHBOR = 2
P3_FREQUENT = 3
P4_IDLE = 4


def select_preload_neighbors(
    watchlist: Sequence[str],
    selected_symbol: str,
    *,
    radius: int = 2,
) -> list[str]:
    """Return at most ``radius`` nearest neighbors in each direction (never all symbols)."""
    if not watchlist or radius <= 0:
        return []
    clean_sel = str(selected_symbol or "").strip().upper()
    norm = [str(s or "").strip().upper() for s in watchlist]
    try:
        idx = norm.index(clean_sel)
    except ValueError:
        return []
    out: list[str] = []
    seen: set[str] = {clean_sel}
    for offset in range(1, min(radius, 2) + 1):
        for cand_idx in (idx + offset, idx - offset):
            if 0 <= cand_idx < len(norm):
                sym = norm[cand_idx]
                if sym and sym not in seen:
                    seen.add(sym)
                    out.append(sym)
    return out


@dataclass
class _Flight:
    key: str
    priority: int
    generation: int
    done: threading.Event = field(default_factory=threading.Event)
    cancelled: bool = False
    value: Any = None
    error: BaseException | None = None


@dataclass(order=True)
class _QueuedTask:
    priority: int
    neg_generation: int
    seq: int
    flight: _Flight = field(compare=False)
    fn: Callable[[Callable[[], bool]], Any] = field(compare=False)
    on_done: Callable[[Any, BaseException | None, bool], None] | None = field(
        default=None, compare=False
    )


class BacktestScheduler:
    """Bounded priority worker pool with single-flight dedup and cancellation."""

    def __init__(
        self,
        *,
        max_workers: int = 2,
        max_queue: int = 32,
        min_free_ram_ratio: float = 0.10,
        rapid_burst_ms: float = 120.0,
        memory_probe: Callable[[], float | None] | None = None,
    ) -> None:
        self._max_workers = max(1, min(4, int(max_workers)))
        self._max_queue = max(2, int(max_queue))
        self._min_free_ram_ratio = float(min_free_ram_ratio)
        self._rapid_burst_ms = float(rapid_burst_ms)
        self._memory_probe = memory_probe if memory_probe is not None else available_memory_ratio
        self._lock = threading.Lock()
        self._cv = threading.Condition(self._lock)
        self._heap: list[_QueuedTask] = []
        self._flights: dict[str, _Flight] = {}
        self._seq = 0
        self._generation = 0
        self._last_p0_ts = 0.0
        self._shutdown = False
        self._access_counts: Counter[str] = Counter()
        self._workers: list[threading.Thread] = []
        # Observable counters for diagnostics and benchmarking.
        self.submitted = 0
        self.completed = 0
        self.deduped = 0
        self.cancelled = 0
        self.stale_rejected = 0
        self.throttled = 0

    def _ensure_workers_locked(self) -> None:
        if self._shutdown or self._workers:
            return
        for i in range(self._max_workers):
            t = threading.Thread(target=self._worker_loop, name=f"bt-worker-{i}", daemon=True)
            t.start()
            self._workers.append(t)

    def current_generation(self) -> int:
        with self._lock:
            return self._generation

    def bump_generation(self) -> int:
        """Advance request generation and cancel obsolete speculative queued tasks."""
        with self._cv:
            self._generation += 1
            self._last_p0_ts = time.monotonic()
            gen = self._generation
            for task in self._heap:
                if task.flight.generation < gen and not task.flight.cancelled:
                    task.flight.cancelled = True
                    self.cancelled += 1
                    task.flight.done.set()
                    self._flights.pop(task.flight.key, None)
            self._heap = [t for t in self._heap if not t.flight.cancelled]
            heapq.heapify(self._heap)
            return gen

    def submit(
        self,
        key: str,
        fn: Callable[[Callable[[], bool]], Any],
        *,
        priority: int = P0_SELECTED,
        generation: int | None = None,
        on_done: Callable[[Any, BaseException | None, bool], None] | None = None,
    ) -> tuple[_Flight | None, bool]:
        """Schedule work; returns ``(flight, is_new_flight)`` or ``(None, False)`` if throttled."""
        is_speculative = priority >= P2_NEIGHBOR
        if is_speculative:
            free_ratio = self._memory_probe()
            if free_ratio is not None and free_ratio < self._min_free_ram_ratio:
                with self._lock:
                    self.throttled += 1
                return None, False

        with self._cv:
            if self._shutdown:
                return None, False
            now = time.monotonic()
            if (
                is_speculative
                and self._last_p0_ts > 0.0
                and (now - self._last_p0_ts) * 1000.0 < self._rapid_burst_ms
            ):
                self.throttled += 1
                return None, False
            if priority == P0_SELECTED:
                self._last_p0_ts = now
                self._access_counts[key] += 1
            eff_gen = self._generation if generation is None else int(generation)
            if eff_gen < self._generation:
                self.stale_rejected += 1
                return None, False
            existing = self._flights.get(key)
            if existing is not None and not existing.cancelled:
                if priority < existing.priority:
                    existing.priority = priority
                if eff_gen > existing.generation:
                    existing.generation = eff_gen
                self.deduped += 1
                return existing, False
            # Bounded queue: drop lowest-priority queued speculative work if full.
            if len(self._heap) >= self._max_queue:
                if is_speculative:
                    self.throttled += 1
                    return None, False
                spec_idx = [i for i, t in enumerate(self._heap) if t.priority >= P2_NEIGHBOR]
                if spec_idx:
                    drop = max(spec_idx, key=lambda i: (self._heap[i].priority, self._heap[i].seq))
                    dropped = self._heap.pop(drop)
                    dropped.flight.cancelled = True
                    dropped.flight.done.set()
                    self._flights.pop(dropped.flight.key, None)
                    self.cancelled += 1
                    heapq.heapify(self._heap)
                else:
                    # Wait briefly or reject oldest non-P0
                    self.throttled += 1
                    return None, False

            self._ensure_workers_locked()
            flight = _Flight(key=key, priority=priority, generation=eff_gen)
            self._flights[key] = flight
            self._seq += 1
            task = _QueuedTask(
                priority=priority,
                neg_generation=-eff_gen,
                seq=self._seq,
                flight=flight,
                fn=fn,
                on_done=on_done,
            )
            heapq.heappush(self._heap, task)
            self.submitted += 1
            self._cv.notify()
            return flight, True

    def _worker_loop(self) -> None:
        while True:
            with self._cv:
                while not self._heap and not self._shutdown:
                    self._cv.wait()
                if self._shutdown and not self._heap:
                    return
                task = heapq.heappop(self._heap)
                flight = task.flight
                if flight.cancelled or (
                    flight.priority >= P2_NEIGHBOR and flight.generation < self._generation
                ):
                    flight.cancelled = True
                    self._flights.pop(flight.key, None)
                    flight.done.set()
                    self.cancelled += 1
                    continue

            def _is_cancelled(_f: _Flight = flight) -> bool:
                with self._lock:
                    return (
                        _f.cancelled
                        or self._shutdown
                        or (_f.priority >= P2_NEIGHBOR and _f.generation < self._generation)
                    )

            value: Any = None
            err: BaseException | None = None
            was_cancelled = _is_cancelled()
            if not was_cancelled:
                try:
                    value = task.fn(_is_cancelled)
                except BaseException as exc:  # noqa: BLE001 - isolate worker failure
                    err = exc
                was_cancelled = _is_cancelled()

            with self._cv:
                stale = flight.generation < self._generation and flight.priority >= P2_NEIGHBOR
                if was_cancelled or stale:
                    flight.cancelled = True
                    if stale:
                        self.stale_rejected += 1
                    else:
                        self.cancelled += 1
                else:
                    flight.value = value
                    flight.error = err
                    self.completed += 1
                self._flights.pop(flight.key, None)
                flight.done.set()

            if task.on_done is not None:
                with suppress(Exception):
                    task.on_done(value, err, was_cancelled or stale)

    def shutdown(self, *, wait: bool = True, timeout: float = 2.0) -> None:
        """Cancel queued speculative tasks and cleanly join all workers."""
        with self._cv:
            self._shutdown = True
            for task in self._heap:
                task.flight.cancelled = True
                task.flight.done.set()
                self._flights.pop(task.flight.key, None)
                self.cancelled += 1
            self._heap.clear()
            workers = list(self._workers)
            self._cv.notify_all()
        if wait:
            deadline = time.monotonic() + timeout
            for t in workers:
                remaining = max(0.0, deadline - time.monotonic())
                t.join(timeout=remaining)

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "submitted": self.submitted,
                "completed": self.completed,
                "deduped": self.deduped,
                "cancelled": self.cancelled,
                "stale_rejected": self.stale_rejected,
                "throttled": self.throttled,
                "queued": len(self._heap),
                "in_flight": len(self._flights),
                "workers": len(self._workers),
            }
