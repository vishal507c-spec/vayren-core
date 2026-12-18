"""Application-level observable primitives for services (Signal, WorkerThread, IntervalTimer).

Provides Qt-free, stdlib-only thread marshalling and observable signals:
- :class:`Signal` — observable descriptor with connect/disconnect/emit;
- :class:`WorkerThread` — restartable background worker thread;
- :class:`IntervalTimer` — periodic timer with main-thread event delivery;
- :func:`pump_events` — processes queued cross-thread signal emissions.
"""

from __future__ import annotations

import contextlib
import logging
import queue
import threading
import weakref
from collections.abc import Callable
from typing import Any

logger = logging.getLogger("app.observable")

_MAIN_THREAD = threading.main_thread()
_QUEUE: queue.SimpleQueue = queue.SimpleQueue()
_BOUND_ATTR = "__vayren_observable_bound__"
_FALLBACK_STORES: weakref.WeakKeyDictionary[Any, dict[str, Any]] = weakref.WeakKeyDictionary()


def _is_main_thread() -> bool:
    """True when called from the process main thread (the UI thread)."""
    return threading.current_thread() is _MAIN_THREAD


def _invoke(handlers: tuple[Callable[..., Any], ...], args: tuple[Any, ...]) -> None:
    """Run handlers in order; one failing handler never stops the others."""
    for handler in handlers:
        try:
            handler(*args)
        except Exception:  # noqa: BLE001
            logger.exception("observable handler raised; continuing")


def _bound_store(instance: Any) -> dict[str, Any]:
    """Per-instance store for bound signals."""
    try:
        instance_dict = instance.__dict__
    except Exception:  # pragma: no cover
        return _FALLBACK_STORES.setdefault(instance, {})
    store = instance_dict.get(_BOUND_ATTR)
    if store is None:
        store = {}
        instance_dict[_BOUND_ATTR] = store
    return store


class _BoundSignal:
    """The per-instance handler list behind one :class:`Signal`."""

    __slots__ = ("_handlers", "_lock")

    def __init__(self) -> None:
        self._handlers: list[Callable[..., Any]] = []
        self._lock = threading.Lock()

    def connect(self, handler: Callable[..., Any]) -> None:
        """Subscribe ``handler``; duplicate connects are ignored."""
        if handler is None:
            return
        with self._lock:
            if handler not in self._handlers:
                self._handlers.append(handler)

    def disconnect(self, handler: Callable[..., Any]) -> None:
        """Unsubscribe ``handler``; unknown handlers are a no-op."""
        with self._lock, contextlib.suppress(ValueError):
            self._handlers.remove(handler)

    def emit(self, *args: Any) -> None:
        """Deliver ``args`` to every connected handler."""
        with self._lock:
            handlers = tuple(self._handlers)
        if not handlers:
            return
        if _is_main_thread():
            _invoke(handlers, args)
        else:
            _QUEUE.put((handlers, args))

    @property
    def connected(self) -> int:
        with self._lock:
            return len(self._handlers)


class Signal:
    """Class-level observable (descriptor) with connect/emit semantics."""

    __slots__ = ("_types", "_key", "_name")

    def __init__(self, *types: type) -> None:
        self._types = tuple(types)
        self._name = "signal"
        self._key = f"signal_{id(self)}"

    def __set_name__(self, owner: type, name: str) -> None:
        self._name = f"{owner.__name__}.{name}"
        self._key = f"signal:{owner.__qualname__}:{name}"

    def __get__(self, instance: Any, owner: type | None = None) -> Any:
        if instance is None:
            return self
        store = _bound_store(instance)
        bound = store.get(self._key)
        if bound is None:
            bound = _BoundSignal()
            store[self._key] = bound
        return bound


