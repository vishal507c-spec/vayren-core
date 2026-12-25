"""Authoritative broker historical candle & Previous Close manager for OBR C1C4 LIVE.

Implements exact behavioural parity with original VAYREN OS v5.3.0 (``vayren.py``):
- BUG-03: Broker historical 1-minute candles (``resolution="1"``) are the SINGLE
  authoritative source for completed OBR C1C4 strategy windows (C1 09:15-09:45,
  C3 REF 10:15-10:45, C4 10:45-11:15, and subsequent break windows). Never
  reconstructs these strategy windows from WebSocket ticks, EC2 ``candle_buffer.db``,
  or Local PC ``CandleDB``. Strict half-open IST bounds ``[start, end)`` prevent
  inclusive broker boundary bleed (09:15..09:44, 10:15..10:44, 10:45..11:14).
- BUG-05: Active broker Daily Candle API (``resolution="D"``) combined with
  ``SmartNseCalendar.prev_trading_day`` provides the single verified Previous
  Trading Day Close, with session-keyed caching, single-flight request
  deduplication, bounded retries, corruption/stale rejection, and explicit audit
  statuses (never derived from dropped 15:15 partial buckets or WS ticks).

All post-break Reference High invalidations use unified ``>=`` (touch OR breach),
resolving the original ZIP's L3521 (``>=``) vs L2171 (``>``) inconsistency.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import math
import os
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from datetime import time as dtime
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any

from market.models.bar import Bar
from strategy.obr_c1c4_engine import exact_range_pct, meets_range_threshold_pct

try:
    from zoneinfo import ZoneInfo

    VENUE_TZ = ZoneInfo("Asia/Kolkata")
except Exception:  # pragma: no cover - Windows fallback
    from datetime import timezone

    VENUE_TZ = timezone(timedelta(hours=5, minutes=30))  # type: ignore[assignment]

logger = logging.getLogger(__name__)

# Original VAYREN OS v5.3.0 OBR C1C4 constants (preserved verbatim).
C1_START_HM = (9, 15)
C1_END_HM = (9, 45)
C3_START_HM = (10, 15)
C3_END_HM = (10, 45)
C4_START_HM = (10, 45)
C4_END_HM = (11, 15)
C1_THRESHOLD_PCT = 0.35
C4_THRESHOLD_PCT = 0.45
DEFAULT_CANDLE_MINUTES = 30
DEFAULT_ADJUSTMENT_BASIS = "broker_daily_default"
PREV_CLOSE_CACHE_VERSION = 1


class PrevCloseStatus(StrEnum):
    VERIFIED = "VERIFIED"
    CACHE_VERIFIED = "CACHE_VERIFIED"
    PENDING = "PENDING"
    INVALID_DATA = "INVALID_DATA"
    MISSING_DATA = "MISSING_DATA"
    DATE_MISMATCH = "DATE_MISMATCH"
    INSTRUMENT_MISMATCH = "INSTRUMENT_MISMATCH"
    UNVERIFIED = "UNVERIFIED"


def canonical_venue_symbol(symbol: str) -> tuple[str, str, str]:
    """Return ``(exchange, venue_symbol, series)`` preserving explicit series.

    Never strips ``-BE``, ``-BZ``, ``-SM``, ``-ST``, or ``-INDEX``.
    """
    raw = str(symbol or "").strip().upper()
    if not raw:
        return "", "", ""
    if ":" in raw:
        exchange, _, ticker = raw.partition(":")
        exchange = exchange.strip()
        ticker = ticker.strip()
        if not exchange or not ticker:
            return "", "", ""
    else:
        exchange = "NSE"
        ticker = raw
    if ticker.endswith("-EQ") and len(ticker) > 3:
        return exchange, f"{exchange}:{ticker}", "EQ"
    if "-" in ticker:
        _base, _, series = ticker.rpartition("-")
        return exchange, f"{exchange}:{ticker}", series
    return exchange, f"{exchange}:{ticker}-EQ", "EQ"


def _parse_candle_row(raw: Any) -> tuple[datetime, float, float, float, float, int] | None:
    """Normalize a broker history row (tuple/list or dict) to IST datetime + OHLCV."""
    if isinstance(raw, dict):
        ts_raw = raw.get("date") if raw.get("date") is not None else raw.get("timestamp")
        o_raw = raw.get("open")
        h_raw = raw.get("high")
        l_raw = raw.get("low")
        c_raw = raw.get("close")
        v_raw = raw.get("volume", 0)
        if ts_raw is None:
            return None
        if isinstance(ts_raw, datetime):
            dt = (
                ts_raw.replace(tzinfo=VENUE_TZ)
                if ts_raw.tzinfo is None
                else ts_raw.astimezone(VENUE_TZ)
            )
        elif isinstance(ts_raw, date):
            dt = datetime.combine(ts_raw, dtime(0, 0), tzinfo=VENUE_TZ)
        elif isinstance(ts_raw, (int, float)) and not isinstance(ts_raw, bool):
            dt = datetime.fromtimestamp(float(ts_raw), tz=VENUE_TZ)
        else:
            text = str(ts_raw).strip()
            try:
                parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                return None
            dt = (
                parsed.replace(tzinfo=VENUE_TZ)
                if parsed.tzinfo is None
                else parsed.astimezone(VENUE_TZ)
            )
    elif isinstance(raw, (list, tuple)) and len(raw) >= 6:
        if any(isinstance(x, bool) for x in raw[:6]):
            return None
        try:
            ep = float(raw[0])
            if not math.isfinite(ep) or ep <= 0:
                return None
            dt = datetime.fromtimestamp(ep, tz=VENUE_TZ)
            o_raw, h_raw, l_raw, c_raw, v_raw = raw[1], raw[2], raw[3], raw[4], raw[5]
        except (TypeError, ValueError, OverflowError, OSError):
            return None
    else:
        return None
    if any(isinstance(x, bool) for x in (o_raw, h_raw, l_raw, c_raw, v_raw)):
        return None
    try:
        o = float(o_raw)  # type: ignore[arg-type]
        h = float(h_raw)  # type: ignore[arg-type]
        lo = float(l_raw)  # type: ignore[arg-type]
        c = float(c_raw)  # type: ignore[arg-type]
        v_f = float(v_raw if v_raw is not None else 0)
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(x) for x in (o, h, lo, c, v_f)):
        return None
    if o <= 0.0 or h <= 0.0 or lo <= 0.0 or c <= 0.0 or v_f < 0.0:
        return None
    if h < max(o, c, lo) or lo > min(o, c, h):
        return None
    return dt, o, h, lo, c, int(v_f)


def _checksum(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".prev_close_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=1, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


@dataclass(frozen=True)
class VerifiedPrevCloseRecord:
    """Audit record for one symbol's authoritative Previous Trading Day Close."""

    symbol: str
    venue_symbol: str
    broker: str
    exchange: str
    session_date: str
    prev_trading_date: str
    close: float | None
    source: str
    retrieved_at: str
    cache_hit: bool
    status: PrevCloseStatus
    adjustment_basis: str = DEFAULT_ADJUSTMENT_BASIS
    reason: str = ""
    discrepancy: str = ""

    @property
    def is_verified(self) -> bool:
        return (
            self.status in (PrevCloseStatus.VERIFIED, PrevCloseStatus.CACHE_VERIFIED)
            and self.close is not None
            and math.isfinite(self.close)
            and self.close > 0.0
        )


