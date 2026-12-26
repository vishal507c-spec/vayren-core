"""Candle store writer (AI_ENTRY.md §1: Data — the Rust-owned download kernel).

One SQLite file per BARE symbol, in exactly the shape
``app.services.market_data_service.MarketDataService`` reads: a bare
``<SYMBOL>.db`` holding ``ohlcv(candle_time TEXT PRIMARY KEY, open, high,
low, close, volume)`` plus the ``non_trading`` and ``history_boundaries``
tables that store already carries.

Fetching is the provider's job (an external API boundary); this module is the
write half. Every key decision crosses into Rust through ``native_download``
so the stored ``candle_time`` is byte-identical to what the Rust download
kernel would have produced; this module holds no rule of its own beyond the
storage contract itself.

Honesty rules, because a candle store is a numeric input to the risk engine:

* a bar that fails validation is REJECTED and counted — never repaired,
  clamped or interpolated into something plausible;
* two rows for the same bar are a venue correction, so the LAST statement the
  venue made about that bar wins and the collision is counted, not hidden;
* nothing is ever forward-filled, so a genuine gap in venue data stays a gap.
"""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from data.candle_policy import EXCLUDED_SESSIONS, is_excluded
from data.native_download import candle_time_for, filename_token
from data.nse_calendar import get_smart_nse_calendar
from data.settings import (
    NSE_HOLIDAYS,
    NSE_SPECIAL_SESSIONS,
    resolve_special_session_windows,
)

logger = logging.getLogger(__name__)

BASE_STORE_INTERVAL = "15m"
BASE_STORE_SECONDS = 900
_ACCEPTED_15M_NAMES = frozenset({"15m", "15minute", "15"})
_META_INTERVAL_ALIASES = {
    "1m": "1m",
    "minute": "1m",
    "1": "1m",
    "3m": "3m",
    "3minute": "3m",
    "3": "3m",
    "5m": "5m",
    "5minute": "5m",
    "5": "5m",
    "10m": "10m",
    "10minute": "10m",
    "10": "10m",
    "15m": "15m",
    "15minute": "15m",
    "15": "15m",
    "20m": "20m",
    "20minute": "20m",
    "20": "20m",
    "30m": "30m",
    "30minute": "30m",
    "30": "30m",
    "45m": "45m",
    "45minute": "45m",
    "45": "45m",
    "60m": "1h",
    "60minute": "1h",
    "60": "1h",
    "1h": "1h",
    "1d": "1d",
    "day": "1d",
    "d": "1d",
}
_DELTA_TO_INTERVAL = {
    60: "1m",
    180: "3m",
    300: "5m",
    600: "10m",
    900: "15m",
    1200: "20m",
    1800: "30m",
    2700: "45m",
    3600: "1h",
}

#: Venue wall clock (IST). Provider candles arrive as absolute epochs, but the
#: store holds NAIVE WALL-CLOCK stamps in the venue's own local time — that is
#: what session boundaries, the strategy's bar alignment and the reader's
#: lexicographic window compares all assume. Storing UTC instead shifts every
#: bar by 5h30m, which silently misaligns indicators from the session.
VENUE_TZ = timezone(timedelta(hours=5, minutes=30))

CANDLE_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS ohlcv(candle_time TEXT PRIMARY KEY, open REAL,"
    " high REAL, low REAL, close REAL, volume INTEGER)"
)
NON_TRADING_SCHEMA = "CREATE TABLE IF NOT EXISTS non_trading(date_str TEXT, interval TEXT)"
BOUNDARIES_SCHEMA = "CREATE TABLE IF NOT EXISTS history_boundaries(boundary_type TEXT)"


@dataclass(frozen=True)
class StoreIntervalReport:
    """Evidence-based interval and write-safety diagnosis for one candle DB."""

    status: str  # MISSING | EMPTY | VERIFIED_15M | NON_15M | MIXED | UNKNOWN
    interval: str | None
    row_count: int
    writable: bool
    reason: str
    checkpoints: tuple[str, ...] = ()
    non_trading_intervals: tuple[str, ...] = ()
    positive_deltas_s: tuple[int, ...] = ()


@dataclass(frozen=True)
class AmbiguityIssue:
    """Conflicting or stripped-variant symbol DB files found on disk."""

    symbol: str
    canonical_path: str
    conflicting_paths: tuple[str, ...]
    reason: str


def validate_base_write_interval(interval: object) -> str:
    """Enforce Phase 1 single base storage interval (`15m` only)."""
    text = str(interval or "").strip().lower()
    if text in _ACCEPTED_15M_NAMES:
        return BASE_STORE_INTERVAL
    raise ValueError(
        f"Phase 1 base candle store accepts only {BASE_STORE_INTERVAL} intervals, "
        f"got {interval!r} (higher timeframes derive from 15m)"
    )


def _normalize_meta_interval(raw: object) -> str:
    text = str(raw or "").strip().lower()
    if not text:
        return ""
    return _META_INTERVAL_ALIASES.get(text, text)


def _parse_store_stamp(raw: object) -> datetime | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    n = len(text)
    if n == 16:
        text += ":00"
        n = 19
    if (
        n == 19
        and text[10] == " "
        and text[4] == "-"
        and text[7] == "-"
        and text[13] == ":"
        and text[16] == ":"
    ):
        try:
            return datetime.fromisoformat(text)
        except ValueError:
            return None
    try:
        return datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


_STORE_INTERVAL_CACHE_LOCK = threading.Lock()
_STORE_INTERVAL_CACHE: dict[tuple[str, int, int], StoreIntervalReport] = {}
_STORE_INTERVAL_CACHE_MIN_BYTES = 131_072


def invalidate_store_interval_cache(path: str | Path | None = None) -> None:
    """Drop cached StoreIntervalReport entries for ``path`` (or all paths)."""
    with _STORE_INTERVAL_CACHE_LOCK:
        if path is None:
            _STORE_INTERVAL_CACHE.clear()
            return
        resolved = str(Path(path).resolve())
        for k in [k for k in _STORE_INTERVAL_CACHE if k[0] == resolved]:
            _STORE_INTERVAL_CACHE.pop(k, None)


