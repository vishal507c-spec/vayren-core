"""Real-time provisional 15m candle builder, guarded closer, and gap/revision reconciler.

Design (VAYREN Phase 4, AI_ENTRY.md §1):
- Runs in APP composition (`src/app/services/`, Python-owned orchestration) while
  reusing the Rust `market.native_aggregate` kernel (`bucket_start`, `aggregate`)
  and canonical guards in `data.candle_store`, `data.candle_policy`, and
  `data.settings` (`NSE_SPECIAL_SESSIONS`, `EXCLUDED_SESSIONS`).
- Builds ONE in-memory provisional `15m` bar per active chart symbol from live
  verified venue ticks without touching the UI thread or reloading 63k-row DBs.
- Only closes & persists verified `15m` candles into `<data_dir>/<SYMBOL>.db`
  inside `store_write_lock`. Derived timeframes (`30m`/`45m`/`1h`/...) are
  aggregated strictly in-memory for display and are NEVER persisted to SQLite.
- Provisional bars never enter `MarketDataService` (Lab / Backtest / Strategy).
"""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from app.services.candle_reconciliation_service import (
    ConflictResolutionPolicy,
    guarded_replace_15m_candle,
    load_live_tick_written_stamps,
    ohlcv_equal,
    record_live_tick_written_stamp,
    summarize_unresolved_mismatches,
)
from data.candle_policy import VENUE_TZ, is_excluded
from data.candle_store import (
    BASE_STORE_INTERVAL,
    BASE_STORE_SECONDS,
    StoreWriteLockBusyError,
    allowed_closed_15m_slots_for_day,
    current_store_writer,
    detect_symbol_ambiguity,
    inspect_range_coverage,
    inspect_store_interval,
    is_nse_trading_day,
    is_valid_15m_ohlcv_row,
    normalize_store_symbol,
    resolve_store_read_path,
    session_windows_for_day,
    store_write_lock,
    write_candles,
)
from data.settings import special_session_status
from market import native_aggregate, native_timeframe

logger = logging.getLogger(__name__)

_SESSION_ANCHOR = "09:15"
MAX_FUTURE_TICK_SKEW_S = 5.0
MAX_AUDIT_SAMPLE_ITEMS = 12


@dataclass
class _Live15mBucket:
    symbol: str
    candle_time: str
    end_dt: datetime
    open: float
    high: float
    low: float
    close: float
    volume: int
    tick_count: int = 1
    volume_unverified: bool = False
    stream_interrupted: bool = False
    last_tick_dt: datetime | None = None
    last_raw_vol: float | None = None
    last_raw_vol_kind: str = "unverified"


@dataclass(frozen=True)
class Closed15mBar:
    """One verified closed 15m candle produced from live stream or history."""

    candle_time: str
    open: float
    high: float
    low: float
    close: float
    volume: int
    source: str
    volume_unverified: bool = False


@dataclass
class _ReconcileTask:
    symbol: str
    start_dt: datetime
    end_dt: datetime
    slots: tuple[str, ...]
    reason: str


@dataclass
class _SymbolRuntime:
    symbol: str
    generation: int
    open_bucket: _Live15mBucket | None = None
    last_closed_stamp: str = ""
    last_cum_dayvol: float | None = None
    last_cum_day_date: str = ""
    pending_persist: list[tuple[str, float, float, float, float, int, bool]] = field(
        default_factory=list
    )
    pending_reconcile_slots: set[str] = field(default_factory=set)
    live_written_stamps: set[str] = field(default_factory=set)
    newly_closed_15m: deque[Closed15mBar] = field(default_factory=lambda: deque(maxlen=200))
    revisions: deque[dict[str, Any]] = field(
        default_factory=lambda: deque(maxlen=MAX_AUDIT_SAMPLE_ITEMS)
    )
    duplicates_dropped: int = 0
    late_ticks_dropped: int = 0
    clock_drift_dropped: int = 0
    volume_reset_detected: bool = False
    last_tick_dt: datetime | None = None
    last_tick_mono: float | None = None
    last_tick_iso: str = ""
    tick_seq: int = 0
    last_ltp: float | None = None
    prev_close: float | None = None
    prev_close_day: str = ""
    connection_state: str = "DISCONNECTED"
    connection_reason: str = ""
    market_open: bool = False
    session_label: str = "CLOSED"
    gap_summary: str = ""
    missing_count: int = 0
    unverified_special_days: tuple[str, ...] = ()
    last_error: str = ""
    persist_defer_logged_at: float = 0.0


