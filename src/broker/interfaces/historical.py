"""Historical data face and provider contract vocabulary.

Broker-independent canonical vocabulary for historical market data access:
- Sentinels: TOKEN_EXPIRED, RATE_LIMITED
- Intervals: CANONICAL_INTERVALS
- Errors: ProviderError with normalized codes
- Interface: HistoricalFace protocol
"""

from __future__ import annotations

import contextlib
import contextvars
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Protocol, runtime_checkable


class AbortController:
    """Lock-free, idempotent cancellation token with active transport closer hooks."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._next_id = 0
        self._closers: dict[int, Callable[[], None]] = {}

    def is_aborted(self) -> bool:
        return self._event.is_set()

    def register_closer(self, fn: Callable[[], None]) -> int:
        with self._lock:
            if self._event.is_set():
                tok = -1
            else:
                self._next_id += 1
                tok = self._next_id
                self._closers[tok] = fn
                return tok
        with contextlib.suppress(Exception):
            fn()
        return tok

    def unregister_closer(self, token: int) -> None:
        if token < 0:
            return
        with self._lock:
            self._closers.pop(token, None)

    def abort(self) -> None:
        self._event.set()
        with self._lock:
            closers = list(self._closers.values())
            self._closers.clear()
        for fn in closers:
            with contextlib.suppress(Exception):
                fn()

    @contextlib.contextmanager
    def bind(self) -> Iterator[AbortController]:
        token = _ACTIVE_ABORT.set(self)
        try:
            yield self
        finally:
            _ACTIVE_ABORT.reset(token)


_ACTIVE_ABORT: contextvars.ContextVar[AbortController | None] = contextvars.ContextVar(
    "vayren_active_abort_controller", default=None
)


def current_abort_controller() -> AbortController | None:
    """Return the active download worker's :class:`AbortController`, if any."""
    return _ACTIVE_ABORT.get()


def is_current_aborted() -> bool:
    """True if the active bound :class:`AbortController` has been aborted."""
    ctrl = _ACTIVE_ABORT.get()
    return ctrl is not None and ctrl.is_aborted()


TOKEN_EXPIRED = object()  # session/token invalid → renew and retry
RATE_LIMITED = object()  # consecutive rate-limit hits → emergency stop

# Normalized provider error codes — the only error vocabulary the engine sees.
ERR_AUTHENTICATION_FAILED = "AUTHENTICATION_FAILED"
ERR_INVALID_SYMBOL = "INVALID_SYMBOL"
ERR_NETWORK_ERROR = "NETWORK_ERROR"
ERR_PROVIDER_UNAVAILABLE = "PROVIDER_UNAVAILABLE"
ERR_INVALID_REQUEST = "INVALID_REQUEST"
ERR_UNKNOWN_PROVIDER_ERROR = "UNKNOWN_PROVIDER_ERROR"

# Canonical interval ids — broker-agnostic, used by the engine end to end.
CANONICAL_INTERVALS: tuple[str, ...] = ("1m", "5m", "15m", "30m", "1h")

Sentinel = Any


class ProviderError(RuntimeError):
    """A normalized provider failure with a broker-agnostic error code."""

    def __init__(self, message: str, code: str = ERR_UNKNOWN_PROVIDER_ERROR) -> None:
        super().__init__(message)
        self.code = code


HistoricalProviderError = ProviderError


@runtime_checkable
class HistoricalFace(Protocol):
    """Canonical-vocabulary historical candle access (Provider contract)."""

    def available(self) -> tuple[bool, str]:
        """(ready, reason) — SDKs present and credentials configured?"""
        ...

    def symbols(self) -> set[str]:
        """Canonical symbols the provider can resolve (lazily fetched, cached)."""
        ...

    def fetch_candles(
        self, symbol: str, interval: str, start: datetime, end: datetime
    ) -> list[dict] | Sentinel:
        """Normalized candles for one canonical symbol/interval/range."""
        ...

    def new_session(self) -> None:
        """Start a fresh fetch session (rate-limit bookkeeping reset)."""
        ...

    def renew(self) -> None:
        """Discard the current session and re-authenticate."""
        ...


Provider = HistoricalFace


@dataclass(frozen=True)
class HistoryRangeCapability:
    """Dynamically determined historical date range supported by a broker."""

    broker_id: str
    interval: str
    proven: bool
    supported_from: datetime | None = None
    supported_to: datetime | None = None
    reason: str = ""
    source: str = ""