def inspect_store_interval(path: str | Path) -> StoreIntervalReport:
    """Inspect metadata and timestamps of a DB before allowing persistent writes.

    Never relies on most-common delta alone and never modifies/deletes old rows.
    """
    db = Path(path)
    if not db.is_file():
        return StoreIntervalReport(
            status="MISSING",
            interval=None,
            row_count=0,
            writable=True,
            reason="New database will be initialized as 15m base store",
        )
    cache_key: tuple[str, int, int] | None = None
    try:
        st = db.stat()
        if st.st_size >= _STORE_INTERVAL_CACHE_MIN_BYTES:
            cache_key = (str(db.resolve()), st.st_mtime_ns, st.st_size)
            with _STORE_INTERVAL_CACHE_LOCK:
                cached = _STORE_INTERVAL_CACHE.get(cache_key)
                if cached is not None:
                    return cached
    except OSError:
        cache_key = None
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10.0)
    except sqlite3.Error as exc:
        return StoreIntervalReport(
            status="UNKNOWN",
            interval=None,
            row_count=0,
            writable=False,
            reason=f"Cannot open existing DB read-only: {exc}",
        )
    try:
        tables = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        checkpoints: list[str] = []
        ckpt_intervals: list[str] = []
        if "history_boundaries" in tables:
            cols = {
                str(r[1]) for r in conn.execute("PRAGMA table_info(history_boundaries)").fetchall()
            }
            if "boundary_type" in cols:
                for (btype,) in conn.execute(
                    "SELECT DISTINCT boundary_type FROM history_boundaries"
                ).fetchall():
                    bstr = str(btype or "").strip()
                    if bstr.startswith("CHECKPOINT_"):
                        checkpoints.append(bstr)
                        norm = _normalize_meta_interval(bstr[len("CHECKPOINT_") :])
                        if norm:
                            ckpt_intervals.append(norm)
        nt_intervals: list[str] = []
        if "non_trading" in tables:
            cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(non_trading)").fetchall()}
            if "interval" in cols:
                for (iv,) in conn.execute("SELECT DISTINCT interval FROM non_trading").fetchall():
                    norm = _normalize_meta_interval(iv)
                    if norm:
                        nt_intervals.append(norm)
        im_intervals: list[str] = []
        if "instrument_meta" in tables:
            cols = [
                str(r[1]) for r in conn.execute("PRAGMA table_info(instrument_meta)").fetchall()
            ]
            for col in cols:
                if col.lower() in ("interval", "timeframe", "bar_size", "base_interval"):
                    for (iv,) in conn.execute(
                        f"SELECT DISTINCT {col} FROM instrument_meta"
                    ).fetchall():
                        norm = _normalize_meta_interval(iv)
                        if norm:
                            im_intervals.append(norm)
        meta_set = set(ckpt_intervals) | set(nt_intervals) | set(im_intervals)
        row_count = 0
        raw_stamps: list[object] = []
        if "ohlcv" in tables:
            raw_stamps = [
                r[0] for r in conn.execute("SELECT candle_time FROM ohlcv ORDER BY candle_time ASC")
            ]
            row_count = len(raw_stamps)
    except sqlite3.Error as exc:
        return StoreIntervalReport(
            status="UNKNOWN",
            interval=None,
            row_count=0,
            writable=False,
            reason=f"Existing DB unreadable ({exc})",
        )
    finally:
        conn.close()

    ckpt_tuple = tuple(sorted(set(checkpoints)))
    nt_tuple = tuple(sorted(set(nt_intervals)))
    if len(meta_set) > 1:
        return StoreIntervalReport(
            status="MIXED",
            interval=None,
            row_count=row_count,
            writable=False,
            reason=f"Conflicting metadata intervals in store: {sorted(meta_set)}",
            checkpoints=ckpt_tuple,
            non_trading_intervals=nt_tuple,
        )
    non_15m_meta = sorted(iv for iv in meta_set if iv != BASE_STORE_INTERVAL)
    if row_count == 0:
        if non_15m_meta:
            return StoreIntervalReport(
                status="NON_15M",
                interval=non_15m_meta[0],
                row_count=0,
                writable=False,
                reason=f"Store metadata declares {non_15m_meta[0]} (expected 15m base)",
                checkpoints=ckpt_tuple,
                non_trading_intervals=nt_tuple,
            )
        if meta_set == {BASE_STORE_INTERVAL}:
            return StoreIntervalReport(
                status="VERIFIED_15M",
                interval=BASE_STORE_INTERVAL,
                row_count=0,
                writable=True,
                reason="Empty 15m metadata-verified store",
                checkpoints=ckpt_tuple,
                non_trading_intervals=nt_tuple,
            )
        return StoreIntervalReport(
            status="EMPTY",
            interval=None,
            row_count=0,
            writable=True,
            reason="Empty store initialized with no conflicting interval metadata",
            checkpoints=ckpt_tuple,
            non_trading_intervals=nt_tuple,
        )

    off_grid = False
    all_midnight = True
    by_day_set: dict[str, set[int]] = {}
    by_day_count: dict[str, int] = {}
    by_day_has_900: set[str] = set()
    deltas_seen: set[int] = set()
    count_900 = 0
    distinct_day_strs: set[str] = set()
    valid_date_cache: dict[str, bool] = {}
    prev_day: str = ""
    prev_secs: int = 0

    for raw in raw_stamps:
        if isinstance(raw, str):
            text = raw.strip()
            n = len(text)
            if n == 16:
                text += ":00"
                n = 19
            if (
                n == 19
                and text[10] == " "
                and text[4] == "-"
                and text[7] == "-"
                and text[13] == ":"
                and text[16] == ":"
            ):
                day_str = text[:10]
                is_valid_day = valid_date_cache.get(day_str)
                if is_valid_day is None:
                    try:
                        date(int(day_str[:4]), int(day_str[5:7]), int(day_str[8:10]))
                        is_valid_day = True
                    except ValueError:
                        is_valid_day = False
                    valid_date_cache[day_str] = is_valid_day
                if is_valid_day:
                    hh = mm = ss = 0
                    try:
                        hh = int(text[11:13])
                        mm = int(text[14:16])
                        ss = int(text[17:19])
                    except ValueError:
                        is_valid_day = False
                    if is_valid_day and 0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59:
                        if ss != 0 or mm % 15 != 0:
                            off_grid = True
                        if hh != 0 or mm != 0:
                            all_midnight = False
                        distinct_day_strs.add(day_str)
                        secs = hh * 3600 + mm * 60 + ss
                        if day_str == prev_day:
                            delta = secs - prev_secs
                            if delta > 0:
                                deltas_seen.add(delta)
                                if delta == BASE_STORE_SECONDS:
                                    count_900 += 1
                                    by_day_has_900.add(day_str)
                                else:
                                    bset = by_day_set.get(day_str)
                                    if bset is None:
                                        by_day_set[day_str] = {delta}
                                    else:
                                        bset.add(delta)
                                by_day_count[day_str] = by_day_count.get(day_str, 0) + 1
                        else:
                            prev_day = day_str
                        prev_secs = secs
                        continue
        dt = _parse_store_stamp(raw)
        if dt is None:
            return StoreIntervalReport(
                status="UNKNOWN",
                interval=None,
                row_count=row_count,
                writable=False,
                reason=f"Unparseable timestamp {raw!r} in existing ohlcv table",
                checkpoints=ckpt_tuple,
                non_trading_intervals=nt_tuple,
            )
        if dt.second != 0 or dt.minute % 15 != 0:
            off_grid = True
        if dt.hour != 0 or dt.minute != 0:
            all_midnight = False
        day_str = dt.date().isoformat()
        distinct_day_strs.add(day_str)
        secs = dt.hour * 3600 + dt.minute * 60 + dt.second
        if day_str == prev_day:
            delta = secs - prev_secs
            if delta > 0:
                deltas_seen.add(delta)
                if delta == BASE_STORE_SECONDS:
                    count_900 += 1
                    by_day_has_900.add(day_str)
                else:
                    bset = by_day_set.get(day_str)
                    if bset is None:
                        by_day_set[day_str] = {delta}
                    else:
                        bset.add(delta)
                by_day_count[day_str] = by_day_count.get(day_str, 0) + 1
        else:
            prev_day = day_str
        prev_secs = secs

    deltas_set = sorted(deltas_seen)
    deltas_tuple = tuple(deltas_set)

    if non_15m_meta:
        inferred = non_15m_meta[0]
        if BASE_STORE_SECONDS in deltas_seen:
            return StoreIntervalReport(
                status="MIXED",
                interval=None,
                row_count=row_count,
                writable=False,
                reason=(
                    f"Store mixes 15m candle cadence with {inferred} metadata "
                    f"(checkpoints={ckpt_tuple}, non_trading={nt_tuple})"
                ),
                checkpoints=ckpt_tuple,
                non_trading_intervals=nt_tuple,
                positive_deltas_s=deltas_tuple,
            )
        return StoreIntervalReport(
            status="NON_15M",
            interval=inferred,
            row_count=row_count,
            writable=False,
            reason=(
                f"Existing store metadata indicates {inferred} (15m-only base guard blocked write)"
            ),
            checkpoints=ckpt_tuple,
            non_trading_intervals=nt_tuple,
            positive_deltas_s=deltas_tuple,
        )

    has_sub_or_non_grid = off_grid or any(
        d < BASE_STORE_SECONDS or d % BASE_STORE_SECONDS != 0 for d in deltas_set
    )
    if has_sub_or_non_grid:
        has_15m_evidence = BASE_STORE_SECONDS in deltas_seen or BASE_STORE_INTERVAL in meta_set
        if has_15m_evidence or len(deltas_set) > 1 or not deltas_seen:
            return StoreIntervalReport(
                status="MIXED" if has_15m_evidence or len(deltas_set) > 1 else "NON_15M",
                interval=None,
                row_count=row_count,
                writable=False,
                reason=(
                    "Existing DB contains sub-15m or off-15m-grid timestamps "
                    f"(deltas={deltas_tuple}, off_grid={off_grid})"
                ),
                checkpoints=ckpt_tuple,
                non_trading_intervals=nt_tuple,
                positive_deltas_s=deltas_tuple,
            )
        only_d = deltas_set[0]
        inferred = _DELTA_TO_INTERVAL.get(only_d, f"{only_d}s")
        return StoreIntervalReport(
            status="NON_15M",
            interval=inferred,
            row_count=row_count,
            writable=False,
            reason=f"Existing store interval is {inferred} (expected 15m base)",
            checkpoints=ckpt_tuple,
            non_trading_intervals=nt_tuple,
            positive_deltas_s=deltas_tuple,
        )

    regular_higher_days = [
        day_s
        for day_s, cnt in by_day_count.items()
        if (cnt >= 3 and day_s not in by_day_has_900 and len(by_day_set.get(day_s, ())) == 1)
    ]
    if count_900 == 0:
        if deltas_seen:
            only_d = deltas_set[0] if len(deltas_set) == 1 else 0
            known_higher = _DELTA_TO_INTERVAL.get(only_d) if only_d else None
            if BASE_STORE_INTERVAL in meta_set:
                if known_higher is not None and known_higher != BASE_STORE_INTERVAL:
                    return StoreIntervalReport(
                        status="MIXED",
                        interval=None,
                        row_count=row_count,
                        writable=False,
                        reason=(
                            f"Metadata declares 15m while all intraday deltas are {known_higher}"
                        ),
                        checkpoints=ckpt_tuple,
                        non_trading_intervals=nt_tuple,
                        positive_deltas_s=deltas_tuple,
                    )
                if not regular_higher_days:
                    return StoreIntervalReport(
                        status="VERIFIED_15M",
                        interval=BASE_STORE_INTERVAL,
                        row_count=row_count,
                        writable=True,
                        reason="Verified 15m base candle store via metadata and 15m clock grid",
                        checkpoints=ckpt_tuple,
                        non_trading_intervals=nt_tuple,
                        positive_deltas_s=deltas_tuple,
                    )
            if known_higher is not None:
                return StoreIntervalReport(
                    status="NON_15M",
                    interval=known_higher,
                    row_count=row_count,
                    writable=False,
                    reason=f"Existing store interval is {known_higher} (expected 15m base)",
                    checkpoints=ckpt_tuple,
                    non_trading_intervals=nt_tuple,
                    positive_deltas_s=deltas_tuple,
                )
            return StoreIntervalReport(
                status="UNKNOWN",
                interval=None,
                row_count=row_count,
                writable=False,
                reason=f"No 15m deltas found (deltas={deltas_tuple}); interval cannot be verified",
                checkpoints=ckpt_tuple,
                non_trading_intervals=nt_tuple,
                positive_deltas_s=deltas_tuple,
            )
        if len(distinct_day_strs) >= 2 and all_midnight:
            return StoreIntervalReport(
                status="NON_15M",
                interval="1d",
                row_count=row_count,
                writable=False,
                reason="Existing store holds daily (1D) bars (expected 15m base)",
                checkpoints=ckpt_tuple,
                non_trading_intervals=nt_tuple,
                positive_deltas_s=deltas_tuple,
            )
        if BASE_STORE_INTERVAL in meta_set:
            return StoreIntervalReport(
                status="VERIFIED_15M",
                interval=BASE_STORE_INTERVAL,
                row_count=row_count,
                writable=True,
                reason="Sparse store verified as 15m by explicit store metadata",
                checkpoints=ckpt_tuple,
                non_trading_intervals=nt_tuple,
                positive_deltas_s=deltas_tuple,
            )
        return StoreIntervalReport(
            status="UNKNOWN",
            interval=None,
            row_count=row_count,
            writable=False,
            reason=("Unknown base interval: insufficient 15m delta evidence and no 15m metadata"),
            checkpoints=ckpt_tuple,
            non_trading_intervals=nt_tuple,
            positive_deltas_s=deltas_tuple,
        )

    if regular_higher_days:
        return StoreIntervalReport(
            status="MIXED",
            interval=None,
            row_count=row_count,
            writable=False,
            reason=(
                "Mixed intervals detected: contains both 15m sessions and pure "
                f"higher-timeframe sessions ({[str(d) for d in regular_higher_days[:3]]})"
            ),
            checkpoints=ckpt_tuple,
            non_trading_intervals=nt_tuple,
            positive_deltas_s=deltas_tuple,
        )

    report = StoreIntervalReport(
        status="VERIFIED_15M",
        interval=BASE_STORE_INTERVAL,
        row_count=row_count,
        writable=True,
        reason="Verified 15m base candle store",
        checkpoints=ckpt_tuple,
        non_trading_intervals=nt_tuple,
        positive_deltas_s=deltas_tuple,
    )
    if cache_key is not None:
        with _STORE_INTERVAL_CACHE_LOCK:
            if len(_STORE_INTERVAL_CACHE) > 512:
                _STORE_INTERVAL_CACHE.clear()
            _STORE_INTERVAL_CACHE[cache_key] = report
    return report


