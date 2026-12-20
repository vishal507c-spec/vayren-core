"""Shared broker API governance: rate limit, metrics, circuit, cache, routing.

Ported from the reference institutional API-management layer. The reference
wrapped a Kite client with ``BrokerGateway``; VAYREN already owns the FYERS
transport inside :class:`~broker.providers.fyers.session_adapter.FyersSessionAdapter`.
This module therefore provides the provider-neutral control plane only: the
adapter remains the single authenticated broker boundary, and every eligible
transport call is routed through one ``APIGovernor`` instance owned by that
adapter. No second broker layer is introduced.

Behavior kept from the reference:

* transaction bucket rate ``2.5``/s with capacity ``3`` (orders unchanged);
* Data-API bucket paced by the configured FYERS plan budget (default
  conservative Standard assumptions: 4/s, 40/min, 4,500/day) with priority
  shedding — background history work yields before essentials;
* call/error/latency/throttle/cache metrics;
* circuit opens after ``5`` consecutive failures, probes after ``30`` s and
  closes after ``2`` consecutive successes;
* historical cache TTL ``60`` s, at most ``512`` entries, one in-flight fetch
  per parameter key (concurrent callers wait for the owner);
* order placement/cancellation/modification is never cached.

Circuit separation (the one deliberate change to the reference's single
global circuit): a read/API-health circuit and an order circuit are tracked
separately, and each call is classified as ``READ``, ``ENTRY`` or
``RISK_REDUCING``. An open read circuit refuses further reads and new
entries, but never refuses a protective exit or an exposure-reducing
cancellation — blocking a risk-reducing order is more dangerous than one
extra rate-limited attempt that fails honestly. New entries stay gated by
both circuits, so an unhealthy venue still cannot be handed more exposure.

Deliberate fail-closed deviations:

* the circuit is created eagerly (the reference required ``wire_log`` first,
  which made ``call`` unusable until then);
* a failed historical fetch is propagated to every waiter instead of being
  reported as an empty list, and a waiter timeout raises instead of
  pretending the venue returned no data.
"""

from __future__ import annotations

import contextlib
import inspect
import json
import logging
import os
import random
import threading
import time
from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from enum import StrEnum
from typing import Any, TypeVar

logger = logging.getLogger(__name__)
_IST = timezone(timedelta(hours=5, minutes=30))


def _ist_today_str() -> str:
    """Return current FYERS trading-day date string in IST."""
    return datetime.now(_IST).date().isoformat()


def _priority_bucket_name(priority: int) -> str:
    """Map integer admission priority to a human-readable usage counter bucket."""
    if priority <= 0:
        return "P0_essential"
    if priority == 1:
        return "P1_session_prep"
    if priority == 2:
        return "P2_collector"
    if priority == 3:
        return "P3_recovery"
    if priority == 4:
        return "P4_manual_download"
    return "P5_background"


_T = TypeVar("_T")


class CallClass(StrEnum):
    """What a governed call is allowed to do while a circuit is open.

    ``READ``
        Account/market reads. Blocked by the read circuit: when the venue's
        read path is unhealthy, more reads are exactly what must not happen.
    ``ENTRY``
        New exposure. Blocked by BOTH circuits: an entry may only be sent
        when the venue is healthy *and* orders are working, because the
        account truth cannot be trusted otherwise.
    ``RISK_REDUCING``
        Protective exits and exposure-reducing cancellations. Never blocked
        by a circuit: refusing a stop that reduces risk is more dangerous
        than one extra rate-limited attempt that fails honestly.
    """

    READ = "read"
    ENTRY = "entry"
    RISK_REDUCING = "risk_reducing"


# Priority classes for account-level API budgeting (lower = more essential).
# P0 essentials (reconciliation/protective reads), P1 session preparation,
# P2 automatic collection, P3 missing-candle recovery, P4 manual historical
# download, P5 background research. Background work is shed first when the
# FYERS Data API budget runs low; essentials are never shed by budget alone.
PRIORITY_ESSENTIAL = 0
PRIORITY_SESSION_PREP = 1
PRIORITY_COLLECTOR = 2
PRIORITY_RECOVERY = 3
PRIORITY_MANUAL_DOWNLOAD = 4
PRIORITY_BACKGROUND = 5


def fyers_data_budget() -> tuple[float, int, int]:
    """Conservative FYERS Data-API budget (per-second, per-minute, per-day).

    Defaults assume the unverified plan is FYERS Standard (officially
    5/s, 50/min, 5,000/day) and stay below it. Operators with Prime can
    raise the limits via environment without a code change.
    """

    def _pos(name: str, default: float) -> float:
        try:
            value = float(os.environ.get(name, "") or default)
        except (TypeError, ValueError):
            return float(default)
        return value if value > 0 else float(default)

    per_sec = _pos("VAYREN_FYERS_DATA_PER_SEC", 4.0)
    per_min = int(_pos("VAYREN_FYERS_DATA_PER_MIN", 40))
    per_day = int(_pos("VAYREN_FYERS_DATA_PER_DAY", 4500))
    return per_sec, max(1, per_min), max(1, per_day)


@contextlib.contextmanager
def _usage_file_lock(path: str) -> Any:
    """Exclusive advisory lock on ``<usage_path>.lock`` (stdlib only).

    Serializes cross-process usage accounting on one host: every process
    sharing the FYERS account increments the same persistent counters
    atomically instead of each keeping a private, under-counted tally.
    """
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    lock_path = f"{path}.lock"
    with open(lock_path, "a+b") as fh:  # noqa: PTH123
        if os.name == "nt":
            import msvcrt

            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            with contextlib.suppress(Exception):
                if os.name == "nt":
                    import msvcrt

                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh, fcntl.LOCK_UN)


def call_with_priority(func: Callable[..., Any], priority: int, *args: Any, **kwargs: Any) -> Any:
    """Call ``func`` with ``priority=`` when its signature accepts it.

    Provider adapters and test doubles vary; priority is an admission hint,
    never a reason to break a caller. Signature inspection means a call is
    never silently executed twice on a TypeError from inside the callee.
    """
    try:
        params = inspect.signature(func).parameters
    except (TypeError, ValueError):
        params = {}
    accepts = "priority" in params or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    )
    if accepts:
        return func(*args, priority=priority, **kwargs)
    return func(*args, **kwargs)


