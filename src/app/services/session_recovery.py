"""Session Recovery — startup and reconnect historical candle recovery & catch-up.

Ensures the trading engine can start or recover at any time during market hours
without losing valid strategy opportunities merely because it started late,
restarted, or temporarily lost market data.

Key Responsibilities:
1. Historical Candle Recovery:
   - Fetches required historical OHLCV candles for all configured symbols via
     the FYERS Historical Data API (/data/history).
   - Recovers every completed candle from 09:15 opening candle up to current time.
   - Respects NSE market hours (09:15-15:30), holidays, and IST timezone.
   - Validates response, timestamps, missing candles, duplicates, and stale data.
   - Fails safely if required historical data cannot be recovered.
2. Gap Backfill for WebSocket Reconnects:
   - Backfills missing closed candles after temporary network / WebSocket drops.
3. Signal Expiry & Duplicate Guard:
   - Validates recovered historical signals against current market conditions,
     SL breach, session time cutoff, existing positions, and order idempotency.
"""

from __future__ import annotations

import logging
import math
import sqlite3
from collections.abc import Collection
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from broker.common.api_governance import (
    PRIORITY_SESSION_PREP,
    call_with_priority,
)
from data.candle_policy import EXCLUDED_SESSIONS, is_excluded
from data.candle_store import (
    BASE_STORE_INTERVAL,
    BASE_STORE_SECONDS,
    detect_symbol_ambiguity,
    inspect_store_interval,
    normalize_store_symbol,
    resolve_store_read_path,
    write_candles,
)
from data.settings import (
    NSE_HOLIDAYS,
    NSE_SPECIAL_SESSIONS,
    resolve_special_session_windows,
    special_session_status,
)
from execution.recovery import (
    RESOLUTION_BY_TIMEFRAME,
    VENUE_TZ,
    backfill_candle_gap,
    evaluate_recovered_signal,
)
from execution.recovery import (
    is_trading_day as _base_is_trading_day,
)
from market.models.bar import Bar
from market.native_aggregate import aggregate as aggregate_bars
from market.native_aggregate import session_anchor_seconds
from market.native_timeframe import seconds_of

logger = logging.getLogger(__name__)

SESSION_OPEN_TIME = (9, 15)
SESSION_CLOSE_TIME = (15, 30)


class HistoricalRecoveryError(RuntimeError):
    """Raised when required session historical data cannot be recovered."""


@dataclass(frozen=True)
class HistoricalRecoveryReport:
    """Detailed report of session historical recovery."""

    symbol: str
    status: str  # "SUCCESS", "NO_DATA_REQUIRED", "FAILED"
    expected_candles_count: int
    recovered_candles_count: int
    bars: tuple[Bar, ...]
    missing_intervals: tuple[str, ...]
    detail: str


def _resolve_store_key(symbol: str, data_dir: str | Path | None) -> str:
    """Resolve one NSE Equity symbol to its canonical local DB file key."""
    if data_dir is not None:
        return resolve_store_read_path(data_dir, symbol).stem
    return normalize_store_symbol(symbol)


def _derive_session_bars(
    symbol: str,
    timeframe: str,
    tf_sec: int,
    expected_windows: list[tuple[datetime, datetime]],
    base_15m_map: dict[str, tuple[float, float, float, float, int]],
    *,
    source: str,
) -> tuple[Bar, ...]:
    """Derive completed target-timeframe Bars from validated 15m base rows."""
    if tf_sec == BASE_STORE_SECONDS:
        return tuple(
            Bar(
                symbol=symbol,
                open=base_15m_map[stamp][0],
                high=base_15m_map[stamp][1],
                low=base_15m_map[stamp][2],
                close=base_15m_map[stamp][3],
                volume=base_15m_map[stamp][4],
                timestamp=stamp,
                bar_size=timeframe,
                source=source,
            )
            for w_start, _ in expected_windows
            for stamp in (_format_stamp(w_start),)
        )
    derived: list[Bar] = []
    for win_start, win_end in expected_windows:
        days: list[int] = []
        secs: list[int] = []
        opens: list[float] = []
        highs: list[float] = []
        lows: list[float] = []
        closes: list[float] = []
        vols: list[float] = []
        cur = win_start
        while cur < win_end:
            o, h, lo, c, v = base_15m_map[_format_stamp(cur)]
            naive = cur.replace(tzinfo=None)
            days.append(naive.date().toordinal())
            secs.append(naive.hour * 3600 + naive.minute * 60 + naive.second)
            opens.append(o)
            highs.append(h)
            lows.append(lo)
            closes.append(c)
            vols.append(float(v))
            cur += timedelta(seconds=BASE_STORE_SECONDS)
        anchor = session_anchor_seconds(f"{win_start.hour:02d}:{win_start.minute:02d}")
        buckets = aggregate_bars(days, secs, opens, highs, lows, closes, vols, tf_sec, anchor)
        if not buckets:
            raise ValueError(f"Failed to aggregate 15m bars into {timeframe} at {win_start}")
        _day, _idx, bo, bh, blo, bc, bv = buckets[0]
        derived.append(
            Bar(
                symbol=symbol,
                open=float(bo),
                high=float(bh),
                low=float(blo),
                close=float(bc),
                volume=int(bv),
                timestamp=_format_stamp(win_start),
                bar_size=timeframe,
                source=source,
            )
        )
    return tuple(derived)