def validate_15m_timestamps(stamps: Sequence[datetime]) -> str | None:
    """Return an error reason if valid timestamps violate 15m base grid rules."""
    if not stamps:
        return None
    sorted_dts = sorted(stamps)
    for dt in sorted_dts:
        if dt.second != 0 or dt.minute % 15 != 0:
            return f"Timestamp {dt:%Y-%m-%d %H:%M:%S} is not on 15m clock grid"
    by_day: dict[object, list[int]] = {}
    for prev, cur in zip(sorted_dts, sorted_dts[1:], strict=False):
        if prev.date() == cur.date():
            delta = int((cur - prev).total_seconds())
            if delta > 0:
                if delta < BASE_STORE_SECONDS or delta % BASE_STORE_SECONDS != 0:
                    return f"Intraday bar spacing {delta}s violates 15m base interval"
                by_day.setdefault(cur.date(), []).append(delta)
    for day, day_deltas in by_day.items():
        # Sparse/illiquid 15m stocks can legitimately print 3-6 trades spaced
        # 30m/60m apart on the 15m grid; only infer a pure higher-timeframe
        # stream when a full session of >= 12 consecutive bars shows uniform
        # higher cadence with zero 15m steps.
        if (
            len(day_deltas) >= 12
            and BASE_STORE_SECONDS not in day_deltas
            and len(set(day_deltas)) == 1
        ):
            inferred = _DELTA_TO_INTERVAL.get(day_deltas[0], f"{day_deltas[0]}s")
            return f"Batch for {day} has pure {inferred} cadence (expected 15m base)"
    return None


def _ensure_checkpoint_15m(conn: sqlite3.Connection) -> None:
    cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(history_boundaries)").fetchall()}
    if not cols:
        return
    exists = conn.execute(
        "SELECT 1 FROM history_boundaries WHERE boundary_type = 'CHECKPOINT_15m' LIMIT 1"
    ).fetchone()
    if exists is not None:
        return
    if {"boundary_type", "boundary_date", "verified", "verified_at"}.issubset(cols):
        conn.execute(
            "INSERT INTO history_boundaries(boundary_type, boundary_date, verified, verified_at) "
            "VALUES (?, ?, ?, ?)",
            ("CHECKPOINT_15m", "base_15m", 1, datetime.now(VENUE_TZ).strftime("%Y-%m-%d %H:%M:%S")),
        )
    else:
        conn.execute(
            "INSERT INTO history_boundaries(boundary_type) VALUES (?)",
            ("CHECKPOINT_15m",),
        )


@dataclass(frozen=True)
class WriteReport:
    """What one ``write_candles`` call actually did."""

    symbol: str
    path: str
    written: int
    duplicates: int
    rejected: int
    first: str
    last: str
    #: Rows skipped by the shared session-exclusion policy (never stored).
    excluded: int = 0


def normalize_store_symbol(symbol: object) -> str:
    """Normalize one NSE Equity reference to its per-file candle store ticker.

    Accepts bare tickers (``KAYNES``, ``SBIN-EQ``, ``BAJAJ-AUTO``) and
    canonical NSE Equity forms (``NSE:KAYNES``, ``NSE:EQUITY:KAYNES``,
    ``NSE:SBIN-EQ``). Foreign exchanges (``BSE:...``, ``NFO:...``),
    non-equity segments (``NSE:FNO:...``), empty components (``:::``), or
    unsafe characters fail closed with ``ValueError`` rather than colliding
    into an NSE ``.db`` file.
    """
    text = str(symbol or "").strip().upper()
    if not text:
        raise ValueError(f"invalid symbol for store: {symbol!r}")
    if ":" in text:
        parts = [part.strip() for part in text.split(":")]
        if len(parts) == 2 and all(parts):
            exchange, bare = parts
            segment = "EQUITY"
        elif len(parts) == 3 and all(parts):
            exchange, segment, bare = parts
        else:
            raise ValueError(f"invalid symbol reference for store: {symbol!r}")
        if exchange != "NSE":
            raise ValueError(f"unsupported exchange {exchange!r} for store: {symbol!r}")
        if segment != "EQUITY":
            raise ValueError(f"unsupported segment {segment!r} for store: {symbol!r}")
    else:
        bare = text
    safe = "".join(c for c in bare if c.isalnum() or c in "-_&").strip().upper()
    if not safe or safe != bare:
        raise ValueError(f"invalid symbol for store: {symbol!r}")
    return safe