class ApiBudgetShedError(RuntimeError):
    """Budget admission refused the call locally; nothing was sent to the venue."""

    def __init__(
        self,
        method_name: str,
        *,
        priority: int,
        category: str,
        retry_after_s: float | None = None,
        error_category: str = "local_budget",
        cooldown_until: float | None = None,
        retry_after_source: str = "governor_budget",
    ) -> None:
        super().__init__(
            f"api budget shed — {method_name} not sent "
            f"(priority={priority}, category={category}, reason={error_category})"
        )
        self.method_name = method_name
        self.priority = priority
        self.category = category
        self.http_status = 429
        self.retry_after_s = retry_after_s
        self.retry_after_source = retry_after_source
        self.error_source = "local_governor"
        self.error_category = error_category
        self.cooldown_until = cooldown_until
        self.request_dispatched = False


class CircuitOpenError(RuntimeError):
    """The governor refused a call while its circuit is open."""

    def __init__(
        self,
        method_name: str,
        call_class: CallClass = CallClass.READ,
        *,
        retry_after_s: float | None = None,
        retry_at: float | None = None,
    ) -> None:
        super().__init__(
            f"venue circuit open — {method_name} blocked "
            f"({call_class.value} circuit OPEN, request not sent)"
        )
        self.method_name = method_name
        self.call_class = call_class
        self.retry_after_s = retry_after_s
        self.retry_at = retry_at
        self.cooldown_until = retry_at
        self.retry_after_source = "governor_circuit"
        self.error_source = "local_governor"
        self.error_category = "circuit_open"
        self.request_dispatched = False
        # Lets the shared error taxonomy classify this as a venue failure
        # instead of an unknown request error. The message deliberately
        # carries no timeout/network wording: nothing was sent, so the
        # failure is a deterministic refusal, not a sent-but-unknown order.
        self.http_status = 503


class TokenBucket:
    """Thread-safe token bucket used to smooth broker API bursts."""

    def __init__(self, rate: float, capacity: int) -> None:
        self.rate = rate
        self.capacity = capacity
        self.tokens: float = float(capacity)
        self.last_refill = time.time()
        self._lock = threading.Lock()

    def acquire(self, tokens: int = 1) -> None:
        """Block until ``tokens`` are available, then consume them."""
        while True:
            with self._lock:
                now_ts = time.time()
                elapsed = now_ts - self.last_refill
                self.tokens = min(float(self.capacity), self.tokens + elapsed * self.rate)
                self.last_refill = now_ts
                if self.tokens >= tokens:
                    self.tokens -= tokens
                    return
            time.sleep(0.01)

    def try_acquire(self, tokens: int = 1) -> bool:
        """Consume ``tokens`` without waiting; False when they are unavailable."""
        with self._lock:
            now_ts = time.time()
            elapsed = now_ts - self.last_refill
            self.tokens = min(float(self.capacity), self.tokens + elapsed * self.rate)
            self.last_refill = now_ts
            if self.tokens >= tokens:
                self.tokens -= tokens
                return True
        return False