def _parse_naive_ist(raw: Any) -> datetime | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, datetime):
        if raw.tzinfo is not None:
            return raw.astimezone(VENUE_TZ).replace(tzinfo=None)
        return raw
    if isinstance(raw, (int, float)):
        ep = float(raw)
        if not math.isfinite(ep) or ep <= 0:
            return None
        if ep > 1e14:
            ep /= 1_000_000.0
        elif ep > 1e11:
            ep /= 1000.0
        try:
            return datetime.fromtimestamp(ep, tz=VENUE_TZ).replace(tzinfo=None)
        except (OSError, OverflowError, ValueError):
            return None
    s = str(raw).strip()
    if not s:
        return None
    try:
        ep = float(s)
        if math.isfinite(ep) and ep > 0:
            if ep > 1e14:
                ep /= 1_000_000.0
            elif ep > 1e11:
                ep /= 1000.0
            return datetime.fromtimestamp(ep, tz=VENUE_TZ).replace(tzinfo=None)
    except (ValueError, OSError, OverflowError):
        pass
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is not None:
            return dt.astimezone(VENUE_TZ).replace(tzinfo=None)
        return dt
    except ValueError:
        pass
    if len(s) >= 19 and s[4] == "-" and s[7] == "-":
        try:
            return datetime.strptime(f"{s[:10]} {s[11:19]}", "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
    return None


def _now_naive_ist(now_ist: datetime | None = None) -> datetime:
    if now_ist is None:
        return datetime.now(VENUE_TZ).replace(tzinfo=None)
    if now_ist.tzinfo is not None:
        return now_ist.astimezone(VENUE_TZ).replace(tzinfo=None)
    return now_ist


def _bars_equal(
    a: tuple[float, float, float, float, int], b: tuple[float, float, float, float, int]
) -> bool:
    return (
        abs(a[0] - b[0]) <= 1e-6
        and abs(a[1] - b[1]) <= 1e-6
        and abs(a[2] - b[2]) <= 1e-6
        and abs(a[3] - b[3]) <= 1e-6
        and int(a[4]) == int(b[4])
    )


def _to_epoch_rows(
    rows: Sequence[tuple[str, float, float, float, float, int]],
) -> list[tuple[int, float, float, float, float, int]]:
    out: list[tuple[int, float, float, float, float, int]] = []
    for ts, o, h, low, c, v in rows:
        dt = datetime.strptime(ts[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=VENUE_TZ)
        out.append((int(dt.timestamp()), o, h, low, c, int(v)))
    return out


class LiveMarketCandleService:
    """In-memory provisional 15m candle builder with guarded SQLite closing & reconciliation."""

    def __init__(
        self,
        data_dir: str | Path,
        *,
        history_fn: Callable[[str, str, datetime, datetime], Sequence[Any]] | None = None,
        security_category: str | None = None,
        revision_policy: str = "accept_broker_on_live_bar",
        conflict_policy: ConflictResolutionPolicy | None = None,
        on_closed_bar: Callable[[str, tuple[str, float, float, float, float, int, bool]], None]
        | None = None,
        skip_local_persist: bool = False,
    ) -> None:
        self._data_dir = Path(data_dir)
        self._data_dir.mkdir(parents=True, exist_ok=True)
        self._history_fn = history_fn
        self._security_category = security_category
        self._revision_policy = revision_policy
        self._conflict_policy = conflict_policy or ConflictResolutionPolicy()
        self._on_closed_bar = on_closed_bar
        self._skip_local_persist = bool(skip_local_persist)
        self._lock = threading.RLock()
        self._anchor_s = int(native_aggregate.session_anchor_seconds(_SESSION_ANCHOR))
        self._active_symbol: str = ""
        self._active_timeframe: str = BASE_STORE_INTERVAL
        self._series_generation: int = 0
        self._formation_symbols: set[str] = set()
        self._runtimes: dict[str, _SymbolRuntime] = {}
        # Per-day calendar cache (Phase-2 perf): session windows, allowed
        # 15m slots and special-session verdict are pure functions of
        # (date, security_category) for the whole day; recomputing them per
        # tick measured 0.43ms/tick. TTL-bounded so a mid-session calendar
        # edit still lands within a minute; date rollover keys naturally.
        self._day_meta_cache: dict[tuple[Any, Any], tuple[float, Any, Any, Any, Any]] = {}
        self._revisions_dir = self._data_dir / "live" / "candle_revisions"

    def set_formation_symbols(self, symbols: Any) -> tuple[str, ...]:
        """Universe symbols whose ticks form candles even when not chart-active.

        Tick ingestion accepts the active chart symbol plus this formation
        set, so every LIVE-universe symbol gets provisional 15m candles from
        the WebSocket stream independent of which chart is open.
        """
        cleaned: set[str] = set()
        for raw in symbols or ():
            try:
                norm = normalize_store_symbol(str(raw))
            except ValueError:
                continue
            cleaned.add(norm[:-3] if norm.endswith("-EQ") else norm)
        with self._lock:
            self._formation_symbols = cleaned
        return tuple(sorted(cleaned))

    def formation_symbols(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._formation_symbols))

    def select_series(
        self,
        symbol: str,
        timeframe: str = BASE_STORE_INTERVAL,
        *,
        now_ist: datetime | None = None,
    ) -> dict[str, Any]:
        """Switch active chart series, bumping generation and seeding last closed watermark."""
        clean_sym = normalize_store_symbol(symbol)
        bare_sym = clean_sym[:-3] if clean_sym.endswith("-EQ") else clean_sym
        tf = str(timeframe or BASE_STORE_INTERVAL).strip() or BASE_STORE_INTERVAL
        with self._lock:
            self._series_generation += 1
            gen = self._series_generation
            self._active_symbol = bare_sym
            self._active_timeframe = tf
            rt = self._get_or_init_runtime_locked(bare_sym, gen)
            rt.generation = gen
            rt.newly_closed_15m.clear()
            now_naive = _now_naive_ist(now_ist)
            self._refresh_calendar_status_locked(rt, now_naive)
            self._refresh_db_watermark_locked(rt)
            return {
                "symbol": bare_sym,
                "timeframe": tf,
                "series_generation": gen,
                "last_closed_stamp": rt.last_closed_stamp,
            }

    def _get_or_init_runtime_locked(self, symbol: str, generation: int) -> _SymbolRuntime:
        rt = self._runtimes.get(symbol)
        if rt is None:
            rt = _SymbolRuntime(symbol=symbol, generation=generation)
            self._runtimes[symbol] = rt
            self._refresh_db_watermark_locked(rt)
            rt.live_written_stamps.update(load_live_tick_written_stamps(self._data_dir, symbol))
        return rt

    def _resolve_read_db_locked(self, symbol: str) -> Path | None:
        try:
            ambig = detect_symbol_ambiguity(self._data_dir, symbol)
            if ambig is not None:
                return None
            path = resolve_store_read_path(self._data_dir, symbol)
            return path if path.is_file() else None
        except ValueError:
            return None

    def _refresh_db_watermark_locked(self, rt: _SymbolRuntime) -> None:
        path = self._resolve_read_db_locked(rt.symbol)
        if path is None:
            return
        with contextlib.suppress(sqlite3.Error, OSError):
            con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
            try:
                row = con.execute("SELECT MAX(candle_time) FROM ohlcv").fetchone()
                if row and row[0]:
                    last = str(row[0])
                    if not rt.last_closed_stamp or last > rt.last_closed_stamp:
                        rt.last_closed_stamp = last
                today_str = datetime.now(VENUE_TZ).strftime("%Y-%m-%d")
                if rt.prev_close_day != today_str:
                    prev_row = con.execute(
                        "SELECT close FROM ohlcv WHERE candle_time < ? "
                        "ORDER BY candle_time DESC LIMIT 1",
                        (f"{today_str} 00:00:00",),
                    ).fetchone()
                    if prev_row is not None and prev_row[0] is not None:
                        p = float(prev_row[0])
                        if math.isfinite(p) and p > 0.0:
                            rt.prev_close = p
                    rt.prev_close_day = today_str
            finally:
                con.close()

    def _refresh_calendar_status_locked(self, rt: _SymbolRuntime, now_naive: datetime) -> None:
        day = now_naive.date()
        sp_status, sp_reason = special_session_status(day)
        if sp_status == "UNVERIFIED":
            rt.market_open = False
            rt.session_label = "UNVERIFIED_SESSION"
            if sp_reason:
                rt.last_error = sp_reason
            if day.isoformat() not in rt.unverified_special_days:
                rt.unverified_special_days = (*rt.unverified_special_days, day.isoformat())
            return
        if not is_nse_trading_day(day):
            rt.market_open = False
            rt.session_label = "CLOSED"
            return
        windows = session_windows_for_day(day, security_category=self._security_category)
        rt.market_open = any(s <= now_naive < e for s, e in windows)
        rt.session_label = "OPEN" if rt.market_open else "CLOSED"

    def note_stream_status(
        self,
        symbol: str,
        *,
        connected: bool,
        reason: str = "",
        data_age_s: float | None = None,
        now_ist: datetime | None = None,
    ) -> None:
        """Update transport link health & mark interrupted open bucket on mid-bar disconnects."""
        clean = normalize_store_symbol(symbol)
        bare = clean[:-3] if clean.endswith("-EQ") else clean
        now_naive = _now_naive_ist(now_ist)
        with self._lock:
            rt = self._get_or_init_runtime_locked(bare, self._series_generation)
            prev = rt.connection_state
            self._refresh_calendar_status_locked(rt, now_naive)
            rt.connection_reason = str(reason or "")
            if not connected:
                rt.connection_state = (
                    "RECONNECTING" if "reconnect" in reason.lower() else "DISCONNECTED"
                )
                if rt.open_bucket is not None and rt.market_open:
                    rt.open_bucket.stream_interrupted = True
            else:
                if data_age_s is not None and data_age_s > 120.0 and rt.market_open:
                    rt.connection_state = "STALE"
                elif prev in ("DISCONNECTED", "RECONNECTING") and rt.open_bucket is not None:
                    # A reconnect inside an active session interval means intermediate ticks
                    # may have dropped before resubscribe -> require history verification.
                    if rt.market_open:
                        rt.open_bucket.stream_interrupted = True
                    rt.connection_state = "LIVE"
                else:
                    rt.connection_state = "LIVE"

    def ingest_ticks(
        self,
        ticks: Sequence[Mapping[str, Any]],
        *,
        now_ist: datetime | None = None,
        mono_now: float | None = None,
        series_generation: int | None = None,
    ) -> dict[str, Any]:
        """Fold a batch of venue ticks for matching active symbol(s) into provisional 15m state."""
        now_naive = _now_naive_ist(now_ist)
        mono = time.monotonic() if mono_now is None else float(mono_now)
        accepted = 0
        rejected = 0

        with self._lock:
            if (
                series_generation is not None
                and self._series_generation > 0
                and series_generation != self._series_generation
            ):
                return {"accepted": 0, "rejected": len(ticks), "stale_generation": True}

            for raw in ticks:
                if not isinstance(raw, Mapping):
                    rejected += 1
                    continue
                raw_sym = str(raw.get("symbol") or "").strip()
                if not raw_sym:
                    rejected += 1
                    continue
                try:
                    norm_sym = normalize_store_symbol(raw_sym)
                except ValueError:
                    rejected += 1
                    continue
                bare_sym = norm_sym[:-3] if norm_sym.endswith("-EQ") else norm_sym
                if (
                    (self._active_symbol or self._formation_symbols)
                    and bare_sym != self._active_symbol
                    and bare_sym not in self._formation_symbols
                ):
                    rejected += 1
                    continue
                rt = self._get_or_init_runtime_locked(bare_sym, self._series_generation)
                self._refresh_calendar_status_locked(rt, now_naive)
                if self._ingest_one_locked(rt, raw, now_naive=now_naive, mono=mono):
                    accepted += 1
                else:
                    rejected += 1

            self._flush_closed_buckets_locked(now_naive)

        return {"accepted": accepted, "rejected": rejected, "stale_generation": False}

    def _day_meta(self, tick_day) -> tuple[Any, Any, Any, Any]:
        """(special_status, special_reason, windows, allowed_slots) per day.

        Cached with a 60s TTL (calendar edits land within a minute; the
        date key itself rolls over at midnight). Caller holds self._lock.
        """
        key = (tick_day, self._security_category)
        now_mono = time.monotonic()
        hit = self._day_meta_cache.get(key)
        if hit is not None and hit[0] > now_mono:
            return hit[1], hit[2], hit[3], hit[4]
        sp_status, sp_reason = special_session_status(tick_day)
        windows = session_windows_for_day(tick_day, security_category=self._security_category)
        slots = frozenset(
            allowed_closed_15m_slots_for_day(
                tick_day,
                now_ist=datetime(tick_day.year, tick_day.month, tick_day.day, 23, 59, 59),
                security_category=self._security_category,
                provider="FYERS",
            )
        )
        if len(self._day_meta_cache) > 16:
            self._day_meta_cache.clear()
        self._day_meta_cache[key] = (now_mono + 60.0, sp_status, sp_reason, windows, slots)
        return sp_status, sp_reason, windows, slots

    def _ingest_one_locked(
        self,
        rt: _SymbolRuntime,
        raw: Mapping[str, Any],
        *,
        now_naive: datetime,
        mono: float,
    ) -> bool:
        try:
            price = float(raw.get("price") or 0.0)
        except (TypeError, ValueError):
            return False
        if not math.isfinite(price) or price <= 0.0:
            return False

        raw_ltp_present = bool(raw.get("raw_ltp_present", True))
        if not raw_ltp_present:
            # Quote-only bid/ask snapshot without trade LTP cannot update candle OHLCV.
            return False

        tick_dt = _parse_naive_ist(raw.get("timestamp") or raw.get("exchange_timestamp"))
        if tick_dt is None:
            return False

        # Future clock-drift protection: never let broker/client clock skew create future bars.
        if tick_dt > now_naive + timedelta(seconds=MAX_FUTURE_TICK_SKEW_S):
            rt.clock_drift_dropped += 1
            rt.last_error = f"Ignored future tick ({tick_dt.strftime('%H:%M:%S')} > now)"
            return False

        stamp = tick_dt.strftime("%Y-%m-%d %H:%M:%S")
        if is_excluded(stamp):
            return False

        tick_day = tick_dt.date()
        sp_status, sp_reason, windows, allowed_slots = self._day_meta(tick_day)
        if sp_status == "UNVERIFIED":
            rt.last_error = sp_reason
            if tick_day.isoformat() not in rt.unverified_special_days:
                rt.unverified_special_days = (*rt.unverified_special_days, tick_day.isoformat())
            return False
        if not is_nse_trading_day(tick_day):
            return False

        if not any(w_start <= tick_dt < w_end for w_start, w_end in windows):
            # Pre-open or post-close tick must never extend/create regular trading candles.
            return False

        bucket_stamp = native_aggregate.bucket_start(stamp, BASE_STORE_SECONDS, self._anchor_s)
        if not bucket_stamp:
            return False

        if bucket_stamp not in allowed_slots:
            return False

        raw_vol_val: float | None = None
        if raw.get("volume") is not None and not isinstance(raw.get("volume"), bool):
            with contextlib.suppress(TypeError, ValueError):
                v = float(raw["volume"])
                if math.isfinite(v) and v >= 0.0:
                    raw_vol_val = v
        vol_kind = str(raw.get("volume_kind") or "").strip().lower()
        if vol_kind not in ("cumulative_day", "trade_delta", "unverified"):
            vol_kind = "cumulative_day" if raw_vol_val is not None else "unverified"

        # Exact duplicate suppression (same timestamp, price, and raw volume).
        if rt.open_bucket is not None and rt.open_bucket.last_tick_dt is not None:
            ob = rt.open_bucket
            if (
                tick_dt == ob.last_tick_dt
                and abs(price - ob.close) <= 1e-9
                and ob.last_raw_vol == raw_vol_val
                and ob.last_raw_vol_kind == vol_kind
            ):
                rt.duplicates_dropped += 1
                rt.last_tick_mono = mono
                rt.connection_state = "LIVE"
                return True

        # Reject late / out-of-order ticks strictly behind closed or active bucket.
        if rt.last_closed_stamp and bucket_stamp <= rt.last_closed_stamp:
            rt.late_ticks_dropped += 1
            rt.pending_reconcile_slots.add(bucket_stamp)
            return False
        if rt.open_bucket is not None and bucket_stamp < rt.open_bucket.candle_time:
            rt.late_ticks_dropped += 1
            rt.pending_reconcile_slots.add(bucket_stamp)
            return False
        if rt.open_bucket is not None and tick_dt < (rt.open_bucket.last_tick_dt or tick_dt):
            # Out-of-order intra-bucket tick: update H/L extremes safely, do not roll back close or
            # misread an older cumulative vol_traded_today as a volume reset!
            ob = rt.open_bucket
            ob.high = max(ob.high, price)
            ob.low = min(ob.low, price)
            ob.tick_count += 1
            if vol_kind == "unverified":
                ob.volume_unverified = True
            rt.late_ticks_dropped += 1
            rt.last_tick_mono = mono
            rt.connection_state = "LIVE"
            return True

        # Bucket rollover: handle prior active bucket & flag any skipped intermediate 15m slots.
        if rt.open_bucket is not None and bucket_stamp > rt.open_bucket.candle_time:
            prev = rt.open_bucket
            if bucket_stamp[:10] == prev.candle_time[:10]:
                same_day_slots = [
                    s for s in sorted(allowed_slots) if prev.candle_time < s < bucket_stamp
                ]
                if same_day_slots:
                    rt.pending_reconcile_slots.update(same_day_slots)
                    prev.stream_interrupted = True
            self._finalize_bucket_locked(rt, prev, now_naive=now_naive)
            rt.open_bucket = None

        # Compute honest non-negative volume delta & unverified flags.
        day_iso = tick_day.isoformat()
        if rt.last_cum_day_date and day_iso != rt.last_cum_day_date:
            # New trading session: reset cumulative counter and prior-day reset latch cleanly.
            rt.last_cum_dayvol = None
            rt.last_cum_day_date = day_iso
            rt.volume_reset_detected = False

        bucket_start_dt = datetime.fromisoformat(bucket_stamp)
        bucket_end_dt = bucket_start_dt + timedelta(seconds=BASE_STORE_SECONDS)
        mid_interval_cum_open = False
        if (
            rt.open_bucket is None
            and vol_kind == "cumulative_day"
            and raw_vol_val is not None
            and raw_vol_val >= 0.0
            and rt.last_cum_dayvol is None
        ):
            bucket_open_dt = next(
                (
                    max(bucket_start_dt, ws)
                    for ws, we in session_windows_for_day(tick_day)
                    if bucket_start_dt < we and ws < bucket_end_dt
                ),
                bucket_start_dt,
            )
            if (tick_dt - bucket_open_dt).total_seconds() > 15.0:
                mid_interval_cum_open = True

        delta_vol = 0
        vol_unverified = False
        if vol_kind == "cumulative_day" and raw_vol_val is not None:
            if rt.last_cum_dayvol is None or rt.last_cum_day_date != day_iso:
                rt.last_cum_dayvol = raw_vol_val
                rt.last_cum_day_date = day_iso
                delta_vol = 0
            elif raw_vol_val < rt.last_cum_dayvol:
                # Mid-session cumulative counter drop/reset -> never fabricate or subtract!
                rt.volume_reset_detected = True
                vol_unverified = True
                rt.last_cum_dayvol = raw_vol_val
                delta_vol = 0
            else:
                delta_vol = int(round(raw_vol_val - rt.last_cum_dayvol))
                rt.last_cum_dayvol = raw_vol_val
        elif vol_kind == "trade_delta" and raw_vol_val is not None:
            delta_vol = int(round(raw_vol_val))
        else:
            vol_unverified = True

        if rt.open_bucket is None:
            rt.open_bucket = _Live15mBucket(
                symbol=rt.symbol,
                candle_time=bucket_stamp,
                end_dt=bucket_end_dt,
                open=price,
                high=price,
                low=price,
                close=price,
                volume=delta_vol,
                tick_count=1,
                volume_unverified=vol_unverified,
                stream_interrupted=mid_interval_cum_open,
                last_tick_dt=tick_dt,
                last_raw_vol=raw_vol_val,
                last_raw_vol_kind=vol_kind,
            )
        else:
            ob = rt.open_bucket
            ob.high = max(ob.high, price)
            ob.low = min(ob.low, price)
            ob.close = price
            ob.volume += delta_vol
            ob.tick_count += 1
            if vol_unverified:
                ob.volume_unverified = True
            ob.last_tick_dt = tick_dt
            ob.last_raw_vol = raw_vol_val
            ob.last_raw_vol_kind = vol_kind

        rt.last_tick_dt = tick_dt
        rt.last_tick_mono = mono
        rt.last_tick_iso = stamp
        rt.tick_seq += 1
        rt.last_ltp = price
        rt.connection_state = "LIVE"
        return True

    def _flush_closed_buckets_locked(self, now_naive: datetime) -> None:
        for rt in self._runtimes.values():
            if rt.open_bucket is not None and now_naive >= rt.open_bucket.end_dt:
                prev = rt.open_bucket
                rt.open_bucket = None
                self._finalize_bucket_locked(rt, prev, now_naive=now_naive)
            if rt.pending_persist:
                self._retry_pending_persist_locked(rt)

    def flush_closed(self, *, now_ist: datetime | None = None) -> int:
        """Finalize any open 15m buckets whose close boundary has passed."""
        now_naive = _now_naive_ist(now_ist)
        with self._lock:
            before = sum(len(rt.pending_persist) for rt in self._runtimes.values())
            self._flush_closed_buckets_locked(now_naive)
            after = sum(len(rt.pending_persist) for rt in self._runtimes.values())
            return max(0, after - before)

    def _finalize_bucket_locked(
        self, rt: _SymbolRuntime, bucket: _Live15mBucket, *, now_naive: datetime
    ) -> None:
        """Close bucket if complete & persist to local DB; otherwise schedule reconciliation."""
        if now_naive < bucket.end_dt:
            rt.open_bucket = bucket
            return
        if (
            is_valid_15m_ohlcv_row(
                bucket.candle_time,
                bucket.open,
                bucket.high,
                bucket.low,
                bucket.close,
                bucket.volume,
            )
            is None
        ):
            rt.pending_reconcile_slots.add(bucket.candle_time)
            return

        incomplete = bucket.stream_interrupted or bucket.volume_unverified
        if incomplete:
            # Never certify partial/volume-unverified stream candle as official closed bar;
            # enqueue for historical 15m reconciliation while provisionally closing out buffer.
            rt.pending_reconcile_slots.add(bucket.candle_time)
            rt.last_closed_stamp = max(rt.last_closed_stamp, bucket.candle_time)
            return

        bar_tuple = (
            bucket.candle_time,
            bucket.open,
            bucket.high,
            bucket.low,
            bucket.close,
            int(bucket.volume),
            bucket.volume_unverified,
        )
        if self._on_closed_bar is not None:
            with contextlib.suppress(Exception):
                self._on_closed_bar(rt.symbol, bar_tuple)
        if self._skip_local_persist:
            rt.last_closed_stamp = max(rt.last_closed_stamp, bucket.candle_time)
            return
        rt.pending_persist.append(bar_tuple)
        self._retry_pending_persist_locked(rt)

    def _retry_pending_persist_locked(self, rt: _SymbolRuntime) -> None:
        if not rt.pending_persist:
            return
        try:
            ambig = detect_symbol_ambiguity(self._data_dir, rt.symbol)
            if ambig is not None:
                rt.last_error = ambig.reason
                return
            db_path = resolve_store_read_path(self._data_dir, rt.symbol)
            if db_path.is_file():
                rep = inspect_store_interval(db_path)
                if not rep.writable:
                    rt.last_error = rep.reason
                    return
            with store_write_lock(self._data_dir, owner="live-market-chart", timeout_s=0.05):
                rows_tuples = [
                    (ts, o, h, low, c, v) for ts, o, h, low, c, v, _ in rt.pending_persist
                ]
                report = write_candles(
                    self._data_dir,
                    rt.symbol,
                    _to_epoch_rows(rows_tuples),
                    interval=BASE_STORE_INTERVAL,
                )
                if report.written > 0 or report.duplicates > 0:
                    verified = self._verify_db_readback(db_path, rows_tuples)
                    for ts, o, h, low, c, v in verified:
                        rt.live_written_stamps.add(ts)
                        record_live_tick_written_stamp(self._data_dir, rt.symbol, ts)
                        if not rt.last_closed_stamp or ts > rt.last_closed_stamp:
                            rt.last_closed_stamp = ts
                        rt.newly_closed_15m.append(
                            Closed15mBar(
                                candle_time=ts,
                                open=o,
                                high=h,
                                low=low,
                                close=c,
                                volume=v,
                                source="LIVE_TICK",
                                volume_unverified=False,
                            )
                        )
                    rt.pending_persist = []
                    from app.services.candle_sync_client_service import record_tick_checkpoint

                    record_tick_checkpoint(
                        self._data_dir,
                        rt.symbol,
                        last_received_tick=rt.last_tick_iso,
                        last_locally_verified_candle=rt.last_closed_stamp,
                    )
        except StoreWriteLockBusyError:
            # Yield gracefully if HistoricalDownloadEngine or Phase 3 sync holds
            # the writer lock — but never silently: a permanently busy lock
            # froze EC2 DB writes for a full day on 14 Dec with zero log lines.
            rt.last_error = "persist deferred: store write lock busy"
            now_mono = time.monotonic()
            if now_mono - rt.persist_defer_logged_at >= 60.0:
                rt.persist_defer_logged_at = now_mono
                holder = current_store_writer(self._data_dir) or {}
                logger.warning(
                    "live candle persist deferred sym=%s holder=%s pending=%d",
                    rt.symbol,
                    holder.get("owner", "unknown"),
                    len(rt.pending_persist),
                )
            return
        except Exception as exc:  # noqa: BLE001
            rt.last_error = str(exc)

    @staticmethod
    def _verify_db_readback(
        db_path: Path, expected_rows: Sequence[tuple[str, float, float, float, float, int]]
    ) -> list[tuple[str, float, float, float, float, int]]:
        if not db_path.is_file():
            return []
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10.0)
        out: list[tuple[str, float, float, float, float, int]] = []
        try:
            for ts, o, h, low, c, v in expected_rows:
                row = con.execute(
                    "SELECT open, high, low, close, volume FROM ohlcv WHERE candle_time = ?",
                    (ts,),
                ).fetchone()
                if row is None:
                    continue
                actual = (float(row[0]), float(row[1]), float(row[2]), float(row[3]), int(row[4]))
                if _bars_equal(actual, (o, h, low, c, v)):
                    out.append((ts, *actual))
        finally:
            con.close()
        return out

    def reconcile_history(
        self,
        symbol: str,
        *,
        now_ist: datetime | None = None,
        lookback_days: int = 3,
    ) -> dict[str, Any]:
        """Reconcile missing slots & compare against broker 15m bars without silent overwrites."""
        clean = normalize_store_symbol(symbol)
        bare = clean[:-3] if clean.endswith("-EQ") else clean
        now_naive = _now_naive_ist(now_ist)
        with self._lock:
            rt = self._get_or_init_runtime_locked(bare, self._series_generation)
            self._flush_closed_buckets_locked(now_naive)
            try:
                ambig = detect_symbol_ambiguity(self._data_dir, bare)
                if ambig is not None:
                    rt.gap_summary = ambig.reason
                    logger.warning("reconcile skipped sym=%s reason=%s", bare, ambig.reason)
                    return {"ok": False, "error": ambig.reason}
                db_path = resolve_store_read_path(self._data_dir, bare)
            except ValueError as exc:
                rt.gap_summary = str(exc)
                logger.warning("reconcile skipped sym=%s reason=%s", bare, exc)
                return {"ok": False, "error": str(exc)}

            scan_from = datetime.combine(
                now_naive.date() - timedelta(days=max(0, int(lookback_days))),
                datetime.min.time(),
            )
            cov = inspect_range_coverage(
                db_path,
                scan_from,
                now_naive,
                now_ist=now_naive,
                security_category=self._security_category,
            )
            _, _, unresolved_recs = summarize_unresolved_mismatches(
                self._data_dir / "live" / "sync_ohlcv_mismatches", bare
            )
            unresolved_slots = {
                str(r.get("candle_time") or "").strip()
                for r in unresolved_recs
                if str(r.get("candle_time") or "").strip()
            }
            missing_set = (
                set(cov.missing_slots) | set(rt.pending_reconcile_slots) | unresolved_slots
            )
            # Filter out current active still-forming open bucket from closed-slot gap set.
            if rt.open_bucket is not None:
                missing_set.discard(rt.open_bucket.candle_time)

            fetched_rows: list[tuple[str, float, float, float, float, int]] = []
            fetch_err = ""
            if missing_set and self._history_fn is not None:
                from app.services.ec2_candle_buffer_service import (
                    FYERS_15M_MAX_LOOKBACK_DAYS,
                    _coalesce_missing_slots,
                )

                fyers_floor = (
                    now_naive.date() - timedelta(days=FYERS_15M_MAX_LOOKBACK_DAYS - 1)
                ).strftime("%Y-%m-%d 00:00:00")
                recoverable = sorted(s for s in missing_set if s >= fyers_floor)
                raw_hist: list[Any] = []
                for req_lo, req_hi in _coalesce_missing_slots(recoverable):
                    for attempt in range(2):
                        try:
                            chunk = list(
                                self._history_fn(bare, BASE_STORE_INTERVAL, req_lo, req_hi)
                            )
                            raw_hist.extend(chunk)
                            break
                        except Exception as exc:  # noqa: BLE001
                            fetch_err = str(exc)
                            low_e = fetch_err.lower()
                            if attempt == 1 or any(
                                t in low_e
                                for t in (
                                    "401",
                                    "403",
                                    "422",
                                    "auth",
                                    "token",
                                    "429",
                                    "rate limit",
                                    "circuit open",
                                    "too many requests",
                                    "budget shed",
                                )
                            ):
                                break

                seen_hist: dict[str, tuple[float, float, float, float, int]] = {}
                inconsistent_msg = ""
                for item in raw_hist:
                    if not isinstance(item, Mapping):
                        continue
                    item_sym = str(item.get("symbol") or "").strip()
                    if item_sym:
                        with contextlib.suppress(ValueError):
                            norm_i = normalize_store_symbol(item_sym)
                            bare_i = norm_i[:-3] if norm_i.endswith("-EQ") else norm_i
                            if bare_i != bare:
                                inconsistent_msg = (
                                    f"Broker history symbol mismatch: expected {bare}, got {bare_i}"
                                )
                                break
                    item_iv = str(item.get("interval") or item.get("resolution") or "").strip()
                    if item_iv and item_iv.lower() not in {"15", "15m"}:
                        inconsistent_msg = (
                            f"Broker history interval mismatch: expected 15m, got {item_iv!r}"
                        )
                        break
                    dt = _parse_naive_ist(item.get("date") or item.get("candle_time"))
                    if dt is None:
                        continue
                    stamp = dt.strftime("%Y-%m-%d %H:%M:%S")
                    if is_excluded(stamp):
                        continue
                    try:
                        o = float(item.get("open") or 0.0)
                        h = float(item.get("high") or 0.0)
                        low = float(item.get("low") or 0.0)
                        c = float(item.get("close") or 0.0)
                        v = int(float(item.get("volume") or 0))
                    except (TypeError, ValueError):
                        continue
                    vdt = is_valid_15m_ohlcv_row(stamp, o, h, low, c, v)
                    if vdt is None or vdt + timedelta(seconds=BASE_STORE_SECONDS) > now_naive:
                        continue
                    allowed = set(
                        allowed_closed_15m_slots_for_day(
                            vdt.date(),
                            now_ist=now_naive,
                            security_category=self._security_category,
                            provider="FYERS",
                        )
                    )
                    if stamp in allowed:
                        bar_t = (o, h, low, c, v)
                        if stamp in seen_hist and not ohlcv_equal(seen_hist[stamp], bar_t):
                            inconsistent_msg = f"Conflicting duplicate broker bars at {stamp}"
                            break
                        seen_hist[stamp] = bar_t

                if inconsistent_msg:
                    fetch_err = inconsistent_msg
                else:
                    fetched_rows = [(ts, *vals) for ts, vals in sorted(seen_hist.items())]

            revisions_added = 0
            written_new = 0
            if fetched_rows:
                existing_rows: dict[str, tuple[float, float, float, float, int]] = {}
                if db_path.is_file():
                    with contextlib.suppress(sqlite3.Error, OSError):
                        con_r = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10.0)
                        try:
                            for ts_e, oe, he, le, ce, ve in con_r.execute(
                                "SELECT candle_time, open, high, low, close, volume FROM ohlcv"
                            ).fetchall():
                                existing_rows[str(ts_e)] = (
                                    float(oe),
                                    float(he),
                                    float(le),
                                    float(ce),
                                    int(ve),
                                )
                        finally:
                            con_r.close()

                remaining_rows: list[tuple[str, float, float, float, float, int]] = []
                for row in fetched_rows:
                    stamp, o, h, low, c, v = row
                    cur_e = existing_rows.get(stamp)
                    if cur_e is not None and (
                        stamp in rt.live_written_stamps or stamp in unresolved_slots
                    ):
                        bar_tuple = (o, h, low, c, v)
                        if ohlcv_equal(cur_e, bar_tuple):
                            if stamp in unresolved_slots:
                                guarded_replace_15m_candle(
                                    self._data_dir,
                                    bare,
                                    stamp,
                                    bar_tuple,
                                    source_label="fyers_historical_reconcile",
                                    now_ist=now_naive,
                                    security_category=self._security_category,
                                    policy=self._conflict_policy,
                                    check_external_blocker=False,
                                    create_rollback_copy=False,
                                    live_tick_stamps=rt.live_written_stamps,
                                )
                            continue
                        if self._revision_policy == "accept_broker_on_live_bar":
                            act_name = (
                                "REVISED_TO_BROKER_15M"
                                if stamp in rt.live_written_stamps
                                else "CONFLICT_RESOLVED_TO_FYERS_15M"
                            )
                            rep_res = guarded_replace_15m_candle(
                                self._data_dir,
                                bare,
                                stamp,
                                bar_tuple,
                                source_label="fyers_historical_reconcile",
                                now_ist=now_naive,
                                security_category=self._security_category,
                                policy=self._conflict_policy,
                                check_external_blocker=False,
                                create_rollback_copy=False,
                                live_tick_stamps=rt.live_written_stamps,
                                revision_action_name=act_name,
                            )
                            if rep_res.get("ok"):
                                if rep_res.get("changed"):
                                    revisions_added += 1
                                    rt.newly_closed_15m.append(
                                        Closed15mBar(
                                            candle_time=stamp,
                                            open=o,
                                            high=h,
                                            low=low,
                                            close=c,
                                            volume=v,
                                            source="BROKER_REVISION",
                                        )
                                    )
                            else:
                                if rep_res.get("action") == "MANUAL_REVIEW_REQUIRED":
                                    revisions_added += 1
                                else:
                                    fetch_err = str(rep_res.get("error") or fetch_err)
                            continue
                    remaining_rows.append(row)

                if remaining_rows:
                    rem_rev, written_new = self._apply_reconciled_rows_locked(
                        rt, db_path, remaining_rows
                    )
                    revisions_added += rem_rev
                for row in fetched_rows:
                    rt.pending_reconcile_slots.discard(row[0])

            cov_after = inspect_range_coverage(
                db_path,
                scan_from,
                now_naive,
                now_ist=now_naive,
                security_category=self._security_category,
            )
            remaining = sorted(set(cov_after.missing_slots) | set(rt.pending_reconcile_slots))
            if rt.open_bucket is not None:
                remaining = [s for s in remaining if s != rt.open_bucket.candle_time]
            rt.missing_count = len(remaining)
            rt.unverified_special_days = tuple(
                sorted(set(rt.unverified_special_days) | set(cov_after.special_session_uncertain))
            )
            if fetch_err:
                rt.last_error = fetch_err
            if rt.missing_count > 0:
                rt.gap_summary = f"GAP: {rt.missing_count} missing 15m slot(s)"
            elif rt.unverified_special_days:
                rt.gap_summary = f"UNVERIFIED: {', '.join(rt.unverified_special_days)}"
            else:
                rt.gap_summary = ""
            if rt.last_tick_iso or rt.last_closed_stamp or rt.last_error:
                from app.services.candle_sync_client_service import record_tick_checkpoint

                record_tick_checkpoint(
                    self._data_dir,
                    rt.symbol,
                    last_received_tick=rt.last_tick_iso,
                    last_locally_verified_candle=rt.last_closed_stamp,
                    last_error=rt.last_error,
                )
            return {
                "ok": not fetch_err and rt.missing_count == 0,
                "written_new": written_new,
                "revisions_detected": revisions_added,
                "missing_count": rt.missing_count,
                "missing_slots": remaining[-10:],
                "unverified_special_days": list(rt.unverified_special_days),
                "error": fetch_err,
            }

    def _apply_reconciled_rows_locked(
        self,
        rt: _SymbolRuntime,
        db_path: Path,
        rows: Sequence[tuple[str, float, float, float, float, int]],
    ) -> tuple[int, int]:
        """Write missing rows via guarded writer; audit & never silently hide OHLCV differences."""
        existing: dict[str, tuple[float, float, float, float, int]] = {}
        if db_path.is_file():
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10.0)
            try:
                stamps = [r[0] for r in rows]
                for i in range(0, len(stamps), 200):
                    batch = stamps[i : i + 200]
                    ph = ",".join("?" for _ in batch)
                    for ts, o, h, low, c, v in con.execute(
                        f"SELECT candle_time, open, high, low, close, volume "
                        f"FROM ohlcv WHERE candle_time IN ({ph})",
                        batch,
                    ).fetchall():
                        existing[str(ts)] = (float(o), float(h), float(low), float(c), int(v))
            finally:
                con.close()

        to_insert: list[tuple[str, float, float, float, float, int]] = []
        to_revise: list[tuple[str, float, float, float, float, int]] = []
        audit_records: list[dict[str, Any]] = []
        detected_at = datetime.now(VENUE_TZ).isoformat()

        for ts, o, h, low, c, v in rows:
            broker_vals = (o, h, low, c, v)
            cur = existing.get(ts)
            if cur is None:
                to_insert.append((ts, o, h, low, c, v))
                continue
            if _bars_equal(cur, broker_vals):
                continue
            from_live = ts in rt.live_written_stamps
            can_replace = from_live and self._revision_policy == "accept_broker_on_live_bar"
            rec = {
                "detected_at": detected_at,
                "symbol": rt.symbol,
                "candle_time": ts,
                "source_before": "LIVE_TICK" if from_live else "LOCAL_DB",
                "action": "REVISED_TO_BROKER_15M" if can_replace else "REVISION_MISMATCH_KEPT",
                "local": {"o": cur[0], "h": cur[1], "l": cur[2], "c": cur[3], "v": cur[4]},
                "broker": {"o": o, "h": h, "l": low, "c": c, "v": v},
            }
            audit_records.append(rec)
            rt.revisions.append(rec)
            if can_replace:
                to_revise.append((ts, o, h, low, c, v))

        if audit_records:
            self._append_revision_audit(rt.symbol, audit_records)

        written = 0
        try:
            # Bounded lock wait: a single 0.1s probe turned transient writer
            # contention into permanently missing EC2 rows. Reconcile is not
            # on the ingest hot path, so waiting briefly is safe; deferral is
            # logged with the current holder instead of vanishing silently.
            lock_ctx = store_write_lock(
                self._data_dir, owner="live-market-reconcile", timeout_s=2.0
            )
            with lock_ctx:
                if to_insert:
                    rep = write_candles(
                        self._data_dir,
                        rt.symbol,
                        _to_epoch_rows(to_insert),
                        interval=BASE_STORE_INTERVAL,
                    )
                    written += rep.written
                    for ts, o, h, low, c, v in self._verify_db_readback(db_path, to_insert):
                        if not rt.last_closed_stamp or ts > rt.last_closed_stamp:
                            rt.last_closed_stamp = ts
                        rt.newly_closed_15m.append(
                            Closed15mBar(
                                candle_time=ts,
                                open=o,
                                high=h,
                                low=low,
                                close=c,
                                volume=v,
                                source="HISTORY_RECONCILE",
                            )
                        )
                if to_revise and db_path.is_file():
                    rep_chk = inspect_store_interval(db_path)
                    if rep_chk.writable:
                        con_w = sqlite3.connect(str(db_path), timeout=15.0)
                        try:
                            with con_w:
                                for ts, o, h, low, c, v in to_revise:
                                    con_w.execute(
                                        "UPDATE ohlcv SET open=?, high=?, low=?, close=?, volume=? "
                                        "WHERE candle_time=?",
                                        (o, h, low, c, v, ts),
                                    )
                        finally:
                            con_w.close()
                        for ts, o, h, low, c, v in self._verify_db_readback(db_path, to_revise):
                            rt.newly_closed_15m.append(
                                Closed15mBar(
                                    candle_time=ts,
                                    open=o,
                                    high=h,
                                    low=low,
                                    close=c,
                                    volume=v,
                                    source="BROKER_REVISION",
                                )
                            )
        except StoreWriteLockBusyError:
            rt.last_error = "Reconcile deferred: local store write lock busy"
            holder = current_store_writer(self._data_dir) or {}
            logger.warning(
                "reconcile write deferred sym=%s holder=%s inserts=%d",
                rt.symbol,
                holder.get("owner", "unknown"),
                len(to_insert),
            )
        return len(audit_records), written

    def _append_revision_audit(self, symbol: str, records: Sequence[Mapping[str, Any]]) -> None:
        self._revisions_dir.mkdir(parents=True, exist_ok=True)
        path = self._revisions_dir / f"{normalize_store_symbol(symbol)}.jsonl"
        with open(path, "a", encoding="utf-8") as fh:
            for rec in records:
                fh.write(json.dumps(dict(rec)) + "\n")

    def build_market_delta(
        self,
        symbol: str,
        timeframe: str = BASE_STORE_INTERVAL,
        *,
        now_ist: datetime | None = None,
        mono_now: float | None = None,
        drain_closed: bool = True,
    ) -> dict[str, Any]:
        """Build lightweight incremental delta for UI without reloading full DB history."""
        clean = normalize_store_symbol(symbol)
        bare = clean[:-3] if clean.endswith("-EQ") else clean
        tf = str(timeframe or BASE_STORE_INTERVAL).strip() or BASE_STORE_INTERVAL
        now_naive = _now_naive_ist(now_ist)
        mono = time.monotonic() if mono_now is None else float(mono_now)

        with self._lock:
            rt = self._get_or_init_runtime_locked(bare, self._series_generation)
            if bare != self._active_symbol:
                self._active_symbol = bare
                self._active_timeframe = tf
            self._refresh_calendar_status_locked(rt, now_naive)
            self._flush_closed_buckets_locked(now_naive)

            closed_15m: list[Closed15mBar] = []
            if drain_closed:
                while rt.newly_closed_15m:
                    closed_15m.append(rt.newly_closed_15m.popleft())
            else:
                closed_15m = list(rt.newly_closed_15m)

            provisional_dict = self._project_provisional_for_timeframe_locked(
                rt, tf, extra_closed=closed_15m
            )
            closed_out = self._project_closed_for_timeframe_locked(
                rt, tf, closed_15m, has_provisional=provisional_dict is not None
            )

            tick_age_s: float | None = None
            if rt.last_tick_mono is not None:
                tick_age_s = round(max(0.0, mono - rt.last_tick_mono), 1)
            conn_state = rt.connection_state
            conn_reason = rt.connection_reason
            if (
                rt.market_open
                and conn_state == "LIVE"
                and tick_age_s is not None
                and tick_age_s > 15.0
            ):
                conn_state = "STALE"
                conn_reason = f"No tick for {int(tick_age_s)}s"
            candle_state = "CLOSED"
            if provisional_dict is not None:
                candle_state = "PROVISIONAL"
            elif not rt.market_open:
                candle_state = "MARKET_CLOSED"
            elif closed_out:
                candle_state = "CONFIRMED"

            volume_unverified = bool(
                (
                    rt.open_bucket
                    and (rt.open_bucket.volume_unverified or rt.open_bucket.stream_interrupted)
                )
                or rt.volume_reset_detected
            )
            if provisional_dict is not None:
                provisional_dict["volume_unverified"] = volume_unverified
            latest_rev = rt.revisions[-1] if rt.revisions else None
            rev_label = (
                f"REVISION {str(latest_rev['candle_time'])[11:16]} ({latest_rev['action']})"
                if latest_rev is not None
                else ""
            )

            tf_sec = int(native_timeframe.seconds_of(tf) or BASE_STORE_SECONDS)
            server_now_ms = int(now_naive.replace(tzinfo=VENUE_TZ).timestamp() * 1000)
            bucket_end_ms, session_close_ms = self._active_bucket_window_epoch_ms_locked(
                rt, tf_sec=tf_sec, now_naive=now_naive
            )
            active_ltp: float | None = (
                float(provisional_dict["close"]) if provisional_dict is not None else rt.last_ltp
            )
            active_chg: float | None = None
            if active_ltp is not None and rt.prev_close is not None and rt.prev_close > 0.0:
                active_chg = round(100.0 * (active_ltp - rt.prev_close) / rt.prev_close, 2)

            return {
                "ok": True,
                "symbol": bare,
                "timeframe": tf,
                "series_generation": rt.generation,
                "connection_state": conn_state,
                "connection_reason": conn_reason,
                "market_open": rt.market_open,
                "session_label": rt.session_label,
                "last_tick_at": rt.last_tick_iso,
                "exchange_timestamp": rt.last_tick_iso,
                "tick_seq": rt.tick_seq,
                "last_tick_age_s": tick_age_s,
                "server_now_epoch_ms": server_now_ms,
                "bucket_end_epoch_ms": bucket_end_ms,
                "session_close_epoch_ms": session_close_ms,
                "timeframe_seconds": tf_sec,
                "last_ltp": active_ltp,
                "prev_close": rt.prev_close,
                "quote_price": active_ltp,
                "quote_change_pct": active_chg,
                "candle_state": candle_state,
                "volume_unverified": volume_unverified,
                "gap_status": rt.gap_summary,
                "missing_count": rt.missing_count,
                "revision_status": rev_label,
                "closed_bars": closed_out,
                "provisional_bar": provisional_dict,
                "last_closed_stamp": rt.last_closed_stamp,
                "last_error": rt.last_error,
            }

    def latest_symbol_quotes(self) -> dict[str, tuple[float, float | None]]:
        """Return fresh live ``{symbol: (ltp, change_pct)}`` for active/seen symbols."""
        with self._lock:
            out: dict[str, tuple[float, float | None]] = {}
            for sym, rt in self._runtimes.items():
                ltp = rt.open_bucket.close if rt.open_bucket is not None else rt.last_ltp
                if ltp is None or not math.isfinite(ltp) or ltp <= 0.0:
                    continue
                chg = (
                    round(100.0 * (ltp - rt.prev_close) / rt.prev_close, 2)
                    if rt.prev_close is not None and rt.prev_close > 0.0
                    else None
                )
                out[sym] = (float(ltp), chg)
            return out

    def _active_bucket_end_epoch_ms_locked(
        self, rt: _SymbolRuntime, *, tf_sec: int, now_naive: datetime
    ) -> int | None:
        return self._active_bucket_window_epoch_ms_locked(rt, tf_sec=tf_sec, now_naive=now_naive)[0]

    def _active_bucket_window_epoch_ms_locked(
        self, rt: _SymbolRuntime, *, tf_sec: int, now_naive: datetime
    ) -> tuple[int | None, int | None]:
        if not rt.market_open or tf_sec <= 0:
            return None, None
        windows = session_windows_for_day(
            now_naive.date(), security_category=self._security_category
        )
        active_win = next((w for w in windows if w[0] <= now_naive < w[1]), None)
        if active_win is None:
            return None, None
        win_start, win_end = active_win
        session_close_ms = int(win_end.replace(tzinfo=VENUE_TZ).timestamp() * 1000)
        if tf_sec >= 86_400:
            return session_close_ms, session_close_ms
        ref_dt = (
            rt.open_bucket.last_tick_dt
            if (rt.open_bucket and rt.open_bucket.last_tick_dt)
            else now_naive
        )
        if ref_dt.date() != now_naive.date() or ref_dt < win_start:
            ref_dt = now_naive
        b_start_s = native_aggregate.bucket_start(
            ref_dt.strftime("%Y-%m-%d %H:%M:%S"), tf_sec, self._anchor_s
        )
        if not b_start_s:
            return None, session_close_ms
        b_start = datetime.fromisoformat(b_start_s)
        b_end = min(b_start + timedelta(seconds=tf_sec), win_end)
        if b_end <= now_naive:
            cur_s = native_aggregate.bucket_start(
                now_naive.strftime("%Y-%m-%d %H:%M:%S"), tf_sec, self._anchor_s
            )
            if cur_s:
                cur_dt = datetime.fromisoformat(cur_s)
                b_end = min(cur_dt + timedelta(seconds=tf_sec), win_end)
        return int(b_end.replace(tzinfo=VENUE_TZ).timestamp() * 1000), session_close_ms

    def _read_tail_15m_locked(
        self, symbol: str, count: int = 96
    ) -> list[tuple[str, float, float, float, float, int]]:
        path = self._resolve_read_db_locked(symbol)
        if path is None:
            return []
        try:
            con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
            try:
                rows = con.execute(
                    "SELECT candle_time, open, high, low, close, volume FROM ohlcv "
                    "ORDER BY candle_time DESC LIMIT ?",
                    (int(count),),
                ).fetchall()
            finally:
                con.close()
        except sqlite3.Error:
            return []
        return [
            (str(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]), int(r[5]))
            for r in reversed(rows)
        ]

    def _aggregate_15m_rows(
        self, rows_15m: Sequence[tuple[str, float, float, float, float, int]], tf: str
    ) -> list[dict[str, Any]]:
        seconds = native_timeframe.seconds_of(tf)
        if not seconds or seconds <= BASE_STORE_SECONDS:
            return [
                {
                    "time": ts,
                    "open": o,
                    "high": h,
                    "low": low,
                    "close": c,
                    "volume": v,
                }
                for ts, o, h, low, c, v in rows_15m
            ]
        if not rows_15m:
            return []
        days: list[int] = []
        secs: list[int] = []
        opens: list[float] = []
        highs: list[float] = []
        lows: list[float] = []
        closes: list[float] = []
        volumes: list[float] = []
        for stamp, o, h, low, c, v in rows_15m:
            days.append(date(int(stamp[0:4]), int(stamp[5:7]), int(stamp[8:10])).toordinal())
            secs.append(int(stamp[11:13]) * 3600 + int(stamp[14:16]) * 60 + int(stamp[17:19]))
            opens.append(o)
            highs.append(h)
            lows.append(low)
            closes.append(c)
            volumes.append(float(v))
        buckets = native_aggregate.aggregate(
            days, secs, opens, highs, lows, closes, volumes, int(seconds), self._anchor_s
        )
        out: list[dict[str, Any]] = []
        for b_day, b_idx, o, h, low, c, vol in buckets:
            base_day = date.fromordinal(int(b_day))
            if int(seconds) >= 86400:
                stamp = f"{base_day.isoformat()} 00:00:00"
            else:
                total_sec = self._anchor_s + int(b_idx) * int(seconds)
                hh, rem = divmod(total_sec % 86400, 3600)
                mm, ss = divmod(rem, 60)
                stamp = f"{base_day.isoformat()} {hh:02d}:{mm:02d}:{ss:02d}"
            out.append(
                {
                    "time": stamp,
                    "open": float(o),
                    "high": float(h),
                    "low": float(low),
                    "close": float(c),
                    "volume": int(vol),
                }
            )
        out.sort(key=lambda r: r["time"])
        return out

    def _project_closed_for_timeframe_locked(
        self,
        rt: _SymbolRuntime,
        tf: str,
        closed_15m: Sequence[Closed15mBar],
        *,
        has_provisional: bool = False,
    ) -> list[dict[str, Any]]:
        if not closed_15m:
            return []
        tf_sec = native_timeframe.seconds_of(tf) or BASE_STORE_SECONDS
        if tf_sec <= BASE_STORE_SECONDS:
            return [
                {
                    "time": b.candle_time,
                    "open": b.open,
                    "high": b.high,
                    "low": b.low,
                    "close": b.close,
                    "volume": b.volume,
                    "provisional": False,
                }
                for b in closed_15m
            ]
        active_bucket = ""
        if has_provisional and rt.open_bucket is not None:
            active_bucket = native_aggregate.bucket_start(
                rt.open_bucket.candle_time, int(tf_sec), self._anchor_s
            )
        tail_rows = self._read_tail_15m_locked(rt.symbol, count=128)
        by_ts = {r[0]: r for r in tail_rows}
        for b in closed_15m:
            by_ts[b.candle_time] = (b.candle_time, b.open, b.high, b.low, b.close, b.volume)
        merged = [by_ts[k] for k in sorted(by_ts)]
        target_buckets = {
            native_aggregate.bucket_start(b.candle_time, int(tf_sec), self._anchor_s)
            for b in closed_15m
        }
        agg = self._aggregate_15m_rows(merged, tf)
        return [
            {**row, "provisional": False}
            for row in agg
            if row["time"] in target_buckets and row["time"] != active_bucket
        ]

    def _project_provisional_for_timeframe_locked(
        self,
        rt: _SymbolRuntime,
        tf: str,
        *,
        extra_closed: Sequence[Closed15mBar],
    ) -> dict[str, Any] | None:
        if rt.open_bucket is None:
            return None
        ob = rt.open_bucket
        tf_sec = native_timeframe.seconds_of(tf) or BASE_STORE_SECONDS
        if tf_sec <= BASE_STORE_SECONDS:
            return {
                "time": ob.candle_time,
                "open": ob.open,
                "high": ob.high,
                "low": ob.low,
                "close": ob.close,
                "volume": int(ob.volume),
                "provisional": True,
                "volume_unverified": ob.volume_unverified,
            }
        target_bucket = native_aggregate.bucket_start(ob.candle_time, int(tf_sec), self._anchor_s)
        tail_rows = self._read_tail_15m_locked(rt.symbol, count=128)
        by_ts = {r[0]: r for r in tail_rows}
        for b in extra_closed:
            by_ts[b.candle_time] = (b.candle_time, b.open, b.high, b.low, b.close, b.volume)
        by_ts[ob.candle_time] = (
            ob.candle_time,
            ob.open,
            ob.high,
            ob.low,
            ob.close,
            int(ob.volume),
        )
        merged = [by_ts[k] for k in sorted(by_ts)]
        agg = self._aggregate_15m_rows(merged, tf)
        for row in agg:
            if row["time"] == target_bucket:
                return {**row, "provisional": True, "volume_unverified": ob.volume_unverified}
        return None