def is_trading_day(
    dt: date | datetime,
    holidays: Collection[str] = NSE_HOLIDAYS,
    *,
    special_sessions: dict[str, Any] | None = NSE_SPECIAL_SESSIONS,
) -> bool:
    """Check if the given date is an active NSE trading day."""
    return _base_is_trading_day(
        dt,
        holidays=holidays,
        special_sessions=special_sessions,
        excluded_dates=tuple(EXCLUDED_SESSIONS.keys()),
    )


def _special_windows_detail(
    day: date,
    special_sessions: dict[str, Any] | None,
    *,
    security_category: str | None = None,
    provider: str = "FYERS",
    tf_sec: int = BASE_STORE_SECONDS,
) -> list[tuple[datetime, datetime, datetime, bool, str]]:
    """Return ``[(actual_open, grid_open, session_close, verified, ver_reason)]``."""
    resolved = resolve_special_session_windows(
        day,
        security_category=security_category,
        sessions=special_sessions,
    )
    prov = str(provider or "").strip().upper()
    out: list[tuple[datetime, datetime, datetime, bool, str]] = []
    for win in resolved:
        sh, sm = map(int, win.start.split(":"))
        eh, em = map(int, win.end.split(":"))
        actual_open = datetime(day.year, day.month, day.day, sh, sm, tzinfo=VENUE_TZ)
        session_close = datetime(day.year, day.month, day.day, eh, em, tzinfo=VENUE_TZ)
        if session_close <= actual_open:
            continue
        if sm % 15 != 0:
            if not (
                win.verified
                and prov == "FYERS"
                and win.verified_provider == "FYERS_15M"
                and tf_sec >= BASE_STORE_SECONDS
                and tf_sec % BASE_STORE_SECONDS == 0
            ):
                out.append(
                    (
                        actual_open,
                        actual_open,
                        session_close,
                        False,
                        f"Off-grid special session start {win.start} unsupported for {prov}",
                    )
                )
                continue
            grid_open = actual_open.replace(minute=(sm // 15) * 15, second=0, microsecond=0)
        else:
            grid_open = actual_open
        out.append((actual_open, grid_open, session_close, win.verified, win.verification_reason))
    return out


def _session_windows_for_day(
    day: date,
    anchor: str,
    special_sessions: dict[str, Any] | None,
    *,
    security_category: str | None = None,
) -> list[tuple[datetime, datetime]]:
    resolved = resolve_special_session_windows(
        day,
        security_category=security_category,
        sessions=special_sessions,
    )
    if resolved:
        windows: list[tuple[datetime, datetime]] = []
        for win in resolved:
            sh, sm = map(int, win.start.split(":"))
            eh, em = map(int, win.end.split(":"))
            s_dt = datetime(day.year, day.month, day.day, sh, sm, tzinfo=VENUE_TZ)
            e_dt = datetime(day.year, day.month, day.day, eh, em, tzinfo=VENUE_TZ)
            if e_dt > s_dt:
                windows.append((s_dt, e_dt))
        if windows:
            return windows
    ah, am = map(int, anchor.split(":"))
    return [
        (
            datetime(day.year, day.month, day.day, ah, am, tzinfo=VENUE_TZ),
            datetime(day.year, day.month, day.day, 15, 30, tzinfo=VENUE_TZ),
        )
    ]


def expected_completed_session_intervals(
    now_dt: datetime,
    timeframe: str = "30m",
    anchor: str = "09:15",
    holidays: Collection[str] = NSE_HOLIDAYS,
    *,
    special_sessions: dict[str, Any] | None = NSE_SPECIAL_SESSIONS,
    security_category: str | None = None,
    provider: str = "FYERS",
) -> list[tuple[datetime, datetime]]:
    """Return all completed candle interval windows (start_dt, end_dt) for today's session.

    Only intervals whose end_dt <= now_dt are completed. Incomplete candles
    (which are still open and forming in live ticks) are never returned.
    """
    now = now_dt.replace(tzinfo=VENUE_TZ) if now_dt.tzinfo is None else now_dt.astimezone(VENUE_TZ)

    if not is_trading_day(now, holidays, special_sessions=special_sessions) or is_excluded(now):
        return []

    tf_sec = float(seconds_of(timeframe) or 1800)
    step = timedelta(seconds=tf_sec)
    completed: list[tuple[datetime, datetime]] = []
    iso = now.date().isoformat()
    if special_sessions and iso in special_sessions:
        for actual_open, grid_open, session_close, verified, _reason in _special_windows_detail(
            now.date(),
            special_sessions,
            security_category=security_category,
            provider=provider,
            tf_sec=int(tf_sec),
        ):
            # Never recover/trade before actual CTS session open or on unverified calendar timings.
            if not verified or now <= actual_open:
                continue
            curr = grid_open
            while curr < session_close:
                interval_end = curr + step
                if interval_end > session_close:
                    interval_end = session_close
                if interval_end <= now:
                    completed.append((curr, interval_end))
                else:
                    break
                curr = interval_end
        return completed

    windows = _session_windows_for_day(now.date(), anchor, special_sessions)
    for session_start, session_close in windows:
        if now <= session_start:
            continue
        curr = session_start
        while curr < session_close:
            interval_end = curr + step
            if interval_end > session_close:
                interval_end = session_close
            if interval_end <= now:
                completed.append((curr, interval_end))
            else:
                # Current interval is still forming/open; stop here
                break
            curr = interval_end

    return completed


def _format_stamp(dt: datetime) -> str:
    """Format datetime as naive wall-clock string 'YYYY-MM-DD HH:MM:SS'."""
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def fetch_and_validate_session_candles(
    adapter: Any,
    symbol: str,
    timeframe: str,
    *,
    now_dt: datetime | None = None,
    holidays: Collection[str] = NSE_HOLIDAYS,
    data_dir: Path | str | None = None,
    fail_fast: bool = True,
    security_category: str | None = None,
    provider: str = "FYERS",
    buffer_db_path: Path | str | None = None,
    allow_local_cache: bool = True,
) -> tuple[tuple[Bar, ...], HistoricalRecoveryReport]:
    """Fetch and validate completed session candles from the broker Historical API.

    Validates:
    - Expected intervals from 09:15 up to current time.
    - Eliminates incomplete candles (no lookahead / partial bars).
    - Checks for missing candles (e.g. 09:15 opening candle missing).
    - Deduplicates and sorts in strict ascending order.
    - Persists valid candles to local store if data_dir is provided.

    If required historical data cannot be recovered, raises HistoricalRecoveryError
    when fail_fast is True, or returns a FAILED report.
    """
    raw_now = now_dt if now_dt is not None else datetime.now(VENUE_TZ)
    now = (
        raw_now.replace(tzinfo=VENUE_TZ) if raw_now.tzinfo is None else raw_now.astimezone(VENUE_TZ)
    )

    try:
        store_key = _resolve_store_key(symbol, data_dir)
    except ValueError as exc:
        err = f"Invalid or unsupported instrument symbol for recovery: {exc}"
        if fail_fast:
            raise HistoricalRecoveryError(err) from exc
        return (), HistoricalRecoveryReport(
            symbol=symbol,
            status="FAILED",
            expected_candles_count=0,
            recovered_candles_count=0,
            bars=(),
            missing_intervals=(),
            detail=err,
        )

    tf_sec = int(seconds_of(str(timeframe or "").strip()) or 0)
    if tf_sec < BASE_STORE_SECONDS or tf_sec >= 86_400 or tf_sec % BASE_STORE_SECONDS != 0:
        err = (
            f"Unsupported recovery timeframe {timeframe!r}: "
            f"Phase 1 requires {BASE_STORE_INTERVAL} base or a whole intraday multiple"
        )
        if fail_fast:
            raise HistoricalRecoveryError(err)
        return (), HistoricalRecoveryReport(
            symbol=symbol,
            status="FAILED",
            expected_candles_count=0,
            recovered_candles_count=0,
            bars=(),
            missing_intervals=(),
            detail=err,
        )

    spec_status, spec_reason = special_session_status(now.date())
    if spec_status == "UNVERIFIED":
        err = f"Unverified special session calendar for {now.date().isoformat()}: {spec_reason}"
        if fail_fast:
            raise HistoricalRecoveryError(err)
        return (), HistoricalRecoveryReport(
            symbol=symbol,
            status="FAILED",
            expected_candles_count=0,
            recovered_candles_count=0,
            bars=(),
            missing_intervals=(),
            detail=err,
        )

    expected = expected_completed_session_intervals(
        now,
        timeframe,
        holidays=holidays,
        security_category=security_category,
        provider=provider,
    )

    if not expected:
        report = HistoricalRecoveryReport(
            symbol=symbol,
            status="NO_DATA_REQUIRED",
            expected_candles_count=0,
            recovered_candles_count=0,
            bars=(),
            missing_intervals=(),
            detail="Session has not started yet or today is not a trading day.",
        )
        return (), report

    expected_stamps = tuple(_format_stamp(s) for s, _ in expected)
    required_base_stamps: list[str] = []
    for win_start, win_end in expected:
        cur = win_start
        while cur < win_end:
            required_base_stamps.append(_format_stamp(cur))
            cur += timedelta(seconds=BASE_STORE_SECONDS)

    # Fast local 15m cache check (disabled for authoritative broker-only
    # OBR C1C4 LIVE recovery so Local PC CandleDB / EC2 candle_buffer.db
    # never become strategy candle truth).
    local_map: dict[str, tuple[float, float, float, float, int]] = {}
    local_only_count = 0
    buffer_contributed = 0
    if allow_local_cache and data_dir is not None and required_base_stamps:
        try:
            if detect_symbol_ambiguity(data_dir, symbol) is None:
                db_p = resolve_store_read_path(data_dir, symbol)
                if db_p.is_file() and inspect_store_interval(db_p).status == "VERIFIED_15M":
                    con = sqlite3.connect(f"file:{db_p}?mode=ro", uri=True, timeout=5.0)
                    try:
                        placeholders = ",".join("?" for _ in required_base_stamps)
                        query = (
                            f"SELECT candle_time, open, high, low, close, volume "
                            f"FROM ohlcv WHERE candle_time IN ({placeholders})"
                        )
                        rows = con.execute(query, tuple(required_base_stamps)).fetchall()
                        for r in rows:
                            if len(r) < 6 or any(isinstance(x, bool) for x in r[1:6]):
                                continue
                            try:
                                lo_o, lo_h, lo_l, lo_c = (
                                    float(r[1]),
                                    float(r[2]),
                                    float(r[3]),
                                    float(r[4]),
                                )
                                lo_v_num = float(r[5])
                            except (TypeError, ValueError):
                                continue
                            if not (
                                math.isfinite(lo_o)
                                and math.isfinite(lo_h)
                                and math.isfinite(lo_l)
                                and math.isfinite(lo_c)
                                and math.isfinite(lo_v_num)
                            ):
                                continue
                            if (
                                lo_o <= 0
                                or lo_h <= 0
                                or lo_l <= 0
                                or lo_c <= 0
                                or lo_v_num < 0
                                or lo_v_num != int(lo_v_num)
                                or lo_h < max(lo_o, lo_c, lo_l)
                                or lo_l > min(lo_o, lo_c, lo_h)
                            ):
                                continue
                            local_map[str(r[0])] = (lo_o, lo_h, lo_l, lo_c, int(lo_v_num))
                        local_only_count = len(local_map)
                    finally:
                        con.close()
        except Exception as loc_exc:
            logger.debug("Local candle pre-check failed for %s: %s", symbol, loc_exc)

    buf_db = (
        Path(buffer_db_path)
        if buffer_db_path is not None
        else (
            Path(data_dir) / "candle_buffer" / "candle_buffer.db" if data_dir is not None else None
        )
    )
    if allow_local_cache and buf_db is not None and buf_db.is_file() and required_base_stamps:
        missing_for_buf = [st for st in required_base_stamps if st not in local_map]
        if missing_for_buf:
            try:
                con_b = sqlite3.connect(f"file:{buf_db}?mode=ro", uri=True, timeout=5.0)
                try:
                    ph_b = ",".join("?" for _ in missing_for_buf)
                    q_buf = (
                        "SELECT candle_time, open, high, low, close, volume "
                        "FROM candle_buffer "
                        "WHERE symbol = ? AND source IN ('fyers', 'fyers_ws') "
                        f"AND candle_time IN ({ph_b})"
                    )
                    rows_b = con_b.execute(q_buf, [store_key, *missing_for_buf]).fetchall()
                    for r in rows_b:
                        if len(r) < 6 or any(isinstance(x, bool) for x in r[1:6]):
                            continue
                        try:
                            bo, bh, bl, bc = float(r[1]), float(r[2]), float(r[3]), float(r[4])
                            bv_num = float(r[5])
                        except (TypeError, ValueError):
                            continue
                        if not (
                            math.isfinite(bo)
                            and math.isfinite(bh)
                            and math.isfinite(bl)
                            and math.isfinite(bc)
                            and math.isfinite(bv_num)
                        ):
                            continue
                        if (
                            bo <= 0
                            or bh <= 0
                            or bl <= 0
                            or bc <= 0
                            or bv_num < 0
                            or bv_num != int(bv_num)
                            or bh < max(bo, bc, bl)
                            or bl > min(bo, bc, bh)
                        ):
                            continue
                        st_b = str(r[0])
                        if st_b not in local_map:
                            local_map[st_b] = (bo, bh, bl, bc, int(bv_num))
                            buffer_contributed += 1
                finally:
                    con_b.close()
            except Exception as buf_exc:
                logger.debug("Candle buffer pre-check skipped for %s: %s", symbol, buf_exc)

    if required_base_stamps and all(st in local_map for st in required_base_stamps):
        src_label = (
            "candle_buffer" if buffer_contributed > 0 and local_only_count == 0 else "local_store"
        )
        cached_bars = _derive_session_bars(
            symbol,
            timeframe,
            tf_sec,
            expected,
            local_map,
            source=src_label,
        )
        if data_dir is not None and buffer_contributed > 0:
            try:
                buf_rows = []
                for stamp in sorted(local_map):
                    bo, bh, bl, bc, bv = local_map[stamp]
                    dt_val = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").replace(tzinfo=VENUE_TZ)
                    buf_rows.append((int(dt_val.timestamp()), bo, bh, bl, bc, bv))
                write_candles(data_dir, store_key, buf_rows, interval=BASE_STORE_INTERVAL)
            except Exception as exc:
                logger.debug("Optional buffer->local persist skipped for %s: %s", symbol, exc)
        detail_label = "EC2 candle_buffer" if buffer_contributed > 0 else "15m local store"
        report = HistoricalRecoveryReport(
            symbol=symbol,
            status="SUCCESS",
            expected_candles_count=len(expected_stamps),
            recovered_candles_count=len(cached_bars),
            bars=cached_bars,
            missing_intervals=(),
            detail=f"Recovered {len(cached_bars)} {timeframe} candles from {detail_label}",
        )
        return cached_bars, report

    if adapter is None or not hasattr(adapter, "history"):
        err = f"Broker adapter has no historical data capability for {symbol}"
        if fail_fast:
            raise HistoricalRecoveryError(err)
        return (), HistoricalRecoveryReport(
            symbol=symbol,
            status="FAILED",
            expected_candles_count=len(expected),
            recovered_candles_count=0,
            bars=(),
            missing_intervals=expected_stamps,
            detail=err,
        )

    # Always fetch 15m base resolution ("15") for ONLY truly missing slots.
    base_resolution = RESOLUTION_BY_TIMEFRAME[BASE_STORE_INTERVAL]
    missing_req_stamps = [st for st in required_base_stamps if st not in local_map]
    if missing_req_stamps:
        start_dt = datetime.strptime(min(missing_req_stamps), "%Y-%m-%d %H:%M:%S").replace(
            tzinfo=VENUE_TZ
        )
    else:
        start_dt = expected[0][0]
    end_bound_dt = max(win_end for _ws, win_end in expected)
    start_epoch = int(start_dt.timestamp())
    now_epoch = int(now.timestamp())

    try:
        raw_rows = call_with_priority(
            adapter.history,
            PRIORITY_SESSION_PREP,
            symbol,
            base_resolution,
            start_epoch,
            now_epoch,
        )
    except Exception as exc:
        err = f"Failed to fetch historical session candles for {symbol}: {exc}"
        logger.error(err)
        if fail_fast:
            raise HistoricalRecoveryError(err) from exc
        return (), HistoricalRecoveryReport(
            symbol=symbol,
            status="FAILED",
            expected_candles_count=len(expected),
            recovered_candles_count=0,
            bars=(),
            missing_intervals=expected_stamps,
            detail=err,
        )

    # Parse and filter 15m base rows (merge on top of local/buffer hits; never accept forming bars).
    by_stamp: dict[str, tuple[float, float, float, float, int]] = dict(local_map)

    for row in raw_rows if isinstance(raw_rows, (list, tuple)) else []:
        if not isinstance(row, (list, tuple)) or len(row) < 6:
            continue
        if any(isinstance(col, bool) for col in row[:6]):
            continue
        try:
            epoch_num = float(row[0])
            o, h, low, c = float(row[1]), float(row[2]), float(row[3]), float(row[4])
            v_num = float(row[5])
        except (TypeError, ValueError):
            continue

        if not (
            math.isfinite(epoch_num)
            and math.isfinite(o)
            and math.isfinite(h)
            and math.isfinite(low)
            and math.isfinite(c)
            and math.isfinite(v_num)
        ):
            continue
        if epoch_num <= 0 or epoch_num != int(epoch_num) or v_num < 0 or v_num != int(v_num):
            continue
        if o <= 0 or h <= 0 or low <= 0 or c <= 0 or h < max(o, c, low) or low > min(o, c, h):
            continue
        epoch = int(epoch_num)
        v = int(v_num)

        candle_dt = datetime.fromtimestamp(epoch, VENUE_TZ)
        # Discard candles from excluded sessions, prior days, or outside session bounds
        if is_excluded(candle_dt) or candle_dt < start_dt or candle_dt >= end_bound_dt:
            continue
        # Discard incomplete 15m base candles whose close boundary is in the future
        if (epoch + BASE_STORE_SECONDS) > now_epoch:
            logger.debug(
                "Skipping incomplete forming candle at %s (now=%s)",
                candle_dt,
                now,
            )
            continue

        stamp_str = _format_stamp(candle_dt)
        by_stamp[stamp_str] = (o, h, low, c, v)

    missing_base = [st for st in required_base_stamps if st not in by_stamp]
    if missing_base:
        err = (
            f"Missing required session candle(s) for {symbol} ({timeframe}, 15m base): "
            f"expected {len(required_base_stamps)}, recovered {len(by_stamp)}. "
            f"Missing base stamps: {missing_base}"
        )
        logger.error(err)
        if fail_fast:
            raise HistoricalRecoveryError(err)
        return (), HistoricalRecoveryReport(
            symbol=symbol,
            status="FAILED",
            expected_candles_count=len(expected_stamps),
            recovered_candles_count=len(by_stamp),
            bars=(),
            missing_intervals=tuple(missing_base),
            detail=err,
        )

    recovered_bars = _derive_session_bars(
        symbol,
        timeframe,
        tf_sec,
        expected,
        by_stamp,
        source="fyers_history",
    )
    store_rows: list[tuple[int, float, float, float, float, int]] = []
    for stamp in sorted(by_stamp.keys()):
        o, h, low, c, v = by_stamp[stamp]
        dt_val = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").replace(tzinfo=VENUE_TZ)
        store_rows.append((int(dt_val.timestamp()), o, h, low, c, v))

    # Persist strictly 15m base bars (never derived 30m/1h) only when safe
    write_note = ""
    if allow_local_cache and data_dir is not None and store_rows:
        try:
            write_candles(data_dir, store_key, store_rows, interval=BASE_STORE_INTERVAL)
        except Exception as exc:
            write_note = f" (persistence blocked: {exc})"
            logger.warning("Failed to persist recovered 15m candles for %s: %s", symbol, exc)

    detail_msg = (
        f"Successfully recovered {len(recovered_bars)} {timeframe} session candles "
        f"from {expected_stamps[0]} to {expected_stamps[-1]}{write_note}"
    )
    report = HistoricalRecoveryReport(
        symbol=symbol,
        status="SUCCESS",
        expected_candles_count=len(expected_stamps),
        recovered_candles_count=len(recovered_bars),
        bars=tuple(recovered_bars),
        missing_intervals=(),
        detail=detail_msg,
    )
    return tuple(recovered_bars), report


__all__ = [
    "HistoricalRecoveryError",
    "HistoricalRecoveryReport",
    "RESOLUTION_BY_TIMEFRAME",
    "VENUE_TZ",
    "backfill_candle_gap",
    "evaluate_recovered_signal",
    "expected_completed_session_intervals",
    "fetch_and_validate_session_candles",
    "is_trading_day",
]