class APIMetricsCollector:
    """Thread-safe counters for broker API calls, failures and cache use."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._calls: dict[str, int] = defaultdict(int)
        self._errors: dict[str, int] = defaultdict(int)
        self._total_latency: dict[str, float] = defaultdict(float)
        self._circuit_trips = 0
        self._throttle_waits = 0
        self._cache_hits = 0
        self._cache_misses = 0

    def record_call(self, method: str, latency_s: float) -> None:
        with self._lock:
            self._calls[method] += 1
            self._total_latency[method] += latency_s

    def record_error(self, method: str) -> None:
        with self._lock:
            self._errors[method] += 1

    def record_circuit_trip(self) -> None:
        with self._lock:
            self._circuit_trips += 1

    def record_throttle_wait(self) -> None:
        with self._lock:
            self._throttle_waits += 1

    def record_cache_hit(self) -> None:
        with self._lock:
            self._cache_hits += 1

    def record_cache_miss(self) -> None:
        with self._lock:
            self._cache_misses += 1

    def snapshot(self) -> dict[str, Any]:
        """Return a stable copy of the current counters."""
        with self._lock:
            return {
                "calls": dict(self._calls),
                "errors": dict(self._errors),
                "avg_latency_ms": {
                    method: round(
                        self._total_latency[method] / max(self._calls[method], 1) * 1000,
                        1,
                    )
                    for method in self._calls
                },
                "circuit_trips": self._circuit_trips,
                "throttle_waits": self._throttle_waits,
                "cache_hits": self._cache_hits,
                "cache_misses": self._cache_misses,
            }

    def log_summary(self, log: logging.Logger | None = None) -> None:
        """Log the same counters the reference reported through its LogChannel."""
        target = log or logger
        snap = self.snapshot()
        target.info("[APIMetricsCollector] API METRICS SNAPSHOT")
        for method, count in sorted(snap["calls"].items()):
            errors = snap["errors"].get(method, 0)
            latency = snap["avg_latency_ms"].get(method, 0.0)
            target.info(
                "[APIMetricsCollector] %-30s calls=%d errors=%d avg=%.1fms",
                method,
                count,
                errors,
                latency,
            )
        target.info("[APIMetricsCollector] circuit_trips=%d", snap["circuit_trips"])
        target.info("[APIMetricsCollector] throttle_waits=%d", snap["throttle_waits"])
        target.info("[APIMetricsCollector] cache_hits=%d", snap["cache_hits"])
        target.info("[APIMetricsCollector] cache_misses=%d", snap["cache_misses"])


class CircuitBreakerState:
    """Circuit states used by the broker API governor."""

    CLOSED = "CLOSED"
    OPEN = "OPEN"
    HALF_OPEN = "HALF_OPEN"


class CircuitBreaker:
    """Stop hammering an unhealthy broker API after repeated failures."""

    def __init__(
        self,
        failure_threshold: int = 5,
        recovery_timeout: float = 30.0,
        success_threshold: int = 2,
        metrics: APIMetricsCollector | None = None,
        log: logging.Logger | None = None,
    ) -> None:
        self._failure_threshold = failure_threshold
        self._recovery_timeout = recovery_timeout
        self._success_threshold = success_threshold
        self._metrics = metrics
        self._log = log
        self._state = CircuitBreakerState.CLOSED
        self._consecutive_fails = 0
        self._consecutive_ok = 0
        self._opened_at = 0.0
        self._lock = threading.Lock()

    @property
    def state(self) -> str:
        return self._state

    def cooldown_info(self, now: float | None = None) -> tuple[float, float]:
        """Return ``(remaining_seconds, retry_at_epoch)`` while OPEN, else ``(0.0, 0.0)``."""
        with self._lock:
            if self._state != CircuitBreakerState.OPEN:
                return 0.0, 0.0
            ts = time.time() if now is None else now
            retry_at = self._opened_at + self._recovery_timeout
            return max(0.0, retry_at - ts), retry_at

    def remaining_cooldown_s(self, now: float | None = None) -> float:
        """Return seconds left before an OPEN circuit transitions to HALF_OPEN."""
        remaining, _ = self.cooldown_info(now=now)
        return remaining

    def retry_at_epoch(self, now: float | None = None) -> float:
        """Return epoch timestamp when an OPEN circuit probes HALF_OPEN (0.0 if not OPEN)."""
        _, retry_at = self.cooldown_info(now=now)
        return retry_at

    def is_open(self) -> bool:
        """True while calls must be blocked; transitions OPEN -> HALF_OPEN."""
        with self._lock:
            if self._state == CircuitBreakerState.OPEN:
                if time.time() - self._opened_at >= self._recovery_timeout:
                    self._state = CircuitBreakerState.HALF_OPEN
                    self._consecutive_ok = 0
                    self._log_message("CircuitBreaker -> HALF_OPEN (probing)")
                    return False
                return True
            return False

    def record_success(self) -> None:
        with self._lock:
            self._consecutive_fails = 0
            if self._state == CircuitBreakerState.HALF_OPEN:
                self._consecutive_ok += 1
                if self._consecutive_ok >= self._success_threshold:
                    self._state = CircuitBreakerState.CLOSED
                    self._log_message("CircuitBreaker -> CLOSED (recovered)")

    def record_failure(self) -> None:
        with self._lock:
            self._consecutive_fails += 1
            self._consecutive_ok = 0
            if (
                self._state in (CircuitBreakerState.CLOSED, CircuitBreakerState.HALF_OPEN)
                and self._consecutive_fails >= self._failure_threshold
            ):
                self._state = CircuitBreakerState.OPEN
                self._opened_at = time.time()
                if self._metrics is not None:
                    self._metrics.record_circuit_trip()
                self._log_message(
                    "CircuitBreaker -> OPEN "
                    f"(after {self._consecutive_fails} failures, "
                    f"recovery in {self._recovery_timeout}s)"
                )

    def _log_message(self, message: str) -> None:
        if self._log is not None:
            self._log.warning(message)


class _HistCacheKey:
    """Parameter identity for one historical candle request."""

    __slots__ = ("token", "from_date", "to_date", "interval", "_hash")

    def __init__(self, token: object, from_date: object, to_date: object, interval: str) -> None:
        self.token = str(token)
        self.from_date = str(from_date)[:16]
        self.to_date = str(to_date)[:16]
        self.interval = str(interval)
        self._hash = hash((self.token, self.from_date, self.to_date, self.interval))

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, _HistCacheKey):
            return NotImplemented
        return (
            self.token == other.token
            and self.from_date == other.from_date
            and self.to_date == other.to_date
            and self.interval == other.interval
        )

    def __hash__(self) -> int:
        return self._hash


class _InflightFetch:
    """One owner fetch plus the result/error every waiter must observe."""

    __slots__ = ("event", "result", "error")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.result: list[Any] | None = None
        self.error: Exception | None = None


class HistoricalDataCache:
    """TTL cache with per-key in-flight coordination for historical reads."""

    def __init__(
        self,
        ttl_seconds: float = 60.0,
        max_entries: int = 512,
        metrics: APIMetricsCollector | None = None,
    ) -> None:
        self._ttl = ttl_seconds
        self._max_entries = max_entries
        self._metrics = metrics
        self._store: dict[_HistCacheKey, tuple[list[Any], float]] = {}
        self._inflight: dict[_HistCacheKey, _InflightFetch] = {}
        self._lock = threading.Lock()

    def get(
        self, token: object, from_date: object, to_date: object, interval: str
    ) -> list[Any] | None:
        key = _HistCacheKey(token, from_date, to_date, interval)
        with self._lock:
            entry = self._store.get(key)
            if entry is not None and time.time() < entry[1]:
                if self._metrics is not None:
                    self._metrics.record_cache_hit()
                return entry[0]
        if self._metrics is not None:
            self._metrics.record_cache_miss()
        return None

    def begin_fetch(
        self, token: object, from_date: object, to_date: object, interval: str
    ) -> tuple[bool, _InflightFetch | None]:
        """Return (owner?, ticket). A non-owner waits on the ticket event."""
        key = _HistCacheKey(token, from_date, to_date, interval)
        with self._lock:
            entry = self._store.get(key)
            if entry is not None and time.time() < entry[1]:
                if self._metrics is not None:
                    self._metrics.record_cache_hit()
                return False, None
            ticket = self._inflight.get(key)
            if ticket is not None:
                return False, ticket
            ticket = _InflightFetch()
            self._inflight[key] = ticket
            if self._metrics is not None:
                self._metrics.record_cache_miss()
            return True, ticket

    def put(
        self,
        token: object,
        from_date: object,
        to_date: object,
        interval: str,
        data: list[Any],
        fetch_event: threading.Event,
        error: Exception | None = None,
    ) -> None:
        """Publish the owner's result (or error) to waiters and the TTL store."""
        key = _HistCacheKey(token, from_date, to_date, interval)
        with self._lock:
            ticket = self._inflight.pop(key, None)
            if ticket is not None:
                ticket.result = list(data)
                ticket.error = error
            if error is None and data:
                self._store[key] = (list(data), time.time() + self._ttl)
                self._evict_if_needed()
        fetch_event.set()

    def _evict_if_needed(self) -> None:
        now_ts = time.time()
        expired = [key for key, (_, expiry) in self._store.items() if now_ts >= expiry]
        for key in expired:
            del self._store[key]
        while len(self._store) > self._max_entries:
            oldest = next(iter(self._store))
            del self._store[oldest]

    def invalidate(self, token: object) -> None:
        """Drop cached candle pages for one instrument."""
        token_text = str(token)
        with self._lock:
            keys = [key for key in self._store if key.token == token_text]
            for key in keys:
                del self._store[key]

    def size(self) -> int:
        with self._lock:
            return len(self._store)