class MarketLiveCoordinator:
    """Connects LiveMarketCandleService to non-stealing local/EC2 tick stream & reconciler.

    Runs a single background daemon thread when enabled so ``get_market_delta`` stays
    sub-millisecond on the command loop without blocking on network I/O.
    """

    def __init__(
        self,
        data_dir: str | Path,
        broker_manager: Any = None,
        *,
        enable_background: bool = True,
        poll_interval_s: float = 0.25,
        reconcile_interval_s: float = 30.0,
        delta_push_fn: Any = None,
        universe_symbols_fn: Callable[[], Any] | None = None,
    ) -> None:
        self._data_dir = Path(data_dir)
        self._broker_manager = broker_manager
        self._enable_background = bool(enable_background)
        self._poll_interval_s = max(0.05, float(poll_interval_s))
        self._delta_push_fn = delta_push_fn
        self._last_tick_mono = 0.0
        self._last_push_sig: tuple[str, Any, Any] | None = None
        self._last_push_mono = 0.0
        self._reconcile_interval_s = max(5.0, float(reconcile_interval_s))
        self.service = LiveMarketCandleService(data_dir, history_fn=self._fetch_history_15m)
        self._consumer_id = "market_chart"
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._subscribed_local_symbol: str = ""
        self._subscribed_remote_symbol: str = ""
        self._remote_client: Any = None
        self._reconcile_due_symbols: set[str] = set()
        self._last_reconcile_mono: dict[str, float] = {}
        self._prev_broker_ready: dict[str, bool] = {}
        self._universe_symbols_fn = universe_symbols_fn
        self._formation_subscribed: set[str] = set()
        self._formation_refresh_mono = 0.0

    def select_series(self, symbol: str, timeframe: str = BASE_STORE_INTERVAL) -> dict[str, Any]:
        info = self.service.select_series(symbol, timeframe)
        sym = str(info.get("symbol") or "").strip().upper()
        if sym:
            with self._lock:
                self._reconcile_due_symbols.add(sym)
            if self._enable_background:
                self._ensure_thread()
            self._wake.set()
        return self.service.build_market_delta(sym or symbol, timeframe, drain_closed=False)

    def get_delta(
        self, symbol: str, timeframe: str = BASE_STORE_INTERVAL, *, drain_closed: bool = True
    ) -> dict[str, Any]:
        if self._enable_background and str(symbol or "").strip():
            self._ensure_thread()
        return self.service.build_market_delta(symbol, timeframe, drain_closed=drain_closed)

    def _optional_remote_buffer_status(self) -> dict[str, Any] | None:
        if not self._has_remote_stream_env():
            return None
        now_m = time.monotonic()
        with self._lock:
            cached = getattr(self, "_ec2_status_cache", None)
            cached_at = float(getattr(self, "_ec2_status_cache_mono", 0.0))
            if cached is not None and (now_m - cached_at) < 5.0:
                return dict(cached)
        try:
            from broker.common.remote_history import RemoteCandleBufferClient

            raw = RemoteCandleBufferClient().status()
            st = dict(raw["status"]) if isinstance(raw.get("status"), dict) else dict(raw or {})
            with self._lock:
                self._ec2_status_cache = dict(st)
                self._ec2_status_cache_mono = now_m
            return st
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "state": "OFFLINE", "last_error": f"EC2 unreachable: {exc}"}

    def recovery_health(
        self, symbol: str = "", *, allow_remote: bool = True, fast: bool = False
    ) -> dict[str, Any]:
        """Build consolidated read-only Phase 5 recovery & buffer health view."""
        from app.services.candle_sync_client_service import build_recovery_health_snapshot

        target = str(symbol or self.service._active_symbol or "").strip().upper()  # noqa: SLF001
        live_d = (
            self.service.build_market_delta(
                target,
                self.service._active_timeframe,
                drain_closed=False,  # noqa: SLF001
            )
            if target
            else {}
        )
        if allow_remote:
            ec2_st = self._optional_remote_buffer_status()
        else:
            with self._lock:
                cached = getattr(self, "_ec2_status_cache", None)
                ec2_st = dict(cached) if isinstance(cached, dict) else None
        return build_recovery_health_snapshot(
            self._data_dir,
            symbol=target,
            live_delta=live_d,
            ec2_status=ec2_st,
            fast=fast,
        )

    def recover_symbol(self, symbol: str = "") -> dict[str, Any]:
        """Operator-triggered explicit gap recovery (never activates background Phase 3)."""
        from app.services.candle_sync_client_service import (
            CandleCollectorSyncService,
            build_recovery_health_snapshot,
            load_collector_selection,
        )

        target = str(symbol or self.service._active_symbol or "").strip().upper()  # noqa: SLF001
        buf_client = None
        if self._has_remote_stream_env():
            from broker.common.remote_history import RemoteCandleBufferClient

            buf_client = RemoteCandleBufferClient()

        def _direct_hist(sym: str, iv: str, lo: datetime, hi: datetime) -> list[Any]:
            return list(self._fetch_history_15m(sym, iv, lo, hi))

        sync_svc = CandleCollectorSyncService(
            self._data_dir,
            buffer_client=buf_client,
            direct_history_fn=_direct_hist,
            retry_delay_s=0.1,
        )
        sel = load_collector_selection(self._data_dir)
        targets: list[str] = list(sel.symbols) if sel is not None else []
        if target and target not in targets:
            targets.append(target)
        res = (
            sync_svc.sync_once()
            if sel is not None and set(targets) == set(sel.symbols)
            else sync_svc.recover_symbols(targets)
        )
        if target:
            with contextlib.suppress(Exception):
                self.service.reconcile_history(target, lookback_days=2)
        ec2_st = res.get("ec2_buffer_health") if isinstance(res, dict) else None
        if not ec2_st:
            ec2_st = self._optional_remote_buffer_status()
        live_d = (
            self.service.build_market_delta(
                target,
                self.service._active_timeframe,
                drain_closed=False,  # noqa: SLF001
            )
            if target
            else {}
        )
        health = build_recovery_health_snapshot(
            self._data_dir,
            symbol=target,
            live_delta=live_d,
            ec2_status=ec2_st if isinstance(ec2_st, Mapping) else None,
            collector_status=res if isinstance(res, Mapping) else None,
        )
        written = int(res.get("written_local") or 0)
        acked = int(res.get("acked_to_ec2") or 0)
        mismatches = int(res.get("ohlcv_mismatch_count") or 0)
        note = (
            f"Recovery checked {len(targets)} symbol(s): +{written} written, "
            f"{acked} ACKed, {mismatches} conflict(s)"
        )
        if res.get("last_error"):
            note = f"{note} ({res['last_error']})"
        health["action_note"] = note
        return health

    def close(self) -> None:
        self._stop.set()
        self._wake.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.5)
        with contextlib.suppress(Exception):
            from app.services.candle_sync_client_service import record_tick_checkpoint

            for sym, rt in list(self.service._runtimes.items()):  # noqa: SLF001
                if rt.last_tick_iso or rt.last_closed_stamp:
                    record_tick_checkpoint(
                        self._data_dir,
                        sym,
                        last_received_tick=rt.last_tick_iso,
                        last_locally_verified_candle=rt.last_closed_stamp,
                        last_error=rt.last_error,
                    )
        self._cleanup_transports()

    def _ensure_thread(self) -> None:
        with self._lock:
            if self._thread is not None or self._stop.is_set():
                return
            t = threading.Thread(target=self._run_loop, name="vayren-market-live-pump", daemon=True)
            self._thread = t
            t.start()

    def _active_local_face(self) -> tuple[Any | None, str]:
        mgr = self._broker_manager
        if mgr is None:
            return None, ""
        try:
            snap = mgr.snapshot() if hasattr(mgr, "snapshot") else {}
            bid = str((snap or {}).get("active_broker") or "").strip().lower()
            if not bid and hasattr(mgr, "broker_ids"):
                for cand in mgr.broker_ids():
                    if mgr.is_connected(cand):
                        bid = str(cand).strip().lower()
                        break
            if not bid or not mgr.is_connected(bid):
                return None, bid
            if hasattr(mgr, "market_data_face"):
                return mgr.market_data_face(bid), bid
        except Exception:
            return None, ""
        return None, ""

    @staticmethod
    def _has_remote_stream_env() -> bool:
        return bool(
            os.environ.get("VAYREN_REMOTE_URL", "").strip()
            and os.environ.get("VAYREN_REMOTE_TOKEN", "").strip()
        )

    def _fetch_history_15m(
        self, symbol: str, interval: str, start_dt: datetime, end_dt: datetime
    ) -> Sequence[Mapping[str, Any]]:
        target_interval = str(interval or BASE_STORE_INTERVAL)
        mgr = self._broker_manager
        if mgr is not None:
            snap = mgr.snapshot() if hasattr(mgr, "snapshot") else {}
            bid = str((snap or {}).get("active_broker") or "").strip().lower()
            if bid and mgr.is_connected(bid) and hasattr(mgr, "read_only_adapter"):
                ad = mgr.read_only_adapter(bid)
                if ad is not None:
                    from broker.common.api_governance import (
                        PRIORITY_RECOVERY,
                        call_with_priority,
                    )

                    return list(
                        call_with_priority(
                            ad.fetch_candles,
                            PRIORITY_RECOVERY,
                            symbol,
                            target_interval,
                            start_dt,
                            end_dt,
                        )
                    )
        if self._has_remote_stream_env():
            from broker.common.api_governance import PRIORITY_RECOVERY
            from broker.common.remote_history import RemoteBrokerHistoryAdapter

            return list(
                RemoteBrokerHistoryAdapter().fetch_candles(
                    symbol, target_interval, start_dt, end_dt, priority=PRIORITY_RECOVERY
                )
            )
        raise RuntimeError("No connected broker available for 15m reconciliation")

    def _cleanup_transports(self) -> None:
        md, _bid = self._active_local_face()
        if md is not None and hasattr(md, "unregister_consumer"):
            with contextlib.suppress(Exception):
                md.unregister_consumer(self._consumer_id)
        if self._remote_client is not None:
            with contextlib.suppress(Exception):
                if hasattr(self._remote_client, "unsubscribe_if_connected"):
                    self._remote_client.unsubscribe_if_connected()
                else:
                    self._remote_client.unsubscribe()
            self._remote_client = None
        self._subscribed_local_symbol = ""
        self._subscribed_remote_symbol = ""

    def _poll_local_face(self, md: Any, symbol: str, gen: int) -> bool:
        if hasattr(md, "register_consumer"):
            with contextlib.suppress(Exception):
                md.register_consumer(self._consumer_id)
        if symbol != self._subscribed_local_symbol and hasattr(md, "subscribe"):
            with contextlib.suppress(Exception):
                md.subscribe((f"NSE:{symbol}-EQ",))
            self._subscribed_local_symbol = symbol
        healthy, reason = md.health() if hasattr(md, "health") else (True, "connected")
        self.service.note_stream_status(
            symbol,
            connected=bool(healthy),
            reason=str(reason or ""),
            data_age_s=getattr(md, "data_age_s", None),
        )
        raw_ticks = ()
        if hasattr(md, "poll"):
            try:
                raw_ticks = md.poll(consumer_id=self._consumer_id)
            except TypeError:
                raw_ticks = ()
        if raw_ticks:
            self._last_tick_mono = time.monotonic()
            self.service.ingest_ticks(raw_ticks, series_generation=gen)
            return True
        return bool(healthy)

    def _poll_remote_stream(self, symbol: str, gen: int) -> bool:
        from broker.common.remote_history import RemoteMarketStreamClient

        if self._remote_client is None:
            self._remote_client = RemoteMarketStreamClient()
        if symbol != self._subscribed_remote_symbol:
            sub = self._remote_client.subscribe(symbol)
            self._subscribed_remote_symbol = symbol
            self.service.note_stream_status(
                symbol,
                connected=bool(sub.get("connected", False)),
                reason=str(sub.get("reason") or ""),
                data_age_s=sub.get("data_age_s"),
            )
        res = self._remote_client.poll_ticks(symbol)
        self.service.note_stream_status(
            symbol,
            connected=bool(res.get("connected", False)),
            reason=str(res.get("reason") or ""),
            data_age_s=res.get("data_age_s"),
        )
        ticks = res.get("ticks") or ()
        if ticks:
            self._last_tick_mono = time.monotonic()
            self.service.ingest_ticks(ticks, series_generation=gen)
        return bool(res.get("connected", False))

    def _maybe_reconcile(self, symbol: str, *, broker_ready: bool) -> None:
        if not symbol:
            return
        now_m = time.monotonic()
        with self._lock:
            was_ready = self._prev_broker_ready.get(symbol, False)
            self._prev_broker_ready[symbol] = broker_ready
            if broker_ready and not was_ready:
                self._reconcile_due_symbols.add(symbol)
            due_switch = symbol in self._reconcile_due_symbols
            last_m = self._last_reconcile_mono.get(symbol, 0.0)
            periodic_due = (now_m - last_m) >= self._reconcile_interval_s
            if not (due_switch or periodic_due):
                return
            self._reconcile_due_symbols.discard(symbol)
            self._last_reconcile_mono[symbol] = now_m
        # Deliberately NOT gated on broker_ready: a dead tick stream must not
        # freeze persistence, because the REST history path keeps working
        # (14 Dec: WebSocket died at 10:01 IST and EC2 DB writes froze at the
        # 10:00 bucket for the rest of the day). Without a broker the fetch
        # fails locally before any venue call and the gap simply persists.
        with contextlib.suppress(Exception):
            self.service.reconcile_history(symbol, lookback_days=2)

    def _maybe_push_delta(self, symbol: str) -> None:
        """Emit an unsolicited market-delta push when the provisional candle moved.

        Coalesced to at most one push per 16ms and only on tick_seq change;
        closed bars are peeked (``drain_closed=False``) so the polled
        ``get_market_delta`` path still owns closed-bar delivery.
        """
        if self._delta_push_fn is None or not symbol:
            return
        now_m = time.monotonic()
        if now_m - self._last_push_mono < 0.016:
            return
        try:
            tf = str(getattr(self.service, "_active_timeframe", "") or BASE_STORE_INTERVAL)
            delta = self.service.build_market_delta(symbol, tf, drain_closed=False)
        except Exception:  # noqa: BLE001 - push must never break ingest
            return
        sig = (
            str(delta.get("symbol") or symbol),
            delta.get("tick_seq"),
            delta.get("last_closed_stamp"),
        )
        if sig == self._last_push_sig:
            return
        self._last_push_sig = sig
        self._last_push_mono = now_m
        with contextlib.suppress(Exception):
            self._delta_push_fn(delta)

    def _resolve_formation_symbols(self) -> tuple[str, ...]:
        """LIVE-universe symbols that must form candles from ticks.

        Explicit provider wins; the default reads the persisted strategy
        universe (authoritative LIVE stock list) from the data dir.
        """
        fn = self._universe_symbols_fn
        if fn is None:
            from app.services.candle_sync_client_service import (
                load_preview_strategy_symbols,
            )

            fn = lambda: load_preview_strategy_symbols(self._data_dir)  # noqa: E731
        try:
            raw = fn() or ()
        except Exception:  # noqa: BLE001 - formation list must never break the loop
            return ()
        return self.service.set_formation_symbols(raw)

    def _maintain_formation(self, md: Any, broker_ready: bool, gen: int) -> None:
        """Subscribe LIVE-universe symbols and reconcile their candles.

        Runs on the local broker face (EC2 gateway process and local mode):
        every universe symbol — not just the chart-active one — gets tick
        ingestion, bucket formation, and periodic reconciliation, so EC2
        collection continues with the desktop app closed and no chart open.
        """
        now_m = time.monotonic()
        if now_m - self._formation_refresh_mono >= 60.0 or not self._formation_subscribed:
            self._formation_refresh_mono = now_m
            formation = self._resolve_formation_symbols()
            active = str(self.service._active_symbol or "")  # noqa: SLF001
            to_subscribe = [
                s for s in formation if s not in self._formation_subscribed and s != active
            ]
            if to_subscribe and hasattr(md, "subscribe"):
                with contextlib.suppress(Exception):
                    md.subscribe(tuple(f"NSE:{s}-EQ" for s in to_subscribe))
                self._formation_subscribed.update(to_subscribe)
        # Drain any ticks the active-symbol poll left queued (formation
        # symbols share the same consumer queue on the local face).
        if hasattr(md, "poll"):
            try:
                raw_ticks = md.poll(consumer_id=self._consumer_id)
            except TypeError:
                raw_ticks = ()
            except Exception:  # noqa: BLE001 - formation poll must never kill the loop
                raw_ticks = ()
            if raw_ticks:
                self._last_tick_mono = time.monotonic()
                with contextlib.suppress(Exception):
                    self.service.ingest_ticks(raw_ticks, series_generation=gen)
        for sym in self.service.formation_symbols():
            if sym != str(self.service._active_symbol or ""):  # noqa: SLF001
                self._maybe_reconcile(sym, broker_ready=broker_ready)

    def _run_loop(self) -> None:
        while not self._stop.is_set():
            symbol = self.service._active_symbol  # noqa: SLF001
            gen = self.service._series_generation  # noqa: SLF001
            broker_ready = False
            sleep_s = self._poll_interval_s
            if symbol:
                prev_tick_mono = self._last_tick_mono
                md, _bid = self._active_local_face()
                try:
                    if md is not None:
                        broker_ready = self._poll_local_face(md, symbol, gen)
                    elif self._has_remote_stream_env():
                        broker_ready = self._poll_remote_stream(symbol, gen)
                    else:
                        self.service.note_stream_status(
                            symbol, connected=False, reason="Broker stream disconnected"
                        )
                        sleep_s = 1.0
                except Exception as exc:  # noqa: BLE001
                    self.service.note_stream_status(
                        symbol, connected=False, reason=f"Stream error: {exc}"
                    )
                    sleep_s = 1.0
                self._maybe_reconcile(symbol, broker_ready=broker_ready)
                if md is not None:
                    self._maintain_formation(md, broker_ready, gen)
                ticked = self._last_tick_mono != prev_tick_mono
                if ticked:
                    self._maybe_push_delta(symbol)
                # Adaptive cadence: drain again in 10ms while ticks are
                # flowing (remote poll is a local deque drain when the
                # gateway pushes); idle keeps the legacy 250ms cadence.
                recent_tick = self._last_tick_mono and (
                    time.monotonic() - self._last_tick_mono < 1.0
                )
                if ticked or recent_tick:
                    sleep_s = 0.01
            else:
                # No chart symbol selected: EC2 collection must still run for
                # the whole LIVE universe on the local broker face.
                md_idle, _bid_idle = self._active_local_face()
                if md_idle is not None:
                    with contextlib.suppress(Exception):
                        self._maintain_formation(md_idle, False, gen)
                sleep_s = 1.0
            self._wake.wait(timeout=sleep_s)
            self._wake.clear()


__all__ = ["Closed15mBar", "LiveMarketCandleService", "MarketLiveCoordinator"]