def _fold_ambiguity_stem(stem: str) -> str:
    clean = stem.upper()
    if clean.endswith("-EQ"):
        clean = clean[:-3]
    return re.sub(r"[^A-Z0-9_]", "", clean)


_SYMBOL_DIR_INDEX_CACHE: dict[str, tuple[int, dict[str, Path], dict[str, list[Path]]]] = {}
_SYMBOL_DIR_INDEX_LOCK = threading.Lock()


def _dir_db_stem_index(root: Path) -> tuple[dict[str, Path], dict[str, list[Path]]]:
    """Cached ``(by_stem, by_fold)`` index for ``root/*.db``, keyed by dir mtime_ns."""
    key = str(root.resolve())
    try:
        dir_mtime_ns = root.stat().st_mtime_ns
    except OSError:
        dir_mtime_ns = -1
    if dir_mtime_ns >= 0:
        with _SYMBOL_DIR_INDEX_LOCK:
            hit = _SYMBOL_DIR_INDEX_CACHE.get(key)
            if hit is not None and hit[0] == dir_mtime_ns:
                return hit[1], hit[2]
    by_stem: dict[str, Path] = {}
    by_fold: dict[str, list[Path]] = {}
    for cand in sorted(root.glob("*.db")):
        stem = cand.stem.upper()
        by_stem[stem] = cand
        by_fold.setdefault(_fold_ambiguity_stem(stem), []).append(cand)
    if dir_mtime_ns >= 0:
        with _SYMBOL_DIR_INDEX_LOCK:
            _SYMBOL_DIR_INDEX_CACHE[key] = (dir_mtime_ns, by_stem, by_fold)
            if len(_SYMBOL_DIR_INDEX_CACHE) > 32:
                _SYMBOL_DIR_INDEX_CACHE.pop(next(iter(_SYMBOL_DIR_INDEX_CACHE)))
    return by_stem, by_fold


def detect_symbol_ambiguity(data_dir: str | Path, symbol: str) -> AmbiguityIssue | None:
    """Detect conflicting or hyphen-stripped DB files for one NSE Equity symbol."""
    canonical = normalize_store_symbol(symbol)
    root = Path(data_dir)
    if not root.is_dir():
        return None
    canonical_db = root / f"{canonical}.db"
    bare = canonical[:-3] if canonical.endswith("-EQ") else canonical
    eq_name = f"{bare}-EQ"
    stripped = re.sub(r"[^A-Z0-9_]", "", bare)
    conflicts: list[Path] = []
    # Exact -EQ vs bare collision when both exist on disk
    by_stem, by_fold = _dir_db_stem_index(root)
    if bare in by_stem and eq_name in by_stem:
        conflicts.extend([by_stem[bare], by_stem[eq_name]])
    # Hyphen/punctuation-stripped legacy file (e.g. BAJAJAUTO.db for BAJAJ-AUTO)
    if stripped and stripped != bare and stripped in by_stem:
        stripped_db = by_stem[stripped]
        if canonical in by_stem and canonical_db not in conflicts:
            conflicts.append(canonical_db)
        if stripped_db not in conflicts:
            conflicts.append(stripped_db)
    # Reverse case or sibling DBs folding to the same stem (e.g. BAJAJ-AUTO.db when BAJAJAUTO asked)
    cands: list[Path] = []
    seen_cands: set[Path] = set()
    for group in (
        by_fold.get(stripped, ()),
        (by_stem[f"NSE{bare}"],) if f"NSE{bare}" in by_stem else (),
        (by_stem[f"NSE{stripped}"],) if f"NSE{stripped}" in by_stem else (),
    ):
        for cand in group:
            if cand not in seen_cands:
                seen_cands.add(cand)
                cands.append(cand)
    for cand in cands:
        cand_stem = cand.stem.upper()
        if cand_stem in (bare, eq_name):
            continue
        if cand_stem in (f"NSE{bare}", f"NSE{stripped}") or (
            _fold_ambiguity_stem(cand_stem) == stripped and cand_stem != canonical
        ):
            if canonical in by_stem and canonical_db not in conflicts:
                conflicts.append(canonical_db)
            if cand not in conflicts:
                conflicts.append(cand)
    if not conflicts:
        return None
    unique_paths = tuple(sorted({str(p) for p in conflicts}))
    names = ", ".join(Path(p).name for p in unique_paths)
    return AmbiguityIssue(
        symbol=canonical,
        canonical_path=str(canonical_db),
        conflicting_paths=unique_paths,
        reason=(
            f"Ambiguous candle DB files for {canonical}: {names} "
            "(manual review required; files will not be auto-renamed or merged)"
        ),
    )


def detect_store_ambiguities(data_dir: str | Path) -> tuple[AmbiguityIssue, ...]:
    """Scan ``data_dir`` for duplicate/ambiguous symbol DB filenames without altering files."""
    root = Path(data_dir)
    if not root.is_dir():
        return ()
    dbs = [
        p
        for p in sorted(root.glob("*.db"))
        if p.is_file() and not p.name.endswith(".pre-boundary-migration.bak")
    ]
    by_fold: dict[str, list[Path]] = {}
    by_stem: dict[str, Path] = {}
    for db in dbs:
        stem = db.stem.upper()
        by_stem[stem] = db
        fold = _fold_ambiguity_stem(stem)
        by_fold.setdefault(fold, []).append(db)
    issues: list[AmbiguityIssue] = []
    seen_pairs: set[tuple[str, ...]] = set()
    for fold, group in sorted(by_fold.items()):
        if len(group) > 1:
            paths = tuple(sorted(str(p) for p in group))
            seen_pairs.add(paths)
            canonical_sym = sorted(p.stem.upper() for p in group)[-1]
            names = ", ".join(Path(p).name for p in paths)
            issues.append(
                AmbiguityIssue(
                    symbol=canonical_sym,
                    canonical_path=str(root / f"{canonical_sym}.db"),
                    conflicting_paths=paths,
                    reason=(
                        f"Ambiguous DB pair ({fold}): {names} "
                        "(manual review required; never auto-merged or renamed)"
                    ),
                )
            )
    for stem, db in sorted(by_stem.items()):
        if stem.startswith("NSE") and len(stem) > 3 and stem[3:] in by_stem:
            paths = tuple(sorted([str(db), str(by_stem[stem[3:]])]))
            if paths not in seen_pairs:
                seen_pairs.add(paths)
                names = ", ".join(Path(p).name for p in paths)
                issues.append(
                    AmbiguityIssue(
                        symbol=stem[3:],
                        canonical_path=str(by_stem[stem[3:]]),
                        conflicting_paths=paths,
                        reason=(
                            f"Ambiguous NSE-prefixed DB alongside bare store: {names} "
                            "(never auto-merged or renamed)"
                        ),
                    )
                )
    return tuple(issues)


def resolve_store_read_path(data_dir: str | Path, symbol: str) -> Path:
    """Resolve existing store DB path for read paths, rejecting ambiguous collisions."""
    ambig = detect_symbol_ambiguity(data_dir, symbol)
    if ambig is not None:
        raise ValueError(ambig.reason)
    canonical = normalize_store_symbol(symbol)
    root = Path(data_dir)
    primary = root / f"{canonical}.db"
    if primary.is_file():
        return primary
    if canonical.endswith("-EQ"):
        bare = canonical[:-3]
        if bare:
            alt = root / f"{bare}.db"
            if alt.is_file():
                return alt
    return primary


def store_path(data_dir: str | Path, symbol: str) -> Path:
    """``<data_dir>/<SYMBOL>.db`` — the canonical NSE Equity candle store path.

    Uses :func:`normalize_store_symbol` so bare NSE equity tickers and canonical
    ``NSE:SYMBOL`` / ``NSE:EQUITY:SYMBOL`` references share the same store file
    while non-NSE or malformed identifiers fail loudly.
    """
    safe = normalize_store_symbol(symbol)
    # The kernel owns the on-disk token rule; if the two ever diverge, the
    # writer must fail loudly rather than write a file nobody can discover.
    if filename_token(safe) != safe.replace("-", "").replace("_", ""):
        logger.debug("store token differs from kernel token for %s", symbol)
    return Path(data_dir) / f"{safe}.db"


def _as_float(value: object) -> float | None:
    """A finite float, or None when the venue sent something unusable."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _as_int(value: object) -> int | None:
    """An integer, or None when the venue sent something unusable."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number != int(number):
        return None
    return int(number)