class APIGovernor:
    """Common control layer for every eligible broker API call.

    Two circuits, because "the venue is unhealthy for reads" and "the venue
    is unhealthy for orders" have different safe reactions:

    ``read_circuit``
        Opened by failing READ calls. While open, reads are refused (the
        venue already said no) and NEW ENTRIES are refused (the account truth
        cannot be trusted). Risk-reducing work is still attempted.
    ``order_circuit``
        Opened by failing order calls (entries and risk-reducing alike).
        While open, NEW ENTRIES are refused — a venue that just rejected
        orders must not be handed more exposure. Risk-reducing work is still
        attempted, because a stop that cannot be sent is the worse outcome.

    Every call — including risk-reducing ones — still consumes a token from
    the shared bucket, so nothing here can be used to hammer the venue.
    """

    def __init__(
        self,
        log: logging.Logger | None = None,
        usage_path: str | os.PathLike[str] | None = None,
    ) -> None:
        self.metrics = APIMetricsCollector()
        # Transaction/User-Info bucket (orders, positions): unchanged legacy
        # pacing so order safety behaviour never regresses. `self.bucket`
        # remains as the public alias existing callers/tests rely on.
        self.bucket = TokenBucket(rate=2.5, capacity=3)
        self.txn_bucket = self.bucket
        # FYERS Data-API bucket (history/quotes/depth): plan-aware pacing
        # with hard per-minute and per-day caps below official limits.
        per_sec, per_min, per_day = fyers_data_budget()
        self.data_per_sec = per_sec
        self.data_per_min = per_min
        self.data_per_day = per_day
        self.data_bucket = TokenBucket(rate=per_sec, capacity=max(1, int(per_sec)))
        self._usage_path = (
            str(usage_path)
            if usage_path
            else str(os.environ.get("VAYREN_API_USAGE_PATH", "") or "")
        )
        self._usage_lock = threading.Lock()
        self._data_minute_start = 0.0
        self._data_minute_count = 0
        self._data_day = ""
        self._data_day_count = 0
        self._data_cooldown_until = 0.0
        self._consecutive_429 = 0
        self._last_429_at = 0.0
        self._last_429_reason = ""
        self._local_blocks = 0
        self._data_429_count = 0
        self._data_422_count = 0
        self._caller_counts: dict[str, int] = defaultdict(int)
        self._usage_corrupt = False
        self._usage_error = ""
        self._usage_since_save = 0
        self._load_usage()
        self._log = log
        self.read_circuit = CircuitBreaker(
            failure_threshold=5,
            recovery_timeout=30.0,
            success_threshold=2,
            metrics=self.metrics,
            log=log,
        )
        self.order_circuit = CircuitBreaker(
            failure_threshold=5,
            recovery_timeout=30.0,
            success_threshold=2,
            metrics=self.metrics,
            log=log,
        )
        self.hist_cache = HistoricalDataCache(
            ttl_seconds=60.0,
            max_entries=512,
            metrics=self.metrics,
        )

    # -- FYERS Data-API budget accounting (per-minute / per-day caps) --

    def _roll_data_windows(self, now_ts: float) -> None:
        """Reset minute/day counters when their IST windows have rolled over."""
        if now_ts - self._data_minute_start >= 60.0:
            self._data_minute_start = now_ts
            self._data_minute_count = 0
        today = _ist_today_str()
        if today != self._data_day:
            self._data_day = today
            self._data_day_count = 0
            self._consecutive_429 = 0
            self._local_blocks = 0
            self._data_429_count = 0
            self._data_422_count = 0
            self._caller_counts.clear()

    def _apply_usage_payload_locked(self, raw: object, *, merge: bool) -> None:
        """Validate and hydrate/merge persisted Data-API usage state."""
        if not isinstance(raw, dict):
            raise ValueError("usage JSON root must be an object")
        raw_day = str(raw.get("day") or "")
        day_count = int(raw.get("day_count") or 0)
        minute_start = float(raw.get("minute_start") or 0.0)
        minute_count = int(raw.get("minute_count") or 0)
        cooldown_until = float(raw.get("cooldown_until") or 0.0)
        if day_count < 0 or minute_count < 0 or cooldown_until < 0.0:
            raise ValueError("negative usage counter")

        if cooldown_until > time.time():
            self._data_cooldown_until = (
                max(self._data_cooldown_until, cooldown_until) if merge else cooldown_until
            )

        today = _ist_today_str()
        if raw_day == today:
            if not merge:
                self._data_day = raw_day
                self._data_day_count = day_count
                self._data_minute_start = minute_start
                self._data_minute_count = minute_count
                self._consecutive_429 = max(0, int(raw.get("consecutive_429") or 0))
                self._last_429_at = max(0.0, float(raw.get("last_429_at") or 0.0))
                self._last_429_reason = str(raw.get("last_429_reason") or "")
                self._local_blocks = max(0, int(raw.get("local_blocks") or 0))
                self._data_429_count = max(0, int(raw.get("data_429_count") or 0))
                self._data_422_count = max(0, int(raw.get("data_422_count") or 0))
                counts = raw.get("caller_counts")
                if isinstance(counts, dict):
                    self._caller_counts = defaultdict(
                        int,
                        {str(k): max(0, int(v)) for k, v in counts.items()},
                    )
            else:
                self._data_day_count = max(self._data_day_count, day_count)
                if minute_start > self._data_minute_start:
                    self._data_minute_start = minute_start
                    self._data_minute_count = minute_count
                elif minute_start == self._data_minute_start:
                    self._data_minute_count = max(self._data_minute_count, minute_count)
                self._consecutive_429 = max(
                    self._consecutive_429, max(0, int(raw.get("consecutive_429") or 0))
                )
                self._last_429_at = max(
                    self._last_429_at, max(0.0, float(raw.get("last_429_at") or 0.0))
                )
                self._local_blocks = max(
                    self._local_blocks, max(0, int(raw.get("local_blocks") or 0))
                )
                self._data_429_count = max(
                    self._data_429_count, max(0, int(raw.get("data_429_count") or 0))
                )
                self._data_422_count = max(
                    self._data_422_count, max(0, int(raw.get("data_422_count") or 0))
                )
                counts = raw.get("caller_counts")
                if isinstance(counts, dict):
                    for k, v in counts.items():
                        self._caller_counts[str(k)] = max(
                            self._caller_counts[str(k)], max(0, int(v))
                        )

    def _load_usage(self) -> None:
        if not self._usage_path or not os.path.exists(self._usage_path):
            return
        try:
            with open(self._usage_path, encoding="utf-8") as fh:
                raw = json.load(fh)
            with self._usage_lock:
                self._apply_usage_payload_locked(raw, merge=False)
                self._usage_corrupt = False
                self._usage_error = ""
        except (OSError, ValueError, TypeError) as exc:
            # Fail closed on corrupt existing file: never silently reset counter to 0.
            self._usage_corrupt = True
            self._usage_error = str(exc)
            logger.error(
                "API_GOVERNOR_USAGE_CORRUPT path=%s err=%s",
                self._usage_path,
                exc,
            )

    def _save_usage_locked(self) -> None:
        if not self._usage_path or self._usage_corrupt:
            return
        parent = os.path.dirname(os.path.abspath(self._usage_path))
        if parent:
            with contextlib.suppress(OSError):
                os.makedirs(parent, exist_ok=True)
        payload = {
            "version": 2,
            "day": self._data_day,
            "day_count": self._data_day_count,
            "minute_start": self._data_minute_start,
            "minute_count": self._data_minute_count,
            "cooldown_until": self._data_cooldown_until,
            "consecutive_429": self._consecutive_429,
            "last_429_at": self._last_429_at,
            "last_429_reason": self._last_429_reason,
            "local_blocks": self._local_blocks,
            "data_429_count": self._data_429_count,
            "data_422_count": self._data_422_count,
            "caller_counts": dict(self._caller_counts),
            "per_min": self.data_per_min,
            "per_day": self.data_per_day,
            "per_sec": self.data_per_sec,
            "saved_at": datetime.now(UTC).isoformat(),
        }
        tmp = f"{self._usage_path}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
                fh.flush()
                with contextlib.suppress(OSError):
                    os.fsync(fh.fileno())
            os.replace(tmp, self._usage_path)
        except OSError as exc:
            logger.warning("API_GOVERNOR_USAGE_SAVE_FAILED path=%s err=%s", self._usage_path, exc)
            with contextlib.suppress(OSError):
                os.unlink(tmp)

    def usage_summary(self) -> dict[str, Any]:
        """Current Data-API budget consumption for health surfaces."""
        with self._usage_lock:
            self._roll_data_windows(time.time())
            now_ts = time.time()
            cooldown_rem = max(0.0, self._data_cooldown_until - now_ts)
            day_remaining = (
                0 if self._usage_corrupt else max(0, self.data_per_day - self._data_day_count)
            )
            return {
                "category": "data",
                "per_sec": self.data_per_sec,
                "per_min": self.data_per_min,
                "per_day": self.data_per_day,
                "minute_used": self._data_minute_count,
                "day_used": self._data_day_count,
                "day_remaining": day_remaining,
                "day": self._data_day,
                "cooldown_remaining_s": cooldown_rem,
                "cooldown_until": self._data_cooldown_until if cooldown_rem > 0 else 0.0,
                "consecutive_429": self._consecutive_429,
                "last_429_at": self._last_429_at,
                "last_429_reason": self._last_429_reason,
                "local_blocks": self._local_blocks,
                "data_429_count": self._data_429_count,
                "data_422_count": self._data_422_count,
                "caller_counts": dict(self._caller_counts),
                "usage_corrupt": self._usage_corrupt,
                "usage_error": self._usage_error,
                "usage_path": self._usage_path,
            }

    def _admit_data_call(self, method_name: str, priority: int) -> None:
        """Raise ApiBudgetShedError when this priority class must not spend budget."""
        with self._usage_lock:
            self._admit_data_call_locked(method_name, priority)

    def data_wait_info(
        self,
        priority: int = PRIORITY_MANUAL_DOWNLOAD,
        call_class: CallClass = CallClass.READ,
    ) -> tuple[float, float, str, str]:
        """Return the single latest authoritative Data-API wait deadline.

        Returns ``(wait_s, deadline_epoch, reason, source)``. Combines active
        429 cooldown, open circuit breaker, and minute-window exhaustion by
        taking the latest required deadline (never stacking sleeps).
        """
        if self._usage_path and os.path.exists(self._usage_path):
            with _usage_file_lock(self._usage_path):
                self._merge_usage_from_file()
        now_ts = time.time()
        best_deadline = 0.0
        best_reason = ""
        best_source = ""
        with self._usage_lock:
            self._roll_data_windows(now_ts)
            if self._usage_corrupt:
                dl = now_ts + 60.0
                if dl > best_deadline:
                    best_deadline = dl
                    best_reason = "local_budget"
                    best_source = "usage_corrupt"
            if self._data_cooldown_until > now_ts and self._data_cooldown_until > best_deadline:
                best_deadline = self._data_cooldown_until
                best_reason = "local_cooldown"
                best_source = "governor_cooldown"
            if self._data_day_count >= self.data_per_day:
                dl = now_ts + 60.0
                if dl > best_deadline:
                    best_deadline = dl
                    best_reason = "local_budget"
                    best_source = "daily_cap"
            reserve_day_cap = (
                max(1, int(self.data_per_day * 0.90))
                if self.data_per_day >= 10
                else (self.data_per_day - 1 if self.data_per_day > 1 else 1)
            )
            if self._data_day_count >= reserve_day_cap and priority >= PRIORITY_RECOVERY:
                dl = now_ts + 60.0
                if dl > best_deadline:
                    best_deadline = dl
                    best_reason = "local_budget"
                    best_source = "daily_reserve"
            minute_dl = (
                (self._data_minute_start + 60.0) if self._data_minute_start > 0 else (now_ts + 1.0)
            )
            reserve_min_cap = (
                max(1, int(self.data_per_min * 0.80))
                if self.data_per_min >= 5
                else self.data_per_min
            )
            if (
                self._data_minute_count >= self.data_per_min
                or (
                    self._data_minute_count >= reserve_min_cap
                    and priority >= PRIORITY_MANUAL_DOWNLOAD
                )
            ) and minute_dl > best_deadline:
                best_deadline = minute_dl
                best_reason = "local_budget"
                best_source = "minute_cap"
        if self.is_blocked(call_class):
            rem, retry_at = self._blocked_retry_window(call_class)
            dl = float(retry_at) if retry_at else (now_ts + float(rem or 0.0))
            if dl > best_deadline:
                best_deadline = dl
                best_reason = "circuit_open"
                best_source = "governor_circuit"
        if best_deadline <= now_ts:
            return 0.0, 0.0, "", ""
        return max(0.0, best_deadline - now_ts), best_deadline, best_reason, best_source

    def _admit_data_call_locked(self, method_name: str, priority: int) -> None:
        """Admission decision; caller must hold ``_usage_lock``."""
        now_ts = time.time()
        self._roll_data_windows(now_ts)
        if self._usage_corrupt:
            raise ApiBudgetShedError(
                method_name,
                priority=priority,
                category="data",
                retry_after_s=60.0,
                error_category="local_budget",
                cooldown_until=now_ts + 60.0,
                retry_after_source="usage_corrupt",
            )
        minute_used = self._data_minute_count
        day_used = self._data_day_count
        cooldown_remaining = self._data_cooldown_until - now_ts
        # Venue 429 cooldown blocks ALL Data-API callers uniformly (zero P1/P2 bypass).
        if cooldown_remaining > 0:
            raise ApiBudgetShedError(
                method_name,
                priority=priority,
                category="data",
                retry_after_s=max(0.1, cooldown_remaining),
                error_category="local_cooldown",
                cooldown_until=self._data_cooldown_until,
                retry_after_source="governor_cooldown",
            )
        # Hard daily cap applies to EVERY Data-API priority (never exceed venue plan limit).
        if day_used >= self.data_per_day:
            raise ApiBudgetShedError(
                method_name,
                priority=priority,
                category="data",
                retry_after_s=60.0,
                error_category="local_budget",
                cooldown_until=now_ts + 60.0,
                retry_after_source="daily_cap",
            )
        # Reserve the last 10% of daily Data-API budget for P1/P2 essentials inside the hard cap.
        reserve_day_cap = (
            max(1, int(self.data_per_day * 0.90))
            if self.data_per_day >= 10
            else (self.data_per_day - 1 if self.data_per_day > 1 else 1)
        )
        if day_used >= reserve_day_cap and priority >= PRIORITY_RECOVERY:
            raise ApiBudgetShedError(
                method_name,
                priority=priority,
                category="data",
                retry_after_s=60.0,
                error_category="local_budget",
                cooldown_until=now_ts + 60.0,
                retry_after_source="daily_reserve",
            )
        # Hard per-minute cap applies to EVERY Data-API priority.
        minute_retry = max(1.0, 60.0 - (now_ts - self._data_minute_start))
        minute_until = now_ts + minute_retry
        if minute_used >= self.data_per_min:
            raise ApiBudgetShedError(
                method_name,
                priority=priority,
                category="data",
                retry_after_s=minute_retry,
                error_category="local_budget",
                cooldown_until=minute_until,
                retry_after_source="minute_cap",
            )
        # Shed bulk downloads/background research early at 80% per-minute utilization.
        reserve_min_cap = (
            max(1, int(self.data_per_min * 0.80)) if self.data_per_min >= 5 else self.data_per_min
        )
        if minute_used >= reserve_min_cap and priority >= PRIORITY_MANUAL_DOWNLOAD:
            raise ApiBudgetShedError(
                method_name,
                priority=priority,
                category="data",
                retry_after_s=minute_retry,
                error_category="local_budget",
                cooldown_until=minute_until,
                retry_after_source="minute_reserve",
            )

    def _record_data_call(self, priority: int = PRIORITY_COLLECTOR) -> None:
        with self._usage_lock:
            self._increment_data_counters_locked(priority)
            self._usage_since_save += 1
            if self._usage_since_save >= 20:
                self._usage_since_save = 0
                self._save_usage_locked()

    def _increment_data_counters_locked(self, priority: int = PRIORITY_COLLECTOR) -> None:
        now_ts = time.time()
        self._roll_data_windows(now_ts)
        if self._data_minute_start == 0.0:
            self._data_minute_start = now_ts
        self._data_minute_count += 1
        self._data_day_count += 1
        self._caller_counts[_priority_bucket_name(priority)] += 1

    def _merge_usage_from_file(self) -> None:
        """Fold another process's persisted counters into ours (fail-closed on corrupt file)."""
        if not self._usage_path or not os.path.exists(self._usage_path):
            return
        try:
            with open(self._usage_path, encoding="utf-8") as fh:
                raw = json.load(fh)
            with self._usage_lock:
                self._apply_usage_payload_locked(raw, merge=True)
                self._usage_corrupt = False
                self._usage_error = ""
        except (OSError, ValueError, TypeError) as exc:
            with self._usage_lock:
                self._usage_corrupt = True
                self._usage_error = str(exc)
            logger.error(
                "API_GOVERNOR_USAGE_CORRUPT path=%s err=%s",
                self._usage_path,
                exc,
            )

    def _admit_and_count_data(self, method_name: str, priority: int) -> None:
        """Atomic cross-process admission: merge counters, decide, count, persist."""
        if self._usage_path:
            with _usage_file_lock(self._usage_path):
                self._merge_usage_from_file()
                with self._usage_lock:
                    try:
                        self._admit_data_call_locked(method_name, priority)
                    except ApiBudgetShedError:
                        self._local_blocks += 1
                        self._save_usage_locked()
                        raise
                    self._increment_data_counters_locked(priority)
                    self._save_usage_locked()
            return
        with self._usage_lock:
            try:
                self._admit_data_call_locked(method_name, priority)
            except ApiBudgetShedError:
                self._local_blocks += 1
                raise
            self._increment_data_counters_locked(priority)

    def is_blocked(self, call_class: CallClass) -> bool:
        """True when a call of this class must not reach the venue."""
        if call_class is CallClass.RISK_REDUCING:
            return False
        if self.read_circuit.is_open():
            return True
        return call_class is CallClass.ENTRY and self.order_circuit.is_open()

    def _blocked_retry_window(self, call_class: CallClass) -> tuple[float | None, float | None]:
        """Return ``(retry_after_s, retry_at)`` from the blocking breaker when OPEN."""
        breakers = [self.read_circuit]
        if call_class is CallClass.ENTRY:
            breakers.append(self.order_circuit)
        best_rem = 0.0
        best_at = 0.0
        for breaker in breakers:
            rem, at = breaker.cooldown_info()
            if at > 0.0 and rem >= best_rem:
                best_rem, best_at = rem, at
        if best_at <= 0.0:
            return None, None
        return best_rem, best_at

    def call(
        self,
        method_name: str,
        func: Callable[..., Any],
        *args: Any,
        call_class: CallClass = CallClass.READ,
        bypass_circuit: bool = False,
        category: str = "",
        priority: int = PRIORITY_COLLECTOR,
        **kwargs: Any,
    ) -> Any:
        """Run one eligible call through the circuit, bucket and metrics.

        ``bypass_circuit`` is reserved for a read performed ON BEHALF OF a
        risk-reducing operation (the duplicate-order check of a protective
        stop). The read is still rate-limited and still fails loudly; it is
        only not refused by an already-open read circuit, so the protective
        order it guards is not blocked by the health of the read path.

        ``category`` selects the FYERS budget family: ``"data"`` (history,
        quotes — plan-capped per minute/day) or ``"txn"`` (orders and
        user-info reads, paced by the legacy bucket so order safety never
        waits behind downloads). ``priority`` sheds background Data-API
        work first when the budget runs low; essentials pass.
        """
        if not bypass_circuit and self.is_blocked(call_class):
            self.metrics.record_error(method_name)
            with self._usage_lock:
                self._local_blocks += 1
            retry_after_s, retry_at = self._blocked_retry_window(call_class)
            raise CircuitOpenError(
                method_name,
                call_class,
                retry_after_s=retry_after_s,
                retry_at=retry_at,
            )
        cat = category or ("txn" if call_class is not CallClass.READ else "data")
        if cat == "data":
            self._admit_and_count_data(method_name, priority)
            self.data_bucket.acquire()
        else:
            self.bucket.acquire()
        # Kept from the reference: every governed call counts as a throttle
        # wait, not only calls that actually slept.
        self.metrics.record_throttle_wait()
        started = time.time()
        try:
            result = func(*args, **kwargs)
            self._record_success(call_class)
            if cat == "data":
                self._record_data_success_reset()
            return result
        except Exception as exc:
            if cat == "data" and getattr(exc, "http_status", None) == 429:
                # Venue 429 applies Retry-After on first transient hit, controlled
                # exponential escalation on repeated hits, and persists cooldown.
                retry_after = getattr(exc, "retry_after_s", None)
                ra_source = str(getattr(exc, "retry_after_source", "") or "")
                venue_s = (
                    float(retry_after)
                    if isinstance(retry_after, (int, float)) and retry_after > 0
                    else 0.0
                )
                cooldown_s, cooldown_until = self._record_data_429(
                    venue_s, str(exc)[:200], retry_after_source=ra_source
                )
                if getattr(exc, "cooldown_until", None) is None:
                    with contextlib.suppress(AttributeError, TypeError):
                        exc.cooldown_until = cooldown_until  # type: ignore[attr-defined]
                if getattr(exc, "retry_after_s", None) is None or cooldown_s > float(
                    getattr(exc, "retry_after_s", 0.0) or 0.0
                ):
                    with contextlib.suppress(AttributeError, TypeError):
                        exc.retry_after_s = cooldown_s  # type: ignore[attr-defined]
                self._record_failure(call_class)
            elif self.is_validation_error(exc):
                if cat == "data" and (
                    getattr(exc, "http_status", None) == 422
                    or getattr(exc, "status_code", None) == 422
                    or "422" in str(exc)
                ):
                    self._record_data_422()
            else:
                self._record_failure(call_class)
            self.metrics.record_error(method_name)
            raise
        finally:
            self.metrics.record_call(method_name, time.time() - started)

    def _record_data_success_reset(self) -> None:
        """Clear consecutive-429 streak after a successful Data-API call."""
        with self._usage_lock:
            changed = self._consecutive_429 > 0 or self._data_cooldown_until > 0.0
            if not changed:
                return
            self._consecutive_429 = 0
            self._data_cooldown_until = 0.0
            if not self._usage_path:
                return
        with _usage_file_lock(self._usage_path), self._usage_lock:
            self._consecutive_429 = 0
            self._data_cooldown_until = 0.0
            self._save_usage_locked()

    @staticmethod
    def _compute_data_429_cooldown(
        consecutive_429: int, venue_retry_after_s: float, retry_after_source: str
    ) -> float:
        """Compute effective cooldown: honor broker Retry-After on 1st hit, escalate on repeats."""
        has_broker_header = retry_after_source in ("header_seconds", "header_http_date")
        if consecutive_429 <= 1:
            if has_broker_header and venue_retry_after_s > 0.0:
                base = min(900.0, max(5.0, venue_retry_after_s))
                return round(base + random.uniform(0.25, 1.0), 2)
            base = min(900.0, max(15.0, venue_retry_after_s))
            return round(base + random.uniform(0.5, 2.0), 2)
        exp_s = 15.0 * (2 ** min(5, max(0, consecutive_429 - 1)))
        base = min(900.0, max(15.0, venue_retry_after_s, exp_s))
        return round(base + random.uniform(0.5, 3.0), 2)

    def _record_data_429(
        self,
        venue_retry_after_s: float,
        reason: str,
        *,
        retry_after_source: str = "",
    ) -> tuple[float, float]:
        """Arm persistent cooldown + controlled escalation with bounded jitter."""
        now_ts = time.time()
        if self._usage_path:
            with _usage_file_lock(self._usage_path):
                self._merge_usage_from_file()
                with self._usage_lock:
                    self._consecutive_429 += 1
                    self._data_429_count += 1
                    self._last_429_at = now_ts
                    self._last_429_reason = reason
                    cooldown = self._compute_data_429_cooldown(
                        self._consecutive_429, venue_retry_after_s, retry_after_source
                    )
                    self._data_cooldown_until = max(self._data_cooldown_until, now_ts + cooldown)
                    deadline = self._data_cooldown_until
                    consec = self._consecutive_429
                    self._save_usage_locked()
            logger.warning(
                "API_GOVERNOR_429 consec=%d source=%s venue_retry_after=%.2fs "
                "effective_cooldown=%.2fs reason=%s",
                consec,
                retry_after_source or "unknown",
                venue_retry_after_s,
                max(0.0, deadline - now_ts),
                reason[:120],
            )
            return max(0.0, deadline - now_ts), deadline
        with self._usage_lock:
            self._consecutive_429 += 1
            self._data_429_count += 1
            self._last_429_at = now_ts
            self._last_429_reason = reason
            cooldown = self._compute_data_429_cooldown(
                self._consecutive_429, venue_retry_after_s, retry_after_source
            )
            self._data_cooldown_until = max(self._data_cooldown_until, now_ts + cooldown)
            deadline = self._data_cooldown_until
            consec = self._consecutive_429
        logger.warning(
            "API_GOVERNOR_429 consec=%d source=%s venue_retry_after=%.2fs "
            "effective_cooldown=%.2fs reason=%s",
            consec,
            retry_after_source or "unknown",
            venue_retry_after_s,
            max(0.0, deadline - now_ts),
            reason[:120],
        )
        return max(0.0, deadline - now_ts), deadline

    def _record_data_422(self) -> None:
        """Count validation/invalid-symbol 422 without opening circuit or global cooldown."""
        if self._usage_path:
            with _usage_file_lock(self._usage_path), self._usage_lock:
                self._data_422_count += 1
                self._save_usage_locked()
            return
        with self._usage_lock:
            self._data_422_count += 1

    def _record_success(self, call_class: CallClass) -> None:
        if call_class is CallClass.READ:
            self.read_circuit.record_success()
        else:
            self.order_circuit.record_success()

    @staticmethod
    def is_validation_error(exc: Exception) -> bool:
        """Client-side validation errors (HTTP 400 / 422 / bad request / rejected payload).

        These indicate a rejected parameter or malformed payload, NOT a venue
        infrastructure outage or network disruption. They must never trip the
        venue circuit.
        """
        status = getattr(exc, "http_status", None)
        if status is None:
            status = getattr(exc, "status_code", None)
        if status in (400, 422):
            return True
        code = getattr(exc, "code", None)
        code_str = str(code or "").upper()
        if "INVALID_REQUEST" in code_str or "INVALID_SYMBOL" in code_str:
            return True
        msg = str(exc)
        return (
            "HTTP 400" in msg
            or "400 Bad Request" in msg
            or "HTTP 422" in msg
            or "422 Unprocessable" in msg
            or "limitPrice does not match" in msg
        )

    def _record_failure(self, call_class: CallClass) -> None:
        if call_class is CallClass.READ:
            self.read_circuit.record_failure()
        else:
            self.order_circuit.record_failure()

    def historical(
        self,
        fetch_func: Callable[..., list[_T]],
        token: object,
        from_date: object,
        to_date: object,
        interval: str,
        *,
        priority: int = PRIORITY_COLLECTOR,
    ) -> list[_T]:
        """Return cached candles or let exactly one caller fetch them."""
        cached = self.hist_cache.get(token, from_date, to_date, interval)
        if cached is not None:
            return list(cached)

        should_fetch, ticket = self.hist_cache.begin_fetch(token, from_date, to_date, interval)
        if not should_fetch:
            if ticket is None:
                # begin_fetch only returns no ticket when the cache entry was
                # valid, so a miss here means it was invalidated mid-flight.
                raise RuntimeError("historical cache entry disappeared during fetch coordination")
            ticket.event.wait(timeout=30.0)
            if not ticket.event.is_set():
                raise TimeoutError("historical fetch did not complete within 30s")
            if ticket.error is not None:
                raise ticket.error
            return list(ticket.result or [])

        data: list[Any] = []
        assert ticket is not None  # owner path always gets a ticket
        try:
            data = self.call(
                "historical_data",
                fetch_func,
                token,
                from_date,
                to_date,
                interval,
                category="data",
                priority=priority,
            )
        except Exception as exc:
            self.hist_cache.put(
                token,
                from_date,
                to_date,
                interval,
                [],
                ticket.event,
                error=exc,
            )
            raise
        self.hist_cache.put(
            token,
            from_date,
            to_date,
            interval,
            data,
            ticket.event,
        )
        return list(data)