@dataclass(frozen=True)
class WindowCandle:
    """One validated completed strategy window built from broker 1m candles."""

    symbol: str
    venue_symbol: str
    session_date: str
    window_start: str
    window_end: str
    open: float
    high: float
    low: float
    close: float
    volume: int
    constituent_count: int
    expected_count: int
    source: str = "broker_history_1m"

    def to_bar(self, timeframe: str = "30m") -> Bar:
        return Bar(
            symbol=self.symbol,
            open=self.open,
            high=self.high,
            low=self.low,
            close=self.close,
            volume=self.volume,
            timestamp=self.window_start,
            bar_size=timeframe,
            source=self.source,
        )


@dataclass(frozen=True)
class ObrSessionCandles:
    """Single source of strategy truth shared by evaluation, entry, and SL."""

    symbol: str
    venue_symbol: str
    session_date: str
    prev_close: VerifiedPrevCloseRecord
    c1: WindowCandle | None = None
    c3_ref: WindowCandle | None = None
    c4: WindowCandle | None = None
    c1_pct: float | None = None
    c4_pct: float | None = None
    meta_pass: bool = False
    break_candles: tuple[WindowCandle, ...] = ()
    break_low: float | None = None
    break_window_start: str = ""
    invalidated_up: bool = False
    status: str = "PENDING"
    reasons: tuple[str, ...] = field(default_factory=tuple)

    @property
    def ref_high(self) -> float | None:
        return self.c3_ref.high if self.c3_ref is not None else None

    @property
    def ref_low(self) -> float | None:
        return self.c3_ref.low if self.c3_ref is not None else None


def _is_rate_limit_or_circuit_error(exc: Exception) -> bool:
    """True when retrying immediately would violate a broker 429 cooldown or open circuit."""
    status = getattr(exc, "http_status", None)
    if status == 429:
        return True
    category = str(getattr(exc, "error_category", "") or "").lower()
    if category in ("circuit_open", "local_budget", "rate_limit"):
        return True
    text = str(exc).lower()
    return "http 429" in text or "rate limit" in text or "circuit open" in text