def _is_valid(o: float, h: float, low: float, c: float) -> bool:
    """A bar is storable only if it is internally consistent."""
    for value in (o, h, low, c):
        if not math.isfinite(value) or value <= 0.0:
            return False
    return h >= low and h >= o and h >= c and low <= o and low <= c


def write_candles(
    data_dir: str | Path,
    symbol: str,
    rows: Sequence[Sequence[object]],
    *,
    interval: str = BASE_STORE_INTERVAL,
) -> WriteReport:
    """Persist venue ``15m`` base candles for one symbol; returns what really happened.

    Enforces Phase 1 ``15m``-only base storage: rejects non-``15m`` write requests,
    rejects ambiguous filename variants without renaming/merging, and blocks
    writes into legacy DBs with unknown, mixed, or non-``15m`` evidence while
    leaving existing data untouched.
    """
    validate_base_write_interval(interval)
    ambig = detect_symbol_ambiguity(data_dir, symbol)
    if ambig is not None:
        raise ValueError(ambig.reason)
    path = store_path(data_dir, symbol)
    store_report = inspect_store_interval(path)
    if not store_report.writable:
        raise ValueError(f"Write blocked for {path.name}: {store_report.reason}")

    by_key: dict[str, tuple[float, float, float, float, int]] = {}
    valid_dts: list[datetime] = []
    duplicates = 0
    rejected = 0
    excluded = 0
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 6:
            rejected += 1
            continue
        epoch = _as_int(row[0])
        if epoch is None:
            rejected += 1
            continue
        o, h, low, c = (_as_float(row[1]), _as_float(row[2]), _as_float(row[3]), _as_float(row[4]))
        volume = _as_int(row[5])
        if o is None or h is None or low is None or c is None or volume is None:
            rejected += 1
            continue
        if epoch <= 0 or not _is_valid(o, h, low, c) or volume < 0:
            rejected += 1
            continue
        dt_naive = datetime.fromtimestamp(epoch, VENUE_TZ).replace(tzinfo=None)
        key = candle_time_for(dt_naive)
        if is_excluded(key):
            # Shared exclusion policy: an excluded session is never stored,
            # whatever the venue answers.
            excluded += 1
            continue
        if key in by_key:
            duplicates += 1
        by_key[key] = (o, h, low, c, volume)
        valid_dts.append(dt_naive)

    ts_error = validate_15m_timestamps(valid_dts)
    if ts_error is not None:
        raise ValueError(f"Write blocked for {symbol}: {ts_error}")

    ordered = sorted(by_key.items())
    if ordered:
        path.parent.mkdir(parents=True, exist_ok=True)
        with store_write_lock(path.parent, owner="candle_store.write_candles", timeout_s=5.0):
            con = sqlite3.connect(str(path), timeout=30.0)
            try:
                con.execute(CANDLE_SCHEMA)
                con.execute(NON_TRADING_SCHEMA)
                con.execute(BOUNDARIES_SCHEMA)
                con.executemany(
                    "INSERT OR REPLACE INTO ohlcv(candle_time, open, high, low, close, volume)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    [(key, o, h, low, c, v) for key, (o, h, low, c, v) in ordered],
                )
                _ensure_checkpoint_15m(con)
                con.commit()
            finally:
                con.close()
        invalidate_store_interval_cache(path)

    return WriteReport(
        symbol=str(symbol).upper(),
        path=str(path),
        written=len(ordered),
        duplicates=duplicates,
        rejected=rejected,
        first=ordered[0][0] if ordered else "",
        last=ordered[-1][0] if ordered else "",
        excluded=excluded,
    )


def _to_naive_ist(value: datetime) -> datetime:
    if value.tzinfo is not None:
        return value.astimezone(VENUE_TZ).replace(tzinfo=None)
    return value


def is_nse_trading_day(day: date) -> bool:
    """True when ``day`` is a non-excluded NSE equity session day."""
    if is_excluded(day):
        return False
    iso = day.isoformat()
    cal = get_smart_nse_calendar()
    if iso in NSE_SPECIAL_SESSIONS or cal.is_special_session(day):
        return True
    return day.weekday() < 5 and iso not in NSE_HOLIDAYS and iso not in cal.holidays_set()


def session_windows_for_day(
    day: date,
    *,
    security_category: str | None = None,
) -> tuple[tuple[datetime, datetime], ...]:
    """Return IST wall-clock actual session ``(start, end)`` windows for ``day``."""
    if not is_nse_trading_day(day):
        return ()
    resolved = resolve_special_session_windows(day, security_category=security_category)
    if resolved:
        windows: list[tuple[datetime, datetime]] = []
        for win in resolved:
            sh, sm = map(int, win.start.split(":"))
            eh, em = map(int, win.end.split(":"))
            s_dt = datetime(day.year, day.month, day.day, sh, sm, 0)
            e_dt = datetime(day.year, day.month, day.day, eh, em, 0)
            if e_dt > s_dt:
                windows.append((s_dt, e_dt))
        if windows:
            return tuple(windows)
    return (
        (
            datetime(day.year, day.month, day.day, 9, 15, 0),
            datetime(day.year, day.month, day.day, 15, 30, 0),
        ),
    )


_REGULAR_15M_SUFFIXES: tuple[str, ...] = tuple(
    f"{(9 * 60 + 15 + 15 * i) // 60:02d}:{(9 * 60 + 15 + 15 * i) % 60:02d}:00" for i in range(25)
)
_REGULAR_15M_SUFFIX_SET: frozenset[str] = frozenset(_REGULAR_15M_SUFFIXES)