def _classify_probe_error(exc: Exception) -> str:
    """Classify a single-day capability probe error safely without guessing."""
    status = getattr(exc, "http_status", None)
    if status is None:
        status = getattr(exc, "status_code", None)
    code = str(getattr(exc, "code", "") or "").upper()
    msg = str(exc or "").lower()
    if (
        status in (401, 403)
        or code
        in (
            "AUTHENTICATION_FAILED",
            "AUTH",
            "AUTH_ERROR",
            "CREDENTIALS",
            "CREDENTIALS_NOT_READY",
            "NOT_CONNECTED",
            "DISCONNECTED",
            "PROVIDER_UNAVAILABLE",
        )
        or any(
            marker in msg
            for marker in (
                "auth",
                "token",
                "unauthorized",
                "session expired",
                "not connected",
                "circuit",
            )
        )
    ):
        return "unavailable"
    if status == 429 or code == "RATE_LIMITED" or "rate limit" in msg or "too many requests" in msg:
        return "unavailable"
    if code == "INVALID_SYMBOL" or any(
        marker in msg
        for marker in (
            "invalid symbol",
            "unknown symbol",
            "unsupported symbol",
            "symbol not found",
            "no matching symbol",
            "invalid instrument token",
        )
    ):
        return "invalid_symbol"
    if (
        status in (400, 422)
        or code == "INVALID_REQUEST"
        or any(
            marker in msg
            for marker in (
                "invalid input",
                "invalid date",
                "invalid range",
                "exceeds max limit",
                "interval exceeds",
                "date range",
                "too old",
            )
        )
    ):
        return "range_rejected"
    return "unavailable"


def _probe_window(
    day: date, is_daily: bool, *, midnight: bool = False
) -> tuple[datetime, datetime]:
    if is_daily or midnight:
        return (
            datetime(day.year, day.month, day.day, 0, 0, 0),
            datetime(day.year, day.month, day.day, 23, 59, 59),
        )
    return (
        datetime(day.year, day.month, day.day, 9, 15, 0),
        datetime(day.year, day.month, day.day, 15, 30, 0),
    )