class VerifiedPrevCloseManager:
    """Deterministic Daily-Candle Previous Close resolver with cache & dedupe."""

    def __init__(
        self,
        *,
        broker_name: str = "fyers",
        calendar: Any = None,
        cache_path: Path | str | None = None,
        adjustment_basis: str = DEFAULT_ADJUSTMENT_BASIS,
        max_retries: int = 2,
        retry_backoff_s: float = 0.05,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self._broker_name = str(broker_name or "").strip().lower()
        self._calendar = calendar
        self._cache_path = Path(cache_path) if cache_path is not None else None
        self._adjustment_basis = str(adjustment_basis or DEFAULT_ADJUSTMENT_BASIS).strip()
        self._max_retries = max(0, int(max_retries))
        self._retry_backoff_s = max(0.0, float(retry_backoff_s))
        self._sleep = sleep_fn
        self._clock = clock_fn or (lambda: datetime.now(VENUE_TZ))
        self._lock = threading.Lock()
        self._cache: dict[tuple[str, str, str, str, str, str], VerifiedPrevCloseRecord] = {}
        self._inflight: dict[tuple[str, str, str, str, str, str], threading.Event] = {}
        self._api_calls = 0
        self._cache_hits = 0
        self._dedup_hits = 0
        self._load_disk_cache()

    @property
    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "api_calls": self._api_calls,
                "cache_hits": self._cache_hits,
                "dedup_hits": self._dedup_hits,
                "entries": len(self._cache),
            }

    def _cache_key(
        self, exchange: str, venue_sym: str, prev_date: str, session_date: str
    ) -> tuple[str, str, str, str, str, str]:
        return (
            self._broker_name,
            exchange,
            venue_sym,
            prev_date,
            session_date,
            self._adjustment_basis,
        )

    def _load_disk_cache(self) -> None:
        if self._cache_path is None or not self._cache_path.is_file():
            return
        try:
            raw = json.loads(self._cache_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            logger.warning("PREV_CLOSE_CACHE_CORRUPT path=%s", self._cache_path)
            return
        if not isinstance(raw, dict) or raw.get("version") != PREV_CLOSE_CACHE_VERSION:
            return
        entries = raw.get("entries")
        if not isinstance(entries, dict) or raw.get("checksum") != _checksum(entries):
            logger.warning("PREV_CLOSE_CACHE_CHECKSUM_MISMATCH path=%s", self._cache_path)
            return
        for row in entries.values():
            if not isinstance(row, dict):
                continue
            try:
                status = PrevCloseStatus(str(row.get("status") or ""))
                close_val = float(row["close"]) if row.get("close") is not None else None
                if status not in (PrevCloseStatus.VERIFIED, PrevCloseStatus.CACHE_VERIFIED):
                    continue
                if close_val is None or not math.isfinite(close_val) or close_val <= 0.0:
                    continue
                rec = VerifiedPrevCloseRecord(
                    symbol=str(row["symbol"]),
                    venue_symbol=str(row["venue_symbol"]),
                    broker=str(row["broker"]),
                    exchange=str(row["exchange"]),
                    session_date=str(row["session_date"]),
                    prev_trading_date=str(row["prev_trading_date"]),
                    close=close_val,
                    source=str(row.get("source") or "broker_daily_cache"),
                    retrieved_at=str(row.get("retrieved_at") or ""),
                    cache_hit=True,
                    status=PrevCloseStatus.CACHE_VERIFIED,
                    adjustment_basis=str(row.get("adjustment_basis") or ""),
                    reason=str(row.get("reason") or ""),
                    discrepancy=str(row.get("discrepancy") or ""),
                )
            except (KeyError, TypeError, ValueError):
                continue
            if rec.broker == self._broker_name and rec.adjustment_basis == self._adjustment_basis:
                key = self._cache_key(
                    rec.exchange, rec.venue_symbol, rec.prev_trading_date, rec.session_date
                )
                self._cache[key] = rec

    def _persist_disk_cache_locked(self) -> None:
        if self._cache_path is None:
            return
        entries: dict[str, dict[str, Any]] = {}
        for key, rec in self._cache.items():
            if not rec.is_verified:
                continue
            entries["|".join(key)] = {
                **asdict(rec),
                "status": rec.status.value,
            }
        payload = {
            "version": PREV_CLOSE_CACHE_VERSION,
            "checksum": _checksum(entries),
            "entries": entries,
        }
        with contextlib.suppress(OSError):
            _atomic_write_json(self._cache_path, payload)

    def resolve_prev_trading_date(self, session_date: date | str) -> tuple[date | None, str]:
        """Resolve exact previous completed NSE trading session via injected calendar."""
        if self._calendar is None:
            return None, "SmartNseCalendar not injected; cannot verify previous trading date"
        day = date.fromisoformat(session_date) if isinstance(session_date, str) else session_date
        info = self._calendar.classify_day(day)
        if info.status == "UNKNOWN":
            return None, f"calendar uncertain for session date {day.isoformat()}"
        if info.status == "INTERRUPTED":
            return None, f"session date {day.isoformat()} marked interrupted"
        prev_day = self._calendar.prev_trading_day(day, inclusive=False)
        prev_info = self._calendar.classify_day(prev_day)
        if prev_info.status in ("UNKNOWN", "INTERRUPTED"):
            return (
                None,
                f"previous trading date {prev_day.isoformat()} uncertain ({prev_info.status})",
            )
        if prev_day >= day:
            return None, f"resolved previous trading date {prev_day} >= session {day}"
        return prev_day, ""

    def get_verified_prev_close(
        self,
        adapter: Any,
        symbol: str,
        session_date: date | str,
        *,
        expected_broker: str | None = None,
        expected_exchange: str | None = None,
        expected_adjustment_basis: str | None = None,
        force_refresh_check: bool = False,
    ) -> VerifiedPrevCloseRecord:
        """Fetch, validate, cache, and return the authoritative Daily Close."""
        session_day = (
            date.fromisoformat(session_date) if isinstance(session_date, str) else session_date
        )
        session_iso = session_day.isoformat()
        now_iso = self._clock().isoformat()
        exchange, venue_sym, _series = canonical_venue_symbol(symbol)
        if not venue_sym or not exchange:
            return VerifiedPrevCloseRecord(
                symbol=symbol,
                venue_symbol="",
                broker=self._broker_name,
                exchange="",
                session_date=session_iso,
                prev_trading_date="",
                close=None,
                source="validation",
                retrieved_at=now_iso,
                cache_hit=False,
                status=PrevCloseStatus.INSTRUMENT_MISMATCH,
                adjustment_basis=self._adjustment_basis,
                reason="invalid or empty instrument identity",
            )
        if expected_broker and str(expected_broker).strip().lower() != self._broker_name:
            return VerifiedPrevCloseRecord(
                symbol=symbol,
                venue_symbol=venue_sym,
                broker=self._broker_name,
                exchange=exchange,
                session_date=session_iso,
                prev_trading_date="",
                close=None,
                source="validation",
                retrieved_at=now_iso,
                cache_hit=False,
                status=PrevCloseStatus.INSTRUMENT_MISMATCH,
                adjustment_basis=self._adjustment_basis,
                reason=f"broker mismatch: expected {expected_broker}, got {self._broker_name}",
            )
        if expected_exchange and str(expected_exchange).strip().upper() != exchange:
            return VerifiedPrevCloseRecord(
                symbol=symbol,
                venue_symbol=venue_sym,
                broker=self._broker_name,
                exchange=exchange,
                session_date=session_iso,
                prev_trading_date="",
                close=None,
                source="validation",
                retrieved_at=now_iso,
                cache_hit=False,
                status=PrevCloseStatus.INSTRUMENT_MISMATCH,
                adjustment_basis=self._adjustment_basis,
                reason=f"exchange mismatch: expected {expected_exchange}, got {exchange}",
            )
        if (
            expected_adjustment_basis
            and str(expected_adjustment_basis).strip() != self._adjustment_basis
        ):
            return VerifiedPrevCloseRecord(
                symbol=symbol,
                venue_symbol=venue_sym,
                broker=self._broker_name,
                exchange=exchange,
                session_date=session_iso,
                prev_trading_date="",
                close=None,
                source="validation",
                retrieved_at=now_iso,
                cache_hit=False,
                status=PrevCloseStatus.INVALID_DATA,
                adjustment_basis=self._adjustment_basis,
                reason=(
                    f"adjustment basis mismatch: expected {expected_adjustment_basis}, "
                    f"got {self._adjustment_basis}"
                ),
            )

        prev_day, cal_err = self.resolve_prev_trading_date(session_day)
        if prev_day is None:
            return VerifiedPrevCloseRecord(
                symbol=symbol,
                venue_symbol=venue_sym,
                broker=self._broker_name,
                exchange=exchange,
                session_date=session_iso,
                prev_trading_date="",
                close=None,
                source="smart_nse_calendar",
                retrieved_at=now_iso,
                cache_hit=False,
                status=PrevCloseStatus.UNVERIFIED,
                adjustment_basis=self._adjustment_basis,
                reason=cal_err,
            )
        prev_iso = prev_day.isoformat()
        key = self._cache_key(exchange, venue_sym, prev_iso, session_iso)

        wait_evt: threading.Event | None = None
        is_owner = False
        locked_existing: VerifiedPrevCloseRecord | None = None
        with self._lock:
            cached = self._cache.get(key)
            if cached is not None and cached.is_verified and not force_refresh_check:
                self._cache_hits += 1
                return VerifiedPrevCloseRecord(
                    **{
                        **asdict(cached),
                        "cache_hit": True,
                        "status": PrevCloseStatus.CACHE_VERIFIED,
                    }
                )
            if cached is not None and cached.is_verified and force_refresh_check:
                locked_existing = cached
            inflight = self._inflight.get(key)
            if inflight is not None:
                wait_evt = inflight
                self._dedup_hits += 1
            else:
                wait_evt = threading.Event()
                self._inflight[key] = wait_evt
                is_owner = True

        if not is_owner:
            assert wait_evt is not None
            wait_evt.wait(timeout=30.0)
            with self._lock:
                cached = self._cache.get(key)
                if cached is not None and cached.is_verified:
                    return VerifiedPrevCloseRecord(
                        **{
                            **asdict(cached),
                            "cache_hit": True,
                            "status": PrevCloseStatus.CACHE_VERIFIED,
                        }
                    )
            return VerifiedPrevCloseRecord(
                symbol=symbol,
                venue_symbol=venue_sym,
                broker=self._broker_name,
                exchange=exchange,
                session_date=session_iso,
                prev_trading_date=prev_iso,
                close=None,
                source="broker_daily_history",
                retrieved_at=now_iso,
                cache_hit=False,
                status=PrevCloseStatus.MISSING_DATA,
                adjustment_basis=self._adjustment_basis,
                reason="in-flight daily candle fetch failed or timed out",
            )

        try:
            fresh = self._fetch_and_validate_daily(
                adapter, symbol, venue_sym, exchange, session_day, prev_day
            )
            with self._lock:
                if locked_existing is not None and fresh.is_verified:
                    # Active session lock: never silently overwrite locked prev close.
                    if abs(float(fresh.close or 0.0) - float(locked_existing.close or 0.0)) > 1e-6:
                        disc = (
                            f"broker daily close changed mid-session: "
                            f"locked={locked_existing.close} new={fresh.close}"
                        )
                        logger.warning(
                            "PREV_CLOSE_CORRECTION_DETECTED symbol=%s session=%s %s",
                            symbol,
                            session_iso,
                            disc,
                        )
                        updated = VerifiedPrevCloseRecord(
                            **{**asdict(locked_existing), "discrepancy": disc, "cache_hit": True}
                        )
                        self._cache[key] = updated
                        self._persist_disk_cache_locked()
                        return updated
                    return VerifiedPrevCloseRecord(
                        **{
                            **asdict(locked_existing),
                            "cache_hit": True,
                            "status": PrevCloseStatus.CACHE_VERIFIED,
                        }
                    )
                if fresh.is_verified:
                    self._cache[key] = fresh
                    self._persist_disk_cache_locked()
            logger.info(
                "PREV_CLOSE_AUDIT symbol=%s broker=%s session=%s prev=%s close=%s "
                "source=%s status=%s cache_hit=%s reason=%s",
                fresh.symbol,
                fresh.broker,
                fresh.session_date,
                fresh.prev_trading_date,
                fresh.close,
                fresh.source,
                fresh.status.value,
                fresh.cache_hit,
                fresh.reason,
            )
            return fresh
        finally:
            with self._lock:
                self._inflight.pop(key, None)
            wait_evt.set()

    def _fetch_and_validate_daily(
        self,
        adapter: Any,
        symbol: str,
        venue_sym: str,
        exchange: str,
        session_day: date,
        prev_day: date,
    ) -> VerifiedPrevCloseRecord:
        session_iso = session_day.isoformat()
        prev_iso = prev_day.isoformat()
        now_dt = self._clock()
        now_iso = now_dt.isoformat()
        if adapter is None or not callable(getattr(adapter, "history", None)):
            return VerifiedPrevCloseRecord(
                symbol=symbol,
                venue_symbol=venue_sym,
                broker=self._broker_name,
                exchange=exchange,
                session_date=session_iso,
                prev_trading_date=prev_iso,
                close=None,
                source="broker_daily_history",
                retrieved_at=now_iso,
                cache_hit=False,
                status=PrevCloseStatus.MISSING_DATA,
                adjustment_basis=self._adjustment_basis,
                reason="broker adapter lacks historical Daily Candle API",
            )
        # Fetch bounded range spanning prev_day through prev_day end (never today).
        from_dt = datetime.combine(prev_day - timedelta(days=2), dtime(0, 0), tzinfo=VENUE_TZ)
        to_dt = datetime.combine(prev_day, dtime(23, 59, 59), tzinfo=VENUE_TZ)
        raw_rows: Any = None
        last_exc: Exception | None = None
        for attempt in range(self._max_retries + 1):
            with self._lock:
                self._api_calls += 1
            try:
                raw_rows = adapter.history(
                    venue_sym,
                    "D",
                    int(from_dt.timestamp()),
                    int(to_dt.timestamp()),
                )
                last_exc = None
                break
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                if _is_rate_limit_or_circuit_error(exc):
                    break
                if attempt < self._max_retries and self._retry_backoff_s > 0.0:
                    self._sleep(self._retry_backoff_s * (2**attempt))
        if last_exc is not None:
            return VerifiedPrevCloseRecord(
                symbol=symbol,
                venue_symbol=venue_sym,
                broker=self._broker_name,
                exchange=exchange,
                session_date=session_iso,
                prev_trading_date=prev_iso,
                close=None,
                source="broker_daily_history",
                retrieved_at=now_iso,
                cache_hit=False,
                status=PrevCloseStatus.MISSING_DATA,
                adjustment_basis=self._adjustment_basis,
                reason=(
                    f"daily history fetch failed after {self._max_retries + 1} attempts: {last_exc}"
                ),
            )
        if not raw_rows:
            return VerifiedPrevCloseRecord(
                symbol=symbol,
                venue_symbol=venue_sym,
                broker=self._broker_name,
                exchange=exchange,
                session_date=session_iso,
                prev_trading_date=prev_iso,
                close=None,
                source="broker_daily_history",
                retrieved_at=now_iso,
                cache_hit=False,
                status=PrevCloseStatus.MISSING_DATA,
                adjustment_basis=self._adjustment_basis,
                reason=f"no Daily Candle returned for {prev_iso}",
            )

        by_date: dict[str, tuple[float, float, float, float, int]] = {}
        future_or_today: list[str] = []
        for raw in raw_rows:
            parsed = _parse_candle_row(raw)
            if parsed is None:
                return VerifiedPrevCloseRecord(
                    symbol=symbol,
                    venue_symbol=venue_sym,
                    broker=self._broker_name,
                    exchange=exchange,
                    session_date=session_iso,
                    prev_trading_date=prev_iso,
                    close=None,
                    source="broker_daily_history",
                    retrieved_at=now_iso,
                    cache_hit=False,
                    status=PrevCloseStatus.INVALID_DATA,
                    adjustment_basis=self._adjustment_basis,
                    reason="malformed or invalid OHLC Daily Candle row",
                )
            dt, o, h, lo, c, v = parsed
            d_iso = dt.date().isoformat()
            if dt.date() >= session_day or dt.date() > now_dt.date():
                future_or_today.append(d_iso)
                continue
            ohlc = (o, h, lo, c, v)
            existing = by_date.get(d_iso)
            if existing is not None and existing != ohlc:
                return VerifiedPrevCloseRecord(
                    symbol=symbol,
                    venue_symbol=venue_sym,
                    broker=self._broker_name,
                    exchange=exchange,
                    session_date=session_iso,
                    prev_trading_date=prev_iso,
                    close=None,
                    source="broker_daily_history",
                    retrieved_at=now_iso,
                    cache_hit=False,
                    status=PrevCloseStatus.INVALID_DATA,
                    adjustment_basis=self._adjustment_basis,
                    reason=f"conflicting duplicate Daily Candle rows for {d_iso}",
                )
            by_date[d_iso] = ohlc

        if prev_iso not in by_date:
            latest_seen = max(by_date.keys()) if by_date else ""
            if latest_seen:
                return VerifiedPrevCloseRecord(
                    symbol=symbol,
                    venue_symbol=venue_sym,
                    broker=self._broker_name,
                    exchange=exchange,
                    session_date=session_iso,
                    prev_trading_date=prev_iso,
                    close=None,
                    source="broker_daily_history",
                    retrieved_at=now_iso,
                    cache_hit=False,
                    status=PrevCloseStatus.DATE_MISMATCH,
                    adjustment_basis=self._adjustment_basis,
                    reason=(
                        f"expected previous trading date {prev_iso}, "
                        f"broker returned latest prior date {latest_seen}"
                    ),
                )
            return VerifiedPrevCloseRecord(
                symbol=symbol,
                venue_symbol=venue_sym,
                broker=self._broker_name,
                exchange=exchange,
                session_date=session_iso,
                prev_trading_date=prev_iso,
                close=None,
                source="broker_daily_history",
                retrieved_at=now_iso,
                cache_hit=False,
                status=PrevCloseStatus.DATE_MISMATCH
                if future_or_today
                else PrevCloseStatus.MISSING_DATA,
                adjustment_basis=self._adjustment_basis,
                reason=(
                    f"only incomplete/current-or-future Daily Candle returned ({future_or_today})"
                    if future_or_today
                    else f"missing Daily Candle for {prev_iso}"
                ),
            )

        _o, _h, _lo, close_px, _v = by_date[prev_iso]
        if not math.isfinite(close_px) or close_px <= 0.0:
            return VerifiedPrevCloseRecord(
                symbol=symbol,
                venue_symbol=venue_sym,
                broker=self._broker_name,
                exchange=exchange,
                session_date=session_iso,
                prev_trading_date=prev_iso,
                close=None,
                source="broker_daily_history",
                retrieved_at=now_iso,
                cache_hit=False,
                status=PrevCloseStatus.INVALID_DATA,
                adjustment_basis=self._adjustment_basis,
                reason=f"non-positive or non-finite Daily Close ({close_px})",
            )
        return VerifiedPrevCloseRecord(
            symbol=symbol,
            venue_symbol=venue_sym,
            broker=self._broker_name,
            exchange=exchange,
            session_date=session_iso,
            prev_trading_date=prev_iso,
            close=float(close_px),
            source="broker_daily_history",
            retrieved_at=now_iso,
            cache_hit=False,
            status=PrevCloseStatus.VERIFIED,
            adjustment_basis=self._adjustment_basis,
            reason="",
        )


class ObrBrokerCandleService:
    """Single source of completed broker-1m strategy candles for OBR C1C4 LIVE."""

    def __init__(
        self,
        *,
        broker_name: str = "fyers",
        prev_close_manager: VerifiedPrevCloseManager | None = None,
        calendar: Any = None,
        min_coverage_ratio: float = 1.0,
        max_retries: int = 2,
        retry_backoff_s: float = 0.05,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self._broker_name = str(broker_name or "").strip().lower()
        self._calendar = calendar
        self._prev_close_mgr = prev_close_manager or VerifiedPrevCloseManager(
            broker_name=self._broker_name,
            calendar=self._calendar,
            max_retries=max_retries,
            retry_backoff_s=retry_backoff_s,
            sleep_fn=sleep_fn,
            clock_fn=clock_fn,
        )
        self._min_coverage_ratio = max(0.0, min(1.0, float(min_coverage_ratio)))
        self._max_retries = max(0, int(max_retries))
        self._retry_backoff_s = max(0.0, float(retry_backoff_s))
        self._sleep = sleep_fn
        self._clock = clock_fn or (lambda: datetime.now(VENUE_TZ))
        self._lock = threading.Lock()
        self._window_cache: dict[tuple[str, str, str, str, str], WindowCandle] = {}
        self._inflight: dict[tuple[str, str, str, str, str], threading.Event] = {}
        self._api_calls = 0
        self._cache_hits = 0
        self._dedup_hits = 0

    @property
    def prev_close_manager(self) -> VerifiedPrevCloseManager:
        return self._prev_close_mgr

    @property
    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "minute_api_calls": self._api_calls,
                "minute_cache_hits": self._cache_hits,
                "minute_dedup_hits": self._dedup_hits,
                "cached_windows": len(self._window_cache),
                "prev_close": self._prev_close_mgr.stats,
            }

    def fetch_completed_window(
        self,
        adapter: Any,
        symbol: str,
        session_date: date | str,
        start_hm: tuple[int, int],
        end_hm: tuple[int, int],
        *,
        now_dt: datetime | None = None,
    ) -> tuple[WindowCandle | None, str]:
        """Fetch and validate one completed ``[start, end)`` 1-minute broker window.

        Always requests ``range_to = end - 60s`` AND filters client-side with
        strict half-open ``start <= candle_dt < end`` in IST so neither inclusive
        nor exclusive broker API semantics can bleed the next candle.
        """
        s_day = date.fromisoformat(session_date) if isinstance(session_date, str) else session_date
        session_iso = s_day.isoformat()
        now = now_dt or self._clock()
        now = now.replace(tzinfo=VENUE_TZ) if now.tzinfo is None else now.astimezone(VENUE_TZ)
        _ex, venue_sym, _ser = canonical_venue_symbol(symbol)
        if not venue_sym:
            return None, "invalid instrument identity"
        win_start = datetime.combine(s_day, dtime(*start_hm), tzinfo=VENUE_TZ)
        win_end = datetime.combine(s_day, dtime(*end_hm), tzinfo=VENUE_TZ)
        if win_end <= win_start:
            return None, "invalid window bounds"
        if now < win_end:
            return (
                None,
                f"window {win_start.strftime('%H:%M')}-{win_end.strftime('%H:%M')} not completed",
            )
        expected_minutes = int((win_end - win_start).total_seconds() // 60)
        if expected_minutes <= 0:
            return None, "empty window duration"
        key = (
            self._broker_name,
            venue_sym,
            session_iso,
            win_start.strftime("%Y-%m-%d %H:%M:%S"),
            win_end.strftime("%Y-%m-%d %H:%M:%S"),
        )
        wait_evt: threading.Event | None = None
        is_owner = False
        with self._lock:
            cached = self._window_cache.get(key)
            if cached is not None:
                self._cache_hits += 1
                return cached, ""
            inflight = self._inflight.get(key)
            if inflight is not None:
                wait_evt = inflight
                self._dedup_hits += 1
            else:
                wait_evt = threading.Event()
                self._inflight[key] = wait_evt
                is_owner = True

        if not is_owner:
            assert wait_evt is not None
            wait_evt.wait(timeout=30.0)
            with self._lock:
                cached = self._window_cache.get(key)
                if cached is not None:
                    return cached, ""
            return None, "in-flight 1m window fetch failed or timed out"

        try:
            if adapter is None or not callable(getattr(adapter, "history", None)):
                return None, "broker adapter lacks historical 1m API"
            # Inclusive-safe request bound: end - 60s covers up to HH:(MM-1):00.
            api_from = int(win_start.timestamp())
            api_to = int((win_end - timedelta(seconds=60)).timestamp())
            raw_rows: Any = None
            last_exc: Exception | None = None
            for attempt in range(self._max_retries + 1):
                with self._lock:
                    self._api_calls += 1
                try:
                    raw_rows = adapter.history(venue_sym, "1", api_from, api_to)
                    last_exc = None
                    break
                except Exception as exc:  # noqa: BLE001
                    last_exc = exc
                    if _is_rate_limit_or_circuit_error(exc):
                        break
                    if attempt < self._max_retries and self._retry_backoff_s > 0.0:
                        self._sleep(self._retry_backoff_s * (2**attempt))
            if last_exc is not None:
                return None, f"1m history fetch failed: {last_exc}"
            if not raw_rows:
                return None, (
                    f"no 1m candles returned for "
                    f"{win_start.strftime('%H:%M')}-{win_end.strftime('%H:%M')}"
                )
            by_minute: dict[str, tuple[datetime, float, float, float, float, int]] = {}
            for raw in raw_rows:
                parsed = _parse_candle_row(raw)
                if parsed is None:
                    return None, "malformed or invalid OHLC 1m candle row"
                dt, o, h, lo, c, v = parsed
                # Strict half-open IST boundary filter: never bleed next candle!
                if dt < win_start or dt >= win_end:
                    continue
                if dt.date() != s_day:
                    continue
                m_key = dt.strftime("%Y-%m-%d %H:%M")
                prev = by_minute.get(m_key)
                if prev is not None and prev[1:] != (o, h, lo, c, v):
                    return None, f"conflicting duplicate 1m rows at {m_key}"
                by_minute[m_key] = (dt, o, h, lo, c, v)
            if not by_minute:
                return None, (
                    f"zero in-window 1m candles for "
                    f"{win_start.strftime('%H:%M')}-{win_end.strftime('%H:%M')}"
                )
            min_needed = max(1, math.ceil(expected_minutes * self._min_coverage_ratio))
            if len(by_minute) < min_needed:
                win_lbl = f"{win_start.strftime('%H:%M')}-{win_end.strftime('%H:%M')}"
                return None, (
                    f"incomplete 1m window {win_lbl}: "
                    f"got {len(by_minute)}/{expected_minutes} bars (min {min_needed})"
                )
            ordered = sorted(by_minute.values(), key=lambda row: row[0])
            window = WindowCandle(
                symbol=symbol,
                venue_symbol=venue_sym,
                session_date=session_iso,
                window_start=win_start.strftime("%Y-%m-%d %H:%M:%S"),
                window_end=win_end.strftime("%Y-%m-%d %H:%M:%S"),
                open=ordered[0][1],
                high=max(r[2] for r in ordered),
                low=min(r[3] for r in ordered),
                close=ordered[-1][4],
                volume=sum(r[5] for r in ordered),
                constituent_count=len(ordered),
                expected_count=expected_minutes,
            )
            with self._lock:
                self._window_cache[key] = window
            return window, ""
        finally:
            with self._lock:
                self._inflight.pop(key, None)
            wait_evt.set()

    def evaluate_obr_session(
        self,
        adapter: Any,
        symbol: str,
        session_date: date | str,
        *,
        now_dt: datetime | None = None,
        candle_minutes: int = DEFAULT_CANDLE_MINUTES,
        c1_threshold_pct: float | Decimal | str = C1_THRESHOLD_PCT,
        c4_threshold_pct: float | Decimal | str = C4_THRESHOLD_PCT,
        exit_hm: tuple[int, int] = (15, 15),
    ) -> ObrSessionCandles:
        """Build identical OBR C1C4 strategy state from broker Daily + 1m history.

        Works identically across normal start, mid-session start, restart recovery,
        and reconnect. Post-break Reference High invalidation uses unified ``>=``.
        """
        s_day = date.fromisoformat(session_date) if isinstance(session_date, str) else session_date
        session_iso = s_day.isoformat()
        now = now_dt or self._clock()
        now = now.replace(tzinfo=VENUE_TZ) if now.tzinfo is None else now.astimezone(VENUE_TZ)
        _ex, venue_sym, _ser = canonical_venue_symbol(symbol)
        reasons: list[str] = []

        pc_rec = self._prev_close_mgr.get_verified_prev_close(adapter, symbol, s_day)
        if not pc_rec.is_verified:
            reasons.append(f"prev_close {pc_rec.status.value}: {pc_rec.reason}")

        c1: WindowCandle | None = None
        c3_ref: WindowCandle | None = None
        c4: WindowCandle | None = None
        c1_pct: float | None = None
        c4_pct: float | None = None
        c1_ok = False
        c4_ok = False
        meta_pass = False

        if now >= datetime.combine(s_day, dtime(*C1_END_HM), tzinfo=VENUE_TZ):
            c1, err = self.fetch_completed_window(
                adapter, symbol, s_day, C1_START_HM, C1_END_HM, now_dt=now
            )
            if err:
                reasons.append(f"C1: {err}")
            elif c1 is not None and pc_rec.is_verified and pc_rec.close is not None:
                c1_pct_dec = exact_range_pct(c1.high, c1.low, pc_rec.close)
                c1_pct = float(c1_pct_dec) if c1_pct_dec is not None else None
                c1_ok = meets_range_threshold_pct(c1.high, c1.low, pc_rec.close, c1_threshold_pct)
                logger.info(
                    "OBR_C1_AUDIT symbol=%s session=%s prev_close=%s high=%s low=%s c1_pct=%s "
                    "threshold=%s pass=%s",
                    symbol,
                    session_iso,
                    pc_rec.close,
                    c1.high,
                    c1.low,
                    f"{c1_pct_dec:.6f}" if c1_pct_dec is not None else "None",
                    c1_threshold_pct,
                    c1_ok,
                )

        if now >= datetime.combine(s_day, dtime(*C3_END_HM), tzinfo=VENUE_TZ):
            c3_ref, err = self.fetch_completed_window(
                adapter, symbol, s_day, C3_START_HM, C3_END_HM, now_dt=now
            )
            if err:
                reasons.append(f"C3_REF: {err}")

        if now >= datetime.combine(s_day, dtime(*C4_END_HM), tzinfo=VENUE_TZ):
            c4, err = self.fetch_completed_window(
                adapter, symbol, s_day, C4_START_HM, C4_END_HM, now_dt=now
            )
            if err:
                reasons.append(f"C4: {err}")
            elif c4 is not None and pc_rec.is_verified and pc_rec.close is not None:
                c4_pct_dec = exact_range_pct(c4.high, c4.low, pc_rec.close)
                c4_pct = float(c4_pct_dec) if c4_pct_dec is not None else None
                c4_ok = meets_range_threshold_pct(c4.high, c4.low, pc_rec.close, c4_threshold_pct)
                meta_pass = c1_ok and c4_ok
                logger.info(
                    "OBR_C4_AUDIT symbol=%s session=%s prev_close=%s high=%s low=%s "
                    "c1_pct=%s c4_pct=%s c1_thr=%s c4_thr=%s meta_pass=%s",
                    symbol,
                    session_iso,
                    pc_rec.close,
                    c4.high,
                    c4.low,
                    f"{c1_pct:.6f}" if c1_pct is not None else "None",
                    f"{c4_pct_dec:.6f}" if c4_pct_dec is not None else "None",
                    c1_threshold_pct,
                    c4_threshold_pct,
                    meta_pass,
                )

        break_candles: list[WindowCandle] = []
        break_low: float | None = None
        break_window_start = ""
        invalidated_up = False
        if c3_ref is not None:
            cur_start = datetime.combine(s_day, dtime(*C4_START_HM), tzinfo=VENUE_TZ)
            exit_dt = datetime.combine(s_day, dtime(*exit_hm), tzinfo=VENUE_TZ)
            step = timedelta(minutes=max(1, int(candle_minutes)))
            while cur_start < exit_dt:
                cur_end = min(cur_start + step, exit_dt)
                if now < cur_end:
                    break
                win, err = self.fetch_completed_window(
                    adapter,
                    symbol,
                    s_day,
                    (cur_start.hour, cur_start.minute),
                    (cur_end.hour, cur_end.minute),
                    now_dt=now,
                )
                if err or win is None:
                    reasons.append(f"BREAK {cur_start.strftime('%H:%M')}: {err}")
                    break
                break_candles.append(win)
                if break_low is None and not invalidated_up:
                    if win.high > c3_ref.high:
                        invalidated_up = True
                    elif win.low < c3_ref.low:
                        break_low = win.low
                        break_window_start = win.window_start
                elif break_low is not None and not invalidated_up and win.high >= c3_ref.high:
                    # Unified >= rule (resolves original ZIP L3521 >= vs L2171 >):
                    # post-break touch OR breach of ref_high invalidates pending setup.
                    invalidated_up = True
                    break_low = None
                    break_window_start = ""
                cur_start = cur_end

        status = "VERIFIED" if not reasons else "BLOCKED"
        return ObrSessionCandles(
            symbol=symbol,
            venue_symbol=venue_sym,
            session_date=session_iso,
            prev_close=pc_rec,
            c1=c1,
            c3_ref=c3_ref,
            c4=c4,
            c1_pct=c1_pct,
            c4_pct=c4_pct,
            meta_pass=meta_pass,
            break_candles=tuple(break_candles),
            break_low=break_low,
            break_window_start=break_window_start,
            invalidated_up=invalidated_up,
            status=status,
            reasons=tuple(reasons),
        )


__all__ = [
    "C1_END_HM",
    "C1_START_HM",
    "C1_THRESHOLD_PCT",
    "C3_END_HM",
    "C3_START_HM",
    "C4_END_HM",
    "C4_START_HM",
    "C4_THRESHOLD_PCT",
    "DEFAULT_ADJUSTMENT_BASIS",
    "ObrBrokerCandleService",
    "ObrSessionCandles",
    "PrevCloseStatus",
    "VENUE_TZ",
    "VerifiedPrevCloseManager",
    "VerifiedPrevCloseRecord",
    "WindowCandle",
    "canonical_venue_symbol",
]