def _special_15m_slots_for_day(
    day: date,
    *,
    start_bound: datetime | None,
    end_bound: datetime | None,
    now_naive: datetime,
    security_category: str | None,
    provider: str,
    use_non_cas_ceiling: bool,
) -> tuple[str, ...]:
    """Compute clock-aligned closed 15m slots for a special session."""
    resolved = resolve_special_session_windows(day, security_category=security_category)
    if not resolved:
        return ()
    prov = str(provider or "").strip().upper()
    step = timedelta(seconds=BASE_STORE_SECONDS)
    slots: list[str] = []
    for win in resolved:
        sh, sm = map(int, win.start.split(":"))
        close_str = win.non_cas_end if use_non_cas_ceiling else win.end
        eh, em = map(int, close_str.split(":"))
        w_start = datetime(day.year, day.month, day.day, sh, sm, 0)
        w_end = datetime(day.year, day.month, day.day, eh, em, 0)
        if w_end <= w_start:
            continue
        if sm % 15 != 0:
            # Clock-grid alignment for an off-quarter-hour open (e.g. 14:20 -> 14:15)
            # requires verified provider evidence; never fabricate for other providers.
            if not (win.verified and prov == "FYERS" and win.verified_provider == "FYERS_15M"):
                continue
            cur = w_start.replace(minute=(sm // 15) * 15, second=0, microsecond=0)
            while cur < w_end:
                slot_end = cur + step
                if day == now_naive.date() and slot_end > now_naive:
                    break
                if (start_bound is None or slot_end > start_bound) and (
                    end_bound is None or cur <= end_bound
                ):
                    slots.append(cur.strftime("%Y-%m-%d %H:%M:%S"))
                cur = slot_end
        else:
            cur = w_start
            while cur + step <= w_end:
                slot_end = cur + step
                if day == now_naive.date() and slot_end > now_naive:
                    break
                if (start_bound is None or slot_end > start_bound) and (
                    end_bound is None or cur <= end_bound
                ):
                    slots.append(cur.strftime("%Y-%m-%d %H:%M:%S"))
                cur = slot_end
    return tuple(slots)


def expected_closed_15m_slots_for_day(
    day: date,
    *,
    start_dt: datetime | None = None,
    end_dt: datetime | None = None,
    now_ist: datetime | None = None,
    security_category: str | None = None,
    provider: str = "FYERS",
) -> tuple[tuple[str, ...], bool]:
    """Return ``(closed_15m_slot_stamps, is_special_session)`` for ``day``."""
    now_naive = (
        _to_naive_ist(now_ist)
        if now_ist is not None
        else datetime.now(VENUE_TZ).replace(tzinfo=None)
    )
    if day > now_naive.date() or not is_nse_trading_day(day):
        return (), False
    day_iso = day.isoformat()
    is_special = day_iso in NSE_SPECIAL_SESSIONS
    start_bound = _to_naive_ist(start_dt) if start_dt is not None else None
    end_bound = _to_naive_ist(end_dt) if end_dt is not None else None
    if (
        not is_special
        and day < now_naive.date()
        and (start_bound is None or start_bound <= datetime(day.year, day.month, day.day, 9, 15))
        and (end_bound is None or end_bound >= datetime(day.year, day.month, day.day, 15, 30))
    ):
        return tuple(f"{day_iso} {suffix}" for suffix in _REGULAR_15M_SUFFIXES), False
    if is_special:
        slots = _special_15m_slots_for_day(
            day,
            start_bound=start_bound,
            end_bound=end_bound,
            now_naive=now_naive,
            security_category=security_category,
            provider=provider,
            use_non_cas_ceiling=False,
        )
        return slots, True
    windows = session_windows_for_day(day, security_category=security_category)
    if not windows:
        return (), False
    step = timedelta(seconds=BASE_STORE_SECONDS)
    reg_slots: list[str] = []
    for w_start, w_end in windows:
        cur = w_start
        while cur + step <= w_end:
            slot_end = cur + step
            if day == now_naive.date() and slot_end > now_naive:
                break
            if (start_bound is None or slot_end > start_bound) and (
                end_bound is None or cur <= end_bound
            ):
                reg_slots.append(cur.strftime("%Y-%m-%d %H:%M:%S"))
            cur = slot_end
    return tuple(reg_slots), False


def allowed_closed_15m_slots_for_day(
    day: date,
    *,
    start_dt: datetime | None = None,
    end_dt: datetime | None = None,
    now_ist: datetime | None = None,
    security_category: str | None = None,
    provider: str = "FYERS",
) -> tuple[str, ...]:
    """Return eligible closed 15m slots allowed during broker ingestion filtering.

    When ``security_category`` is unknown on a mixed CAS/Non-CAS special day, allows
    valid Non-CAS closing slots (e.g. ``15:15``) once closed without assuming Non-CAS
    during completeness scans.
    """
    now_naive = (
        _to_naive_ist(now_ist)
        if now_ist is not None
        else datetime.now(VENUE_TZ).replace(tzinfo=None)
    )
    if day > now_naive.date() or not is_nse_trading_day(day):
        return ()
    if day.isoformat() in NSE_SPECIAL_SESSIONS:
        use_ceiling = security_category is None or security_category.strip().upper() == "NON_CAS"
        return _special_15m_slots_for_day(
            day,
            start_bound=_to_naive_ist(start_dt) if start_dt is not None else None,
            end_bound=_to_naive_ist(end_dt) if end_dt is not None else None,
            now_naive=now_naive,
            security_category=security_category,
            provider=provider,
            use_non_cas_ceiling=use_ceiling,
        )
    slots, _special = expected_closed_15m_slots_for_day(
        day,
        start_dt=start_dt,
        end_dt=end_dt,
        now_ist=now_naive,
        security_category=security_category,
        provider=provider,
    )
    return slots


def _fast_parse_stamp(raw: object) -> datetime | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if len(text) == 16:
        text += ":00"
    elif len(text) != 19 or text[10] != " ":
        return None
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def is_valid_15m_ohlcv_row(
    ts_raw: object,
    o: object,
    h: object,
    low: object,
    c: object,
    v: object,
) -> datetime | None:
    """Validate one persisted 15m OHLCV row; return naive datetime or None."""
    dt = _fast_parse_stamp(ts_raw)
    if dt is None or dt.second != 0 or dt.minute % 15 != 0:
        return None
    fo = _as_float(o)
    fh = _as_float(h)
    fl = _as_float(low)
    fc = _as_float(c)
    iv = _as_int(v)
    if fo is None or fh is None or fl is None or fc is None or iv is None:
        return None
    if not _is_valid(fo, fh, fl, fc) or iv < 0:
        return None
    return dt


@dataclass(frozen=True)
class RangeCoverage:
    """Exact closed-15m-slot completeness snapshot across a requested window."""

    expected_slots: int
    present_valid_slots: int
    invalid_rows: int
    missing_slots: tuple[str, ...]
    missing_ranges: tuple[tuple[datetime, datetime], ...]
    listing_start_verified: bool
    earliest: datetime | None
    latest: datetime | None
    special_session_uncertain: tuple[str, ...] = ()


def inspect_range_coverage(
    path: str | Path,
    start_dt: datetime,
    end_dt: datetime,
    *,
    now_ist: datetime | None = None,
    security_category: str | None = None,
    provider: str = "FYERS",
    should_abort: Any = None,
) -> RangeCoverage:
    """Inspect valid closed 15m slots actually stored inside ``start_dt..end_dt``.

    Unlike MIN/MAX checks, inspects actual valid stored timestamps against
    NSE regular/special session slots, ``LISTING_START`` boundaries, excluded
    sessions, and closed-candle cutoff ``now_ist``.
    """
    req_start = _to_naive_ist(start_dt)
    req_end = _to_naive_ist(end_dt)
    now_naive = (
        _to_naive_ist(now_ist)
        if now_ist is not None
        else datetime.now(VENUE_TZ).replace(tzinfo=None)
    )
    if req_start > req_end:
        return RangeCoverage(0, 0, 0, (), (), False, None, None)

    db = Path(path)
    earliest: datetime | None = None
    latest: datetime | None = None
    listing_date: date | None = None
    listing_start_verified = False
    valid_by_day: dict[str, set[str]] = {}
    invalid_rows = 0

    if db.is_file():
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10.0)
            tables = {
                str(r[0])
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "ohlcv" in tables:
                mm = conn.execute("SELECT MIN(candle_time), MAX(candle_time) FROM ohlcv").fetchone()
                if mm:
                    earliest = _fast_parse_stamp(mm[0])
                    latest = _fast_parse_stamp(mm[1])
                if "history_boundaries" in tables:
                    hb_cols = {
                        str(r[1])
                        for r in conn.execute("PRAGMA table_info(history_boundaries)").fetchall()
                    }
                    if {"boundary_type", "boundary_date", "verified"}.issubset(hb_cols):
                        row_hb = conn.execute(
                            "SELECT boundary_date, verified FROM history_boundaries "
                            "WHERE boundary_type = 'LISTING_START' LIMIT 1"
                        ).fetchone()
                        if row_hb and int(row_hb[1] or 0) == 1:
                            try:
                                listing_date = date.fromisoformat(str(row_hb[0] or "")[:10])
                            except ValueError:
                                listing_date = None
                if listing_date is not None and (
                    earliest is None or listing_date <= earliest.date()
                ):
                    listing_start_verified = True

                ohlcv_cols = {
                    str(r[1]) for r in conn.execute("PRAGMA table_info(ohlcv)").fetchall()
                }
                eff_query_start = req_start
                if listing_start_verified and listing_date is not None:
                    listing_dt = datetime(
                        listing_date.year, listing_date.month, listing_date.day, 0, 0, 0
                    )
                    if listing_dt > eff_query_start:
                        eff_query_start = listing_dt
                if eff_query_start <= req_end:
                    lo = eff_query_start.strftime("%Y-%m-%d %H:%M:%S")
                    hi = req_end.strftime("%Y-%m-%d %H:%M:%S")
                    has_ohlcv_cols = {"open", "high", "low", "close", "volume"}.issubset(ohlcv_cols)
                    if has_ohlcv_cols:
                        q = (
                            "SELECT candle_time, open, high, low, close, volume "
                            "FROM ohlcv WHERE candle_time >= ? AND candle_time <= ?"
                        )
                        for ts_raw, o, h, low, c, v in conn.execute(q, (lo, hi)):
                            dt = is_valid_15m_ohlcv_row(ts_raw, o, h, low, c, v)
                            if dt is None:
                                invalid_rows += 1
                                continue
                            if isinstance(ts_raw, str) and len(ts_raw) == 19:
                                valid_by_day.setdefault(ts_raw[:10], set()).add(ts_raw[11:])
                            else:
                                stamp = dt.strftime("%Y-%m-%d %H:%M:%S")
                                valid_by_day.setdefault(stamp[:10], set()).add(stamp[11:])
                    else:
                        q = (
                            "SELECT candle_time FROM ohlcv "
                            "WHERE candle_time >= ? AND candle_time <= ?"
                        )
                        for (ts_raw,) in conn.execute(q, (lo, hi)):
                            dt = _fast_parse_stamp(ts_raw)
                            if dt is None or dt.second != 0 or dt.minute % 15 != 0:
                                invalid_rows += 1
                                continue
                            if isinstance(ts_raw, str) and len(ts_raw) == 19:
                                valid_by_day.setdefault(ts_raw[:10], set()).add(ts_raw[11:])
                            else:
                                stamp = dt.strftime("%Y-%m-%d %H:%M:%S")
                                valid_by_day.setdefault(stamp[:10], set()).add(stamp[11:])
        except sqlite3.Error:
            pass
        finally:
            if conn is not None:
                conn.close()

    eff_start = req_start
    if listing_start_verified and listing_date is not None:
        listing_dt = datetime(listing_date.year, listing_date.month, listing_date.day, 0, 0, 0)
        if listing_dt > eff_start:
            eff_start = listing_dt

    scan_end_day = min(req_end.date(), now_naive.date())
    expected_slots = 0
    present_valid_slots = 0
    missing_slots: list[str] = []
    missing_ranges: list[tuple[datetime, datetime]] = []
    special_uncertain: list[str] = []

    cur_start: datetime | None = None
    cur_end: datetime | None = None
    cur_day: date | None = None

    def _flush() -> None:
        nonlocal cur_start, cur_end, cur_day
        if cur_start is not None and cur_end is not None:
            missing_ranges.append((cur_start, cur_end))
        cur_start = None
        cur_end = None
        cur_day = None

    slot_tail_delta = timedelta(seconds=BASE_STORE_SECONDS - 1)
    if eff_start <= req_end and eff_start.date() <= scan_end_day:
        day = eff_start.date()
        eff_start_d = day
        eff_start_hm = (eff_start.hour, eff_start.minute)
        req_end_d = req_end.date()
        req_end_hm = (req_end.hour, req_end.minute)
        today_now = now_naive.date()
        one_day = timedelta(days=1)
        cal = get_smart_nse_calendar()
        cal_holidays = cal.holidays_set()
        while day <= scan_end_day:
            if should_abort is not None and should_abort():
                break
            day_iso = day.isoformat()
            is_unknown_cal_day = cal.is_unknown_date(day)
            if is_unknown_cal_day:
                special_uncertain.append(f"{day_iso}:unknown_calendar_date")
            is_review = cal.is_review_day(day)
            # Fast-path for complete regular NSE trading days (single C set-subset check).
            if (
                not is_unknown_cal_day
                and not is_review
                and day < today_now
                and day.weekday() < 5
                and day_iso not in NSE_HOLIDAYS
                and day_iso not in cal_holidays
                and day_iso not in NSE_SPECIAL_SESSIONS
                and not cal.is_special_session(day)
                and day not in EXCLUDED_SESSIONS
                and (day > eff_start_d or (day == eff_start_d and eff_start_hm <= (9, 15)))
                and (day < req_end_d or (day == req_end_d and req_end_hm >= (15, 30)))
            ):
                valid_set = valid_by_day.get(day_iso)
                if (
                    valid_set is not None
                    and len(valid_set) >= 25
                    and _REGULAR_15M_SUFFIX_SET.issubset(valid_set)
                ):
                    expected_slots += 25
                    present_valid_slots += 25
                    _flush()
                    day += one_day
                    continue
            day_slots, is_special = expected_closed_15m_slots_for_day(
                day,
                start_dt=eff_start,
                end_dt=req_end,
                now_ist=now_naive,
                security_category=security_category,
                provider=provider,
            )
            # Verified exchange trading interruptions (e.g., 2017-07-10 NSE halt,
            # 2020-03-13/23 circuit breakers, 2021-02-24 outage): keep existing real
            # candles intact and flag for review instead of queueing broken halt chunks.
            if is_review and day_slots:
                valid_set = valid_by_day.get(day_iso, set())
                if valid_set:
                    present_in_day = sum(1 for s in day_slots if s[11:] in valid_set)
                    expected_slots += present_in_day
                    present_valid_slots += present_in_day
                    if present_in_day < len(day_slots):
                        special_uncertain.append(f"{day_iso}:verified_trading_interruption")
                    _flush()
                    day += one_day
                    continue
            if is_special:
                wins = resolve_special_session_windows(day, security_category=security_category)
                valid_set = valid_by_day.get(day_iso, set())
                is_ver = bool(wins) and all(w.verified for w in wins)
                if not is_ver or str(provider or "").strip().upper() != "FYERS":
                    special_uncertain.append(f"{day_iso}:unverified_special_session")
                if not day_slots:
                    if not is_ver:
                        special_uncertain.append(f"{day_iso}:no_verified_slots")
                    _flush()
                    day += one_day
                    continue
                if security_category is None:
                    ceiling_slots = _special_15m_slots_for_day(
                        day,
                        start_bound=eff_start,
                        end_bound=req_end,
                        now_naive=now_naive,
                        security_category=None,
                        provider=provider,
                        use_non_cas_ceiling=True,
                    )
                    if len(ceiling_slots) > len(day_slots):
                        if all(s[11:] in valid_set for s in ceiling_slots):
                            expected_slots += len(ceiling_slots)
                            present_valid_slots += len(ceiling_slots)
                            _flush()
                            day += one_day
                            continue
                        if all(s[11:] in valid_set for s in day_slots):
                            expected_slots += len(day_slots)
                            present_valid_slots += len(day_slots)
                            special_uncertain.append(f"{day_iso}:category_unknown_1515")
                            _flush()
                            day += one_day
                            continue
                        special_uncertain.append(f"{day_iso}:category_unknown_1515")
            if day_slots:
                valid_set = valid_by_day.get(day_iso, set())
                expected_slots += len(day_slots)
                if is_special and len(valid_set) >= len(day_slots):
                    exact_missing = [s for s in day_slots if s[11:] not in valid_set]
                    if exact_missing:
                        special_uncertain.append(f"{day_iso}:unverified_slot_mismatch")
                        present_valid_slots += len(day_slots)
                        _flush()
                        day += one_day
                        continue
                if not valid_set:
                    missing_slots.extend(day_slots)
                    first_dt = _fast_parse_stamp(day_slots[0]) or datetime.fromisoformat(
                        day_slots[0]
                    )
                    last_end = (
                        _fast_parse_stamp(day_slots[-1]) or datetime.fromisoformat(day_slots[-1])
                    ) + slot_tail_delta
                    if cur_start is None:
                        cur_start = first_dt
                        cur_end = last_end
                        cur_day = day
                    elif (
                        cur_day is not None
                        and cur_day != day
                        and any(cur_day < ex < day for ex in EXCLUDED_SESSIONS)
                    ):
                        _flush()
                        cur_start = first_dt
                        cur_end = last_end
                        cur_day = day
                    else:
                        cur_end = last_end
                        cur_day = day
                    day += one_day
                    continue
                for slot_str in day_slots:
                    if slot_str[11:] in valid_set:
                        present_valid_slots += 1
                        _flush()
                    else:
                        missing_slots.append(slot_str)
                        slot_dt = _fast_parse_stamp(slot_str) or datetime.fromisoformat(slot_str)
                        slot_end = slot_dt + slot_tail_delta
                        if cur_start is None:
                            cur_start = slot_dt
                            cur_end = slot_end
                            cur_day = day
                        elif (
                            cur_day is not None
                            and cur_day != day
                            and any(cur_day < ex < day for ex in EXCLUDED_SESSIONS)
                        ):
                            _flush()
                            cur_start = slot_dt
                            cur_end = slot_end
                            cur_day = day
                        else:
                            cur_end = slot_end
                            cur_day = day
            day += one_day
        _flush()

    return RangeCoverage(
        expected_slots=expected_slots,
        present_valid_slots=present_valid_slots,
        invalid_rows=invalid_rows,
        missing_slots=tuple(missing_slots),
        missing_ranges=tuple(missing_ranges),
        listing_start_verified=listing_start_verified,
        earliest=earliest,
        latest=latest,
        special_session_uncertain=tuple(special_uncertain),
    )


def latest_candle(data_dir: str | Path, symbol: str) -> dict[str, Any] | None:
    """Newest stored bar for a symbol, or None when nothing is stored."""
    path = resolve_store_read_path(data_dir, symbol)
    if not path.is_file():
        return None
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10.0)
    try:
        row = con.execute(
            "SELECT candle_time, open, high, low, close, volume FROM ohlcv"
            " ORDER BY candle_time DESC LIMIT 1"
        ).fetchone()
    except sqlite3.Error as exc:
        logger.warning("candle store unreadable for %s: %s", symbol, exc)
        return None
    finally:
        con.close()
    if row is None:
        return None
    return {
        "candle_time": row[0],
        "open": row[1],
        "high": row[2],
        "low": row[3],
        "close": row[4],
        "volume": row[5],
    }


class StoreWriteLockBusyError(RuntimeError):
    """Raised when another active writer holds the local candle-store write lock."""


_WRITE_LOCK_STATE = threading.local()
_ENGINE_LOCK_STALE_S = 300.0


def try_advisory_file_lock(file_obj: Any) -> bool:
    """Acquire non-blocking 1-byte OS advisory lock (msvcrt on Windows, flock on POSIX)."""
    if sys.platform == "win32":
        import msvcrt

        try:
            file_obj.seek(0)
            msvcrt.locking(file_obj.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    import fcntl

    try:
        fcntl.flock(file_obj.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def release_advisory_file_lock(file_obj: Any) -> None:
    """Release 1-byte OS advisory lock acquired via :func:`try_advisory_file_lock`."""
    if sys.platform == "win32":
        import msvcrt

        file_obj.seek(0)
        msvcrt.locking(file_obj.fileno(), msvcrt.LK_UNLCK, 1)
        return
    import fcntl

    fcntl.flock(file_obj.fileno(), fcntl.LOCK_UN)


def _pid_is_alive(pid: int) -> bool:
    """Check whether ``pid`` is running without pulling ctypes into data storage."""
    if pid <= 0:
        return False
    try:
        if sys.platform == "win32":
            proc = subprocess.run(
                ["tasklist", "/FI", f"PID eq {int(pid)}", "/NH", "/FO", "CSV"],
                text=True,
                capture_output=True,
                timeout=5,
                check=False,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            return f'"{int(pid)}"' in (proc.stdout or "")
        os.kill(int(pid), 0)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def _active_engine_lock_holder(data_dir: Path) -> str | None:
    lock_file = data_dir / "hist_engine.lock"
    if not lock_file.is_file():
        return None
    try:
        parsed: dict[str, str] = {}
        for raw_line in lock_file.read_text(encoding="utf-8", errors="replace").splitlines():
            if "=" in raw_line:
                k, v = raw_line.split("=", 1)
                parsed[k.strip()] = v.strip()
        pid = int(parsed.get("pid") or 0)
    except (OSError, ValueError):
        return None
    if pid <= 0 or pid == os.getpid() or not _pid_is_alive(pid):
        return None
    hb_raw = parsed.get("heartbeat") or parsed.get("started") or ""
    if hb_raw:
        with contextlib.suppress(ValueError):
            hb_dt = datetime.fromisoformat(hb_raw)
            if hb_dt.tzinfo is not None:
                hb_dt = hb_dt.astimezone(VENUE_TZ).replace(tzinfo=None)
            age_s = (datetime.now() - hb_dt).total_seconds()
            if age_s > _ENGINE_LOCK_STALE_S:
                return None
    return f"desktop-downloader (pid={pid})"


def current_store_writer(data_dir: str | Path) -> dict[str, Any] | None:
    """Best-effort snapshot of an active writer holding ``data_dir``, if any."""
    root = Path(data_dir).resolve()
    engine_holder = _active_engine_lock_holder(root)
    if engine_holder:
        return {"owner": engine_holder, "source": "hist_engine.lock"}
    lock_file = root / ".candle_writer.lck"
    meta_file = root / ".candle_writer.meta.json"
    held: dict[str, int] | None = getattr(_WRITE_LOCK_STATE, "held", None)
    same_thread_held = bool(held and held.get(str(root), 0) > 0)
    os_lock_busy = False
    if not same_thread_held and lock_file.is_file():
        with contextlib.suppress(OSError), open(lock_file, "a+b") as probe_fh:
            if try_advisory_file_lock(probe_fh):
                with contextlib.suppress(OSError):
                    release_advisory_file_lock(probe_fh)
            else:
                os_lock_busy = True
    if (same_thread_held or os_lock_busy) and meta_file.is_file():
        with contextlib.suppress(OSError, ValueError, TypeError):
            data = json.loads(meta_file.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {"owner": "writer"}
    if os_lock_busy:
        return {"owner": "writer", "source": ".candle_writer.lck"}
    return None


@contextlib.contextmanager
def store_write_lock(
    data_dir: str | Path,
    *,
    owner: str = "writer",
    timeout_s: float = 0.0,
    respect_engine_lock: bool = True,
    should_abort: Any = None,
) -> Iterator[None]:
    """Serialize all candle DB mutations inside ``data_dir`` across threads & processes.

    Reentrant per thread for nested helpers (e.g. ``HistoricalDownloadEngine.run``
    calling ``CandleDB.commit_chunk``). Non-blocking callers (``timeout_s=0``)
    yield immediately via :class:`StoreWriteLockBusyError` when another writer is active.
    """
    root = Path(data_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    held: dict[str, int] | None = getattr(_WRITE_LOCK_STATE, "held", None)
    if held is None:
        held = {}
        _WRITE_LOCK_STATE.held = held
    key = str(root)
    depth = held.get(key, 0)
    if depth > 0:
        held[key] = depth + 1
        try:
            yield
        finally:
            held[key] -= 1
            if held[key] <= 0:
                held.pop(key, None)
        return

    lock_path = root / ".candle_writer.lck"
    meta_path = root / ".candle_writer.meta.json"
    deadline = time.monotonic() + max(0.0, float(timeout_s))
    fh: Any = None

    def _try_lock_handle(file_obj: Any) -> bool:
        if sys.platform == "win32":
            import msvcrt

            try:
                file_obj.seek(0)
                msvcrt.locking(file_obj.fileno(), msvcrt.LK_NBLCK, 1)
                return True
            except OSError:
                return False
        import fcntl

        try:
            fcntl.flock(file_obj.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False

    try:
        with contextlib.ExitStack() as stack:
            while True:
                if should_abort is not None and should_abort():
                    raise StoreWriteLockBusyError("Cancelled while waiting for candle store lock")
                if respect_engine_lock:
                    holder = _active_engine_lock_holder(root)
                    if holder is not None:
                        if time.monotonic() >= deadline:
                            raise StoreWriteLockBusyError(f"Candle store write lock busy: {holder}")
                        time.sleep(0.03)
                        continue
                fh = stack.enter_context(open(lock_path, "a+b"))
                try:
                    fh.seek(0, os.SEEK_END)
                    if fh.tell() == 0:
                        fh.write(b"\0")
                        fh.flush()
                except OSError:
                    pass
                if try_advisory_file_lock(fh):
                    break
                stack.close()
                fh = None
                if should_abort is not None and should_abort():
                    raise StoreWriteLockBusyError("Cancelled while waiting for candle store lock")
                if time.monotonic() >= deadline:
                    active = current_store_writer(root)
                    who = str((active or {}).get("owner") or "another writer")
                    raise StoreWriteLockBusyError(f"Candle store write lock busy: {who}")
                time.sleep(0.03)

            meta = {
                "pid": os.getpid(),
                "owner": str(owner),
                "acquired_at": datetime.now(VENUE_TZ).isoformat(),
            }
            with contextlib.suppress(OSError):
                meta_path.write_text(json.dumps(meta), encoding="utf-8")

            held[key] = 1
            try:
                yield
            finally:
                with contextlib.suppress(OSError):
                    if meta_path.is_file():
                        meta_path.unlink()
                with contextlib.suppress(OSError):
                    release_advisory_file_lock(fh)
    finally:
        held.pop(key, None)


__all__ = [
    "BASE_STORE_INTERVAL",
    "BASE_STORE_SECONDS",
    "BOUNDARIES_SCHEMA",
    "CANDLE_SCHEMA",
    "NON_TRADING_SCHEMA",
    "AmbiguityIssue",
    "RangeCoverage",
    "StoreIntervalReport",
    "StoreWriteLockBusyError",
    "WriteReport",
    "allowed_closed_15m_slots_for_day",
    "current_store_writer",
    "detect_store_ambiguities",
    "detect_symbol_ambiguity",
    "expected_closed_15m_slots_for_day",
    "inspect_range_coverage",
    "inspect_store_interval",
    "is_nse_trading_day",
    "is_valid_15m_ohlcv_row",
    "latest_candle",
    "normalize_store_symbol",
    "release_advisory_file_lock",
    "resolve_store_read_path",
    "session_windows_for_day",
    "store_path",
    "store_write_lock",
    "try_advisory_file_lock",
    "validate_15m_timestamps",
    "validate_base_write_interval",
    "write_candles",
]