class WorkerThread:
    """Managed worker thread with restart semantics."""

    def __init__(self) -> None:
        self._thread: threading.Thread | None = None

    def run(self) -> None:
        """Thread body — subclasses override this."""
        raise NotImplementedError("WorkerThread subclasses must override run()")

    def start(self) -> None:
        """Run this worker's body on a fresh thread (no-op while running)."""
        existing = self._thread
        if existing is not None and existing.is_alive():
            return
        self._thread = threading.Thread(
            target=self._run_guard,
            name=type(self).__name__,
            daemon=True,
        )
        self._thread.start()

    def _run_guard(self) -> None:
        try:
            self.run()
        except Exception:  # noqa: BLE001
            logger.exception("%s run() raised; thread ending", type(self).__name__)

    def is_running(self) -> bool:
        """True while the worker thread is alive."""
        thread = self._thread
        return thread is not None and thread.is_alive()

    def wait(self, timeout_ms: int) -> bool:
        """Join the worker thread; True when it finished within the timeout."""
        thread = self._thread
        if thread is None:
            return True
        thread.join(timeout_ms / 1000.0)
        return not thread.is_alive()


class IntervalTimer:
    """Repeating timer with coalesced main-thread delivery.

    Coalesces overlapping firings so a temporary slow tick or blocking venue call
    never builds an unbounded backlog of stale ticks in ``_QUEUE``.
    """

    def __init__(self, interval_ms: int, on_tick: Callable[[], None]) -> None:
        self._interval_s = max(1, int(interval_ms)) / 1000.0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._pending = threading.Event()
        # Event-driven wakeup (Phase-3): producers with fresh data call
        # wake() to fire the next tick immediately; the interval remains a
        # fallback cadence for heartbeat/reconciliation work.
        self._wake = threading.Event()
        self._on_tick = on_tick
        self._fired = _BoundSignal()
        self._fired.connect(self._deliver_tick)

    def wake(self) -> None:
        """Fire the next tick as soon as the loop wakes (coalesced)."""
        self._wake.set()

    def _deliver_tick(self) -> None:
        try:
            self._on_tick()
        finally:
            self._pending.clear()

    def start(self) -> None:
        """Begin ticking (no-op while already ticking).

        Each run owns a FRESH stop event: a bounded ``stop()`` may return
        before a slow tick finishes, and clearing a shared event here would
        resurrect that old thread (two timers stepping the same sessions).
        The old thread stays bound to its already-set event and exits.
        """
        stale = self._thread
        if stale is not None:
            if stale.is_alive():
                return
            # Reap the previous thread so a stop();start() cycle never runs
            # on (or leaks) the stale one.
            stale.join(timeout=self._interval_s)
        stop = threading.Event()
        self._stop = stop
        self._pending.clear()
        self._thread = threading.Thread(
            target=self._loop,
            args=(stop,),
            name=f"IntervalTimer({self._interval_s * 1000:.0f}ms)",
            daemon=True,
        )
        self._thread.start()

    @property
    def is_running(self) -> bool:
        """True while a live timer thread exists (not merely not-stopped)."""
        thread = self._thread
        return thread is not None and thread.is_alive()

    def stop(self, timeout: float | None = None) -> None:
        """Stop scheduling ticks and reap the thread.

        ``timeout`` bounds the join (slow thread exit must never re-couple
        to the caller's UI ack). ``None`` keeps the legacy
        ``interval + 1s`` bound. The timer thread is a daemon gated on an
        event, so a bounded-out join never strands the process.
        """
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            if timeout is None:
                thread.join(timeout=self._interval_s + 1.0)
            else:
                thread.join(timeout=max(0.0, float(timeout)))

    def _loop(self, stop: threading.Event) -> None:
        while not stop.is_set():
            # Wait for interval expiry OR an external wake() (fresh data).
            woke = self._wake.wait(self._interval_s)
            if stop.is_set():
                return
            if woke:
                self._wake.clear()
            if not self._pending.is_set():
                self._pending.set()
                self._fired.emit()


def pump_events(limit: int = 4096, allow_any_thread: bool = False) -> int:
    """Deliver queued cross-thread emissions on the main thread (or any thread if allowed)."""
    if not allow_any_thread and not _is_main_thread():
        return 0
    processed = 0
    while processed < limit:
        try:
            handlers, args = _QUEUE.get_nowait()
        except queue.Empty:
            break
        _invoke(handlers, args)
        processed += 1
    return processed