def probe_history_capability(
    fetch_fn: Callable[[str, str, datetime, datetime], Any],
    *,
    broker_id: str,
    interval: str,
    requested_from: datetime | None = None,
    requested_to: datetime | None = None,
    probe_symbol: str = "RELIANCE",
    now: datetime | None = None,
    on_validation_error: Callable[[], None] | None = None,
    cache: dict[tuple[str, date], tuple[HistoryRangeCapability, bool]] | None = None,
    should_abort: Callable[[], bool] | None = None,
) -> HistoryRangeCapability:
    """Dynamically determine broker-supported history bounds for one interval.

    Probes single-day read-only candle queries and binary-searches the oldest
    accepted day when a broker rejects historical dates (e.g. HTTP 422). Never
    assumes or hard-codes ``2017-07-03``; returns ``proven=False`` when session,
    auth, network, or rate limits prevent verification.
    """
    bid = str(broker_id or "").strip().lower() or "broker"
    iv = str(interval or "15m").strip()
    is_daily = iv.lower() in ("1d", "d", "day")
    ref_now = now or datetime.now()
    today_day = ref_now.date()
    if requested_to is not None and requested_to.date() < today_day:
        # Broker capability is bounded by today's session regardless of requested_to;
        # still validate against today_day so capability matches live broker limits.
        pass
    today_end = datetime(today_day.year, today_day.month, today_day.day, 23, 59, 59)

    def _unknown(reason: str = "") -> HistoryRangeCapability:
        return HistoryRangeCapability(
            broker_id=bid,
            interval=iv,
            proven=False,
            reason=f"Broker availability unknown ({reason})"
            if reason
            else "Broker availability unknown",
            source="probe_failed",
        )

    def _aborted() -> bool:
        return bool(should_abort is not None and should_abort()) or is_current_aborted()

    if _aborted():
        return _unknown("cancelled by user")

    cache_key = (iv, today_day)
    if cache is not None and cache_key in cache:
        cached_cap, exact_floor = cache[cache_key]
        if exact_floor or (
            requested_from is None
            or (
                cached_cap.supported_from is not None
                and requested_from >= cached_cap.supported_from
            )
        ):
            return cached_cap

    def _call_probe(sym: str, day: date, *, midnight: bool = False) -> tuple[str, str]:
        if _aborted():
            return "unavailable", "cancelled by user"
        start_dt, end_dt = _probe_window(day, is_daily, midnight=midnight)
        try:
            res = fetch_fn(sym, iv, start_dt, end_dt)
        except InterruptedError:
            return "unavailable", "cancelled by user"
        except Exception as exc:
            kind = _classify_probe_error(exc)
            if kind == "range_rejected" and on_validation_error is not None:
                with contextlib.suppress(Exception):
                    on_validation_error()
            return kind, str(exc)
        if res is TOKEN_EXPIRED:
            return "unavailable", "broker session expired"
        if res is RATE_LIMITED:
            return "unavailable", "broker rate limited"
        if not isinstance(res, list):
            return "unavailable", "unexpected history probe response"
        return "ok", ""

    candidates: list[str] = []
    for raw_sym in (probe_symbol, "RELIANCE", "TCS", "INFY"):
        cleaned = str(raw_sym or "").strip().upper()
        if cleaned and cleaned not in candidates:
            candidates.append(cleaned)

    active_sym = ""
    last_err = ""
    for sym in candidates:
        status, err = _call_probe(sym, today_day)
        if status == "ok":
            active_sym = sym
            break
        last_err = err
        if status == "unavailable":
            return _unknown(err)
    if not active_sym:
        return _unknown(last_err)

    hi_ok = today_day
    lo_bad: date | None = None
    memo: dict[date, str] = {today_day: "ok"}

    def _probe_day(day: date) -> tuple[str, str]:
        if day in memo:
            return memo[day], ""
        st, err = _call_probe(active_sym, day)
        memo[day] = st
        return st, err

    # Find oldest accepted bracket via standard lookbacks.
    lookback_days = [30, 90, 180, 365, 730, 1825, 3650]
    anchor_day = today_day - timedelta(days=3650)
    if requested_from is not None and requested_from.date() < anchor_day:
        anchor_day = requested_from.date()
    probe_targets: list[date] = []
    for days_back in lookback_days:
        d = today_day - timedelta(days=days_back)
        if d > anchor_day:
            probe_targets.append(d)
    probe_targets.append(anchor_day)

    for target_day in probe_targets:
        if _aborted():
            return _unknown("cancelled by user")
        st, err = _probe_day(target_day)
        if st == "ok":
            hi_ok = target_day
        elif st == "range_rejected":
            lo_bad = target_day
            break
        else:
            return _unknown(err)

    exact_floor = lo_bad is not None
    if lo_bad is not None:
        while (hi_ok - lo_bad).days > 1:
            if _aborted():
                return _unknown("cancelled by user")
            mid = lo_bad + timedelta(days=(hi_ok - lo_bad).days // 2)
            st, err = _probe_day(mid)
            if st == "ok":
                hi_ok = mid
            elif st == "range_rejected":
                lo_bad = mid
            else:
                return _unknown(err)

    earliest_day = hi_ok
    midnight_ok = True
    if not is_daily:
        st_mid, err_mid = _call_probe(active_sym, earliest_day, midnight=True)
        if st_mid == "range_rejected":
            midnight_ok = False
        elif st_mid == "unavailable":
            return _unknown(err_mid)

    supported_from = (
        datetime(earliest_day.year, earliest_day.month, earliest_day.day, 0, 0, 0)
        if midnight_ok
        else datetime(earliest_day.year, earliest_day.month, earliest_day.day, 9, 15, 0)
    )
    cap = HistoryRangeCapability(
        broker_id=bid,
        interval=iv,
        proven=True,
        supported_from=supported_from,
        supported_to=today_end,
        reason="",
        source="live_api_probe",
    )
    if cache is not None:
        cache[cache_key] = (cap, exact_floor)
    return cap


__all__ = [
    "CANONICAL_INTERVALS",
    "ERR_AUTHENTICATION_FAILED",
    "ERR_INVALID_REQUEST",
    "ERR_INVALID_SYMBOL",
    "ERR_NETWORK_ERROR",
    "ERR_PROVIDER_UNAVAILABLE",
    "ERR_UNKNOWN_PROVIDER_ERROR",
    "HistoricalFace",
    "HistoricalProviderError",
    "HistoryRangeCapability",
    "Provider",
    "ProviderError",
    "RATE_LIMITED",
    "Sentinel",
    "TOKEN_EXPIRED",
    "probe_history_capability",
]