class BrokerGateway:
    """Route eligible broker calls through the shared governor.

    The reference held the Kite client here. VAYREN's authenticated adapter
    already owns transport, auth and broker mapping, so this facade only keeps
    the control-flow property that made the reference safe: callers cannot
    bypass the governor, and order mutations never enter the historical cache.
    """

    def __init__(self, governor: APIGovernor) -> None:
        self._governor = governor

    @property
    def governor(self) -> APIGovernor:
        return self._governor

    def call(
        self,
        method_name: str,
        func: Callable[..., Any],
        *args: Any,
        call_class: CallClass = CallClass.READ,
        bypass_circuit: bool = False,
        **kwargs: Any,
    ) -> Any:
        return self._governor.call(
            method_name,
            func,
            *args,
            call_class=call_class,
            bypass_circuit=bypass_circuit,
            **kwargs,
        )

    def historical(
        self,
        fetch_func: Callable[..., list[_T]],
        token: object,
        from_date: object,
        to_date: object,
        interval: str,
        *,
        priority: int = PRIORITY_COLLECTOR,
    ) -> list[_T]:
        return self._governor.historical(
            fetch_func, token, from_date, to_date, interval, priority=priority
        )


__all__ = [
    "APIGovernor",
    "APIMetricsCollector",
    "ApiBudgetShedError",
    "BrokerGateway",
    "CallClass",
    "CircuitBreaker",
    "CircuitBreakerState",
    "CircuitOpenError",
    "HistoricalDataCache",
    "PRIORITY_BACKGROUND",
    "PRIORITY_COLLECTOR",
    "PRIORITY_ESSENTIAL",
    "PRIORITY_MANUAL_DOWNLOAD",
    "PRIORITY_RECOVERY",
    "PRIORITY_SESSION_PREP",
    "TokenBucket",
    "call_with_priority",
    "fyers_data_budget",
]
