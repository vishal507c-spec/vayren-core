# pyright: reportOptionalMemberAccess=false, reportArgumentType=false, reportAttributeAccessIssue=false
# =============================================================================
#  HISTORICAL DOWNLOAD ENGINE  —  MODE 1
#  ─────────────────────────────────────────────────────────────────────────────
#  PURPOSE : Download historical OHLCV data only.
#            Detects NOT_STARTED / PARTIAL_DOWNLOAD symbols and fills missing
#            head / tail / full-history coverage.
#
#  MUST NEVER DO:
#    ✗  Gap Detection / Day Coverage Audit
#    ✗  Repair or Repair Queue Creation
#    ✗  Verification
#    ✗  Non-Trading Validation
#
#  ARCHITECTURE RULE — CANDLE DATABASES ARE THE ONLY SOURCE OF TRUTH
#    ✓  Candle databases  (SYMBOL_INTERVAL.db — ohlcv + non_trading tables)
#    ✓  token.json        (auth token only — DISPOSABLE)
#    ✓  .lock file        (PID file — DISPOSABLE)
#    ✓  Log files         (observability only — DISPOSABLE)
#
#    ✗  engine.db / work_queue / progress files / audit files / repair files
#       symbol status / completion flags — FORBIDDEN
#
#  RECOVERY GUARANTEE
#    Deleting engine.lock, logs, or any metadata file NEVER loses progress.
#    Engine reconstructs complete state from candle DBs alone on every startup.
#
#  STARTUP SEQUENCE (every run, no exceptions)
#    1. Scan all candle DBs → derive SymbolInfo
#    2. Build in-memory download queue from scan
#    3. Execute queue
#    4. Repeat until all symbols reach DOWNLOAD_COMPLETE or MAX_PASSES reached
#
#  SAFETY RULES (inherited unchanged from V9.1)
#    Rule 1  – Market hours blocked (09:15–15:30 IST)
#    Rule 3  – Randomised delays + exponential backoff
#    Rule 4  – Emergency stop on 3 consecutive 429s
#    Rule 5  – Sequential requests only
#    Rule 6  – Incremental updates (never re-download healthy data)
#    Rule 7  – IST time gate at startup
#    Rule 8  – Hard stop on auth failure
#    Rule 11 – Global throttle (max 2 req/s)
#    Rule 12 – Finish one symbol fully before next
#    Rule 13 – Real Data Coverage Mode
# =============================================================================

import csv as _csv
import inspect
import logging
import math
import os
import platform
import random
import re
import signal
import sqlite3
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Protocol, Set, Tuple, cast

from broker.interfaces.historical import AbortController
from data.candle_policy import (
    EXCLUDED_SESSIONS,
    clip_excluded,
    filter_excluded_candles,
    is_excluded,
)
from data.nse_calendar import get_smart_nse_calendar
from data.settings import NSE_HOLIDAYS as _SETTINGS_NSE_HOLIDAYS
from data.settings import NSE_SPECIAL_SESSIONS


# ── Broker boundary (the ONLY changed area of this file) ───────────────────
# The original file performed its own Zerodha Selenium auto-login here. That
# is the single behaviour changed by this integration: authentication now
# comes from the broker CONNECTED in VAYREN's SYSTEM UI (see AuthEngine below).
# No download logic, database handling, recovery rule or execution sequence
# below this line was altered.
class KiteConnect(Protocol):
    """The two-call Kite surface consumed by FetchEngine / InstrumentResolver."""

    def instruments(self, exchange: str = "NSE") -> List[Dict]: ...

    def historical_data(
        self,
        instrument_token: int,
        from_date: datetime,
        to_date: datetime,
        interval: str,
        continuous: bool = False,
        oi: bool = False,
    ) -> List[Dict]: ...


# =============================================================================
#  CONFIG
# =============================================================================

# Embedded credentials are deliberately NOT copied into the application.
# Authentication is supplied by the broker CONNECTED in VAYREN's SYSTEM UI:
# see AuthEngine below (the only behavioural change to this engine).
DATA_FOLDER = "D:\\ZerodhaTradingData"

LOCK_FILE = os.path.join(DATA_FOLDER, "hist_engine.lock")

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
SYMBOLS_CSV = os.path.join(SCRIPT_DIR, "symbols.csv")
LOGS_DIR = os.path.join(SCRIPT_DIR, "logs")

CHUNK_DAYS = 200
MAX_HISTORY_YEARS = 10
MAX_RETRIES = 5
RETRY_DELAY_S = 5

CHUNK_DELAY_MIN = 1.0
CHUNK_DELAY_MAX = 2.0
SYMBOL_DELAY_MIN = 2.0
SYMBOL_DELAY_MAX = 4.0

MAX_CONSECUTIVE_429 = 3
MAX_LOCAL_COOLDOWN_WAITS = 6
MAX_TOTAL_COOLDOWN_WAIT_S = 300.0
RECENT_PROBE_SKIP_DAYS = 30

MARKET_OPEN_H, MARKET_OPEN_M = 9, 15
MARKET_CLOSE_H, MARKET_CLOSE_M = 15, 40
IST = timezone(timedelta(hours=5, minutes=30))

MIN_INTER_CALL_SECONDS = 0.5

HEAD_TOLERANCE_TRADING_DAYS = 5

LOCK_STALE_SECONDS = 120

INTERVAL_LABEL: Dict[str, str] = {
    "minute": "1m",
    "5minute": "5m",
    "15minute": "15m",
    "30minute": "30m",
    "60minute": "60m",
}

INTERVAL_MINUTES: Dict[str, int] = {
    "minute": 1,
    "5minute": 5,
    "15minute": 15,
    "30minute": 30,
    "60minute": 60,
}

# Single source of truth for exchange holidays lives in data.settings.
NSE_HOLIDAYS: Set[str] = set(_SETTINGS_NSE_HOLIDAYS)

_TOKEN_EXPIRED = object()
_RATE_LIMITED = object()
_FETCH_FAILED = object()
_ABORTED = object()

W = 65  # console width


# =============================================================================
#  LOGGING
# =============================================================================


def _setup_logger() -> logging.Logger:
    os.makedirs(LOGS_DIR, exist_ok=True)
    log_file = os.path.join(LOGS_DIR, datetime.now().strftime("%Y-%m-%d") + "_hist_download.log")
    logger = logging.getLogger("HistDownloadEngine")
    logger.setLevel(logging.DEBUG)
    if logger.handlers:
        logger.handlers.clear()
    fh = logging.FileHandler(log_file, encoding="utf-8")
    fh.setLevel(logging.DEBUG)
    ch = logging.StreamHandler(sys.stdout)
    ch.setLevel(logging.WARNING)
    fmt = logging.Formatter("%(asctime)s  %(levelname)-8s  %(message)s", "%Y-%m-%d %H:%M:%S")
    fh.setFormatter(fmt)
    ch.setFormatter(fmt)
    logger.addHandler(fh)
    logger.addHandler(ch)
    return logger


log = _setup_logger()


# =============================================================================
#  GLOBAL API THROTTLE
# =============================================================================


def _sleep_interruptible(
    seconds: float,
    should_abort: Optional[Callable[[], bool]] = None,
    on_tick: Optional[Callable[[float], None]] = None,
) -> bool:
    """Sleep up to ``seconds`` in short 50ms slices; return False immediately on abort."""
    deadline = time.monotonic() + max(0.0, float(seconds))
    last_tick: Optional[int] = None
    while True:
        if should_abort is not None and should_abort():
            return False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return True
        if on_tick is not None:
            sec_left = max(1, int(math.ceil(remaining)))
            if sec_left != last_tick:
                last_tick = sec_left
                try:
                    on_tick(float(sec_left))
                except Exception:
                    pass
        time.sleep(min(0.05, remaining))


class _Throttle:
    def __init__(self):
        self._last: float = 0.0

    def wait(self, should_abort: Optional[Callable[[], bool]] = None) -> bool:
        gap = MIN_INTER_CALL_SECONDS - (time.monotonic() - self._last)
        if gap > 0:
            if not _sleep_interruptible(gap, should_abort):
                return False
        self._last = time.monotonic()
        return True


_throttle = _Throttle()


# =============================================================================
#  TIME / CALENDAR HELPERS
# =============================================================================


def ist_now() -> datetime:
    return datetime.now(tz=IST)


def is_market_open() -> bool:
    from data.settings import resolve_special_session_windows

    n = ist_now()
    if is_excluded(n):
        return False
    iso = n.strftime("%Y-%m-%d")
    if iso in NSE_SPECIAL_SESSIONS:
        windows = resolve_special_session_windows(n.date(), security_category="NON_CAS")
        for win in windows:
            if not win.verified:
                continue
            try:
                sh, sm = map(int, win.start.split(":"))
                eh, em = map(int, win.non_cas_end.split(":"))
            except Exception:
                continue
            mo = n.replace(hour=sh, minute=sm, second=0, microsecond=0)
            mc = n.replace(hour=eh, minute=em, second=0, microsecond=0)
            if mo <= n <= mc:
                return True
        return False
    if n.weekday() >= 5 or iso in NSE_HOLIDAYS:
        return False
    mo = n.replace(hour=MARKET_OPEN_H, minute=MARKET_OPEN_M, second=0, microsecond=0)
    mc = n.replace(hour=MARKET_CLOSE_H, minute=MARKET_CLOSE_M, second=0, microsecond=0)
    return mo <= n <= mc


def is_trading_day(d: datetime) -> bool:
    # An excluded session is neither missing nor saved: it is neutral for
    # coverage, planning and retry counts (exact date, never a weekday).
    if is_excluded(d):
        return False
    iso = d.strftime("%Y-%m-%d")
    cal = get_smart_nse_calendar()
    if iso in NSE_SPECIAL_SESSIONS or cal.is_special_session(d):
        return True
    return d.weekday() < 5 and iso not in NSE_HOLIDAYS and iso not in cal.holidays_set()


def next_trading_day(d: datetime) -> datetime:
    """Return the next NSE CM trading datetime (respecting holidays & special sessions)."""
    nxt = get_smart_nse_calendar().next_trading_day(d)
    return datetime(nxt.year, nxt.month, nxt.day, d.hour, d.minute, d.second)


def target_start_dt(min_history_dt: Optional[datetime] = None) -> datetime:
    base = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(
        days=MAX_HISTORY_YEARS * 365
    )
    if min_history_dt is not None and min_history_dt > base:
        return min_history_dt
    return base


def today_end_dt() -> datetime:
    return datetime.now().replace(hour=23, minute=59, second=59, microsecond=0)


def count_trading_days(d1: datetime, d2: datetime) -> int:
    count, cur = 0, d1
    while cur < d2:
        if is_trading_day(cur):
            count += 1
        cur += timedelta(days=1)
    return count


def missing_tail_trading_days(
    latest: datetime, end_dt: datetime, now: Optional[datetime] = None
) -> int:
    """Eligible trading days after the last stored candle.

    The old tail rule tolerated 5 calendar days of lag, which silently
    swallowed real missing sessions (a Wednesday candle with a Saturday
    request end looked "complete"). Counting trading days keeps weekends and
    NSE holidays free of charge while never hiding a genuine missing session.
    Today only counts once the cash session has closed.
    """
    current = now or ist_now()
    start = latest.date() + timedelta(days=1)
    end_date = end_dt.date()
    if end_date >= current.date():
        close_hm = (MARKET_CLOSE_H, MARKET_CLOSE_M)
        specs = NSE_SPECIAL_SESSIONS.get(current.date().isoformat())
        if specs:
            try:
                close_hm = max(
                    (int(spec["end"].split(":")[0]), int(spec["end"].split(":")[1]))
                    for spec in specs
                )
            except Exception:
                close_hm = (MARKET_CLOSE_H, MARKET_CLOSE_M)
        if (current.hour, current.minute) < close_hm:
            end_date = current.date() - timedelta(days=1)
    if start > end_date:
        return 0
    return count_trading_days(
        datetime.combine(start, datetime.min.time()),
        datetime.combine(end_date + timedelta(days=1), datetime.min.time()),
    )


def dt_str(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


# =============================================================================
#  TIMESTAMP NORMALISATION
# =============================================================================


def normalise_ts_str(raw: str) -> str:
    s = raw[:19]
    s = s.replace("T", " ")
    if len(s) == 19:
        s = s[:17] + "00"
    return s


def normalise_ts_dt(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:00")


def parse_dt(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    cleaned = normalise_ts_str(s)
    try:
        return datetime.strptime(cleaned, "%Y-%m-%d %H:%M:%S")
    except Exception:
        return None


def db_path(symbol: str, interval: str) -> str:
    from data.candle_store import normalize_store_symbol, validate_base_write_interval

    validate_base_write_interval(interval)
    safe = normalize_store_symbol(symbol)
    return os.path.join(DATA_FOLDER, f"{safe}.db")


# =============================================================================
#  DOWNLOAD STATE  —  DERIVED ONLY, NEVER STORED
# =============================================================================


class DLState(Enum):
    """
    Download-only states. Derived from candle DB scan every run.
    Reflects exact closed-slot coverage for the requested historical range.
    """

    NOT_STARTED = 1  # No .db file or file is empty
    PARTIAL_DOWNLOAD = 2  # Requested range or head/tail coverage missing
    DOWNLOAD_COMPLETE = 3  # Full historical range present


@dataclass
class SymbolInfo:
    symbol: str
    interval: str
    state: DLState
    earliest: Optional[datetime]
    latest: Optional[datetime]
    row_count: int
    trading_days: int
    missing_head: bool = False
    missing_tail: bool = False
    coverage_pct: float = 0.0
    listing_start_verified: bool = False  # True when LISTING_START boundary confirmed
    missing_ranges: Tuple[Tuple[datetime, datetime], ...] = ()
    expected_slots: int = 0
    present_valid_slots: int = 0
    invalid_rows: int = 0
    special_session_uncertain: Tuple[str, ...] = ()


# =============================================================================
#  ENGINE LOCK
# =============================================================================


class EngineLock:
    def __init__(self, path: Optional[str] = None):
        self._path = path if path is not None else LOCK_FILE
        self._pid = os.getpid()

    def try_acquire(self) -> bool:
        existing = self._read()
        if existing:
            other_pid = existing.get("pid", 0)
            other_host = existing.get("hostname", "")
            hb_str = existing.get("heartbeat", "")

            if other_pid == self._pid and other_host == platform.node():
                self._write()
                return True

            try:
                hb_dt = datetime.fromisoformat(hb_str)
                age_sec = (datetime.now() - hb_dt).total_seconds()
            except Exception:
                age_sec = LOCK_STALE_SECONDS + 1

            pid_alive = False
            if other_host == platform.node():
                pid_alive = _pid_alive(other_pid)

            if not pid_alive or age_sec > LOCK_STALE_SECONDS:
                log.warning(f"[Lock] Stale lock (pid={other_pid}, age={age_sec:.0f}s). Clearing.")
                self._clear()
            else:
                log.error(f"[Lock] Engine already running (pid={other_pid}). Exiting.")
                return False

        self._write()
        log.info(f"[Lock] Acquired (pid={self._pid})")
        return True

    def release(self):
        self._clear()
        log.info("[Lock] Released.")

    def heartbeat(self):
        try:
            existing = self._read() or {}
            existing["heartbeat"] = datetime.now().isoformat()
            with open(self._path, "w") as f:
                for k, v in existing.items():
                    f.write(f"{k}={v}\n")
        except Exception:
            pass

    def _write(self):
        os.makedirs(os.path.dirname(self._path), exist_ok=True)
        now = datetime.now().isoformat()
        with open(self._path, "w") as f:
            f.write(f"pid={self._pid}\n")
            f.write(f"hostname={platform.node()}\n")
            f.write(f"started={now}\n")
            f.write(f"heartbeat={now}\n")

    def _read(self) -> Optional[Dict[str, str]]:
        if not os.path.isfile(self._path):
            return None
        try:
            data = {}
            with open(self._path) as f:
                for line in f:
                    line = line.strip()
                    if "=" in line:
                        k, v = line.split("=", 1)
                        data[k.strip()] = v.strip()
            return data if data else None
        except Exception:
            return None

    def _clear(self):
        try:
            os.remove(self._path)
        except FileNotFoundError:
            pass
        except Exception:
            pass


def _pid_alive(pid: int) -> bool:
    try:
        if platform.system() == "Windows":
            import ctypes

            h = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
            if h:
                ctypes.windll.kernel32.CloseHandle(h)
                return True
            return False
        else:
            os.kill(pid, 0)
            return True
    except (OSError, ProcessLookupError):
        return False


# =============================================================================
#  CANDLE DATABASE
# =============================================================================

_OHLCV_DDL = """
CREATE TABLE IF NOT EXISTS ohlcv (
    candle_time  TEXT PRIMARY KEY,
    open         REAL    NOT NULL,
    high         REAL    NOT NULL,
    low          REAL    NOT NULL,
    close        REAL    NOT NULL,
    volume       INTEGER NOT NULL
);
"""
_OHLCV_IDX = "CREATE INDEX IF NOT EXISTS idx_ct ON ohlcv (candle_time);"

_NON_TRADING_DDL = """
CREATE TABLE IF NOT EXISTS non_trading (
    date_str       TEXT    NOT NULL,
    interval       TEXT    NOT NULL,
    confirmed_at   TEXT    NOT NULL,
    reason         TEXT    NOT NULL DEFAULT 'API_CONFIRMED_NO_DATA',
    before_count   INTEGER,
    expected_count INTEGER,
    PRIMARY KEY (date_str, interval)
);
"""

_HISTORY_BOUNDARIES_DDL = """
CREATE TABLE IF NOT EXISTS history_boundaries (
    boundary_type TEXT PRIMARY KEY,
    boundary_date TEXT NOT NULL,
    verified      INTEGER NOT NULL DEFAULT 1,
    verified_at   TEXT NOT NULL
);
"""


class CandleDB:
    """
    Owns one symbol's .db file.
    Historical Download Engine only uses: connect, upsert, earliest, latest,
    count, trading_day_count, remove_duplicates, remove_corruption,
    migrate_normalise_timestamps.
    """

    def __init__(self, path: str):
        self._path = path
        self._conn: Optional[sqlite3.Connection] = None

    def connect(self):
        os.makedirs(os.path.dirname(self._path), exist_ok=True)
        self._conn = sqlite3.connect(self._path)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.row_factory = sqlite3.Row
        self._conn.execute(_OHLCV_DDL)
        self._conn.execute(_OHLCV_IDX)
        self._conn.execute(_NON_TRADING_DDL)
        self._conn.execute(_HISTORY_BOUNDARIES_DDL)
        self._migrate_non_trading_schema()
        self._conn.commit()

    def _migrate_non_trading_schema(self):
        cols = {row[1] for row in self._conn.execute("PRAGMA table_info(non_trading)").fetchall()}
        if "interval" not in cols:
            try:
                self._conn.execute(
                    "ALTER TABLE non_trading ADD COLUMN interval TEXT NOT NULL DEFAULT ''"
                )
                self._conn.execute(
                    "ALTER TABLE non_trading ADD COLUMN reason TEXT NOT NULL "
                    "DEFAULT 'API_CONFIRMED_NO_DATA'"
                )
                self._conn.execute("""
                    CREATE TABLE IF NOT EXISTS non_trading_v9 (
                        date_str       TEXT    NOT NULL,
                        interval       TEXT    NOT NULL DEFAULT '',
                        confirmed_at   TEXT    NOT NULL,
                        reason         TEXT    NOT NULL DEFAULT 'API_CONFIRMED_NO_DATA',
                        before_count   INTEGER,
                        expected_count INTEGER,
                        PRIMARY KEY (date_str, interval)
                    )
                """)
                self._conn.execute("""
                    INSERT OR IGNORE INTO non_trading_v9
                        (date_str, interval, confirmed_at, reason)
                    SELECT date_str, '', confirmed_at, 'API_CONFIRMED_NO_DATA'
                    FROM non_trading
                """)
                self._conn.execute("DROP TABLE IF EXISTS non_trading")
                self._conn.execute("ALTER TABLE non_trading_v9 RENAME TO non_trading")
                self._conn.commit()
                return
            except Exception as exc:
                log.warning(f"[CandleDB] non_trading V9 migration: {exc}")
            cols = {
                row[1] for row in self._conn.execute("PRAGMA table_info(non_trading)").fetchall()
            }
        for col, ddl in [
            ("before_count", "ALTER TABLE non_trading ADD COLUMN before_count   INTEGER"),
            ("expected_count", "ALTER TABLE non_trading ADD COLUMN expected_count INTEGER"),
        ]:
            if col not in cols:
                try:
                    self._conn.execute(ddl)
                    self._conn.commit()
                except Exception as exc:
                    log.warning(f"[CandleDB] V9.1 migration '{col}': {exc}")

    # ── History Boundary helpers ───────────────────────────────────────────────

    def get_boundary(self, boundary_type: str) -> Optional[Dict]:
        """Return {'boundary_date': str, 'verified': int, 'verified_at': str} or None."""
        r = self._conn.execute(
            "SELECT boundary_date, verified, verified_at "
            "FROM history_boundaries WHERE boundary_type = ?",
            (boundary_type,),
        ).fetchone()
        if r is None:
            return None
        return {"boundary_date": r[0], "verified": r[1], "verified_at": r[2]}

    def set_boundary(self, boundary_type: str, boundary_date: str, verified: int = 1):
        """Upsert a history boundary record."""
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self._conn.execute(
            "INSERT OR REPLACE INTO history_boundaries "
            "(boundary_type, boundary_date, verified, verified_at) "
            "VALUES (?, ?, ?, ?)",
            (boundary_type, boundary_date, verified, now_str),
        )
        self._conn.commit()
        log.info(
            f"[CandleDB] Boundary written: type={boundary_type!r} "
            f"date={boundary_date!r} verified={verified}"
        )

    def close(self):
        if self._conn:
            self._conn.close()
            self._conn = None

    def earliest(self) -> Optional[datetime]:
        r = self._conn.execute(
            "SELECT candle_time FROM ohlcv ORDER BY candle_time ASC LIMIT 1"
        ).fetchone()
        return parse_dt(r[0]) if r and r[0] else None

    def latest(self) -> Optional[datetime]:
        r = self._conn.execute(
            "SELECT candle_time FROM ohlcv ORDER BY candle_time DESC LIMIT 1"
        ).fetchone()
        return parse_dt(r[0]) if r and r[0] else None

    def boundary_day_slots(self, day_iso: str) -> Set[str]:
        """Indexed lookup of stored ``HH:MM:SS`` stamps for one boundary day only (<=25 rows)."""
        rows = self._conn.execute(
            "SELECT candle_time FROM ohlcv WHERE candle_time >= ? AND candle_time <= ?",
            (f"{day_iso} 00:00:00", f"{day_iso} 23:59:59"),
        ).fetchall()
        out: Set[str] = set()
        for (raw,) in rows:
            s = str(raw or "").strip()
            if len(s) >= 19:
                out.add(s[11:19])
        return out

    def count(self) -> int:
        return self._conn.execute("SELECT COUNT(*) FROM ohlcv").fetchone()[0]

    def trading_day_count(self) -> int:
        r = self._conn.execute("SELECT COUNT(DISTINCT DATE(candle_time)) FROM ohlcv").fetchone()
        return r[0] if r and r[0] else 0

    def corruption_count(self) -> int:
        try:
            return self._conn.execute(
                "SELECT COUNT(*) FROM ohlcv "
                "WHERE open IS NULL OR high IS NULL OR low IS NULL "
                "    OR close IS NULL OR volume IS NULL"
            ).fetchone()[0]
        except Exception:
            return 0

    def _build_ohlcv_rows(self, candles: list) -> list[tuple[str, float, float, float, float, int]]:
        # Shared exclusion policy: a broker may still answer for an excluded
        # session; those rows are dropped BEFORE the SQLite commit.
        candles, excluded_count = filter_excluded_candles(candles)
        if excluded_count:
            log.info(f"[Policy] Skipped {excluded_count} candle(s) from excluded session(s).")
        rows: list[tuple[str, float, float, float, float, int]] = []
        _SQLITE_INT_MAX = (1 << 63) - 1
        for c in candles:
            try:
                if isinstance(c["date"], datetime):
                    ts = normalise_ts_dt(c["date"])
                else:
                    ts = normalise_ts_str(str(c["date"]))
                if parse_dt(ts) is None:
                    raise ValueError(f"invalid timestamp: {c['date']!r}")
                raw_o, raw_h, raw_l, raw_c, raw_v = (
                    c["open"],
                    c["high"],
                    c["low"],
                    c["close"],
                    c["volume"],
                )
                if (
                    isinstance(raw_o, bool)
                    or isinstance(raw_h, bool)
                    or isinstance(raw_l, bool)
                    or isinstance(raw_c, bool)
                    or isinstance(raw_v, bool)
                ):
                    raise ValueError("boolean values are not valid OHLCV")
                o, h, lo, cl = float(raw_o), float(raw_h), float(raw_l), float(raw_c)
                if not (
                    math.isfinite(o)
                    and math.isfinite(h)
                    and math.isfinite(lo)
                    and math.isfinite(cl)
                ):
                    raise ValueError("non-finite OHLC")
                if o <= 0 or h <= 0 or lo <= 0 or cl <= 0:
                    raise ValueError("non-positive OHLC")
                if h < lo or h < o or h < cl or lo > o or lo > cl:
                    raise ValueError(f"inconsistent OHLC envelope: o={o} h={h} l={lo} c={cl}")
                vol_num = float(raw_v)
                if not math.isfinite(vol_num) or vol_num < 0 or vol_num != int(vol_num):
                    raise ValueError(f"invalid volume: {raw_v!r}")
                vol = int(vol_num)
                # SQLite INTEGER is signed 64-bit; cap overflow above max signed int.
                if vol > _SQLITE_INT_MAX:
                    vol = _SQLITE_INT_MAX
                rows.append((ts, o, h, lo, cl, vol))
            except Exception as e:
                log.warning(f"Bad candle skipped: {e}")
        return rows

    def upsert(self, candles: list) -> int:
        return self.commit_chunk(candles)

    def commit_chunk(
        self,
        candles: list,
        *,
        checkpoint_type: str = "",
        checkpoint_value: str = "",
        should_abort: Optional[Callable[[], bool]] = None,
    ) -> int:
        """Atomically insert deduplicated 15m candles and optional chunk checkpoint."""
        from data.candle_store import (
            inspect_store_interval,
            invalidate_store_interval_cache,
            store_write_lock,
            validate_15m_timestamps,
            validate_base_write_interval,
        )

        if checkpoint_type and checkpoint_type.startswith("CHECKPOINT_"):
            validate_base_write_interval(checkpoint_type[len("CHECKPOINT_") :])
        rows = self._build_ohlcv_rows(candles) if candles else []
        if not rows and not checkpoint_type:
            return 0
        if rows:
            dts = [dt for r in rows if (dt := parse_dt(r[0])) is not None]
            if len(dts) != len(rows):
                raise ValueError("Unparseable timestamp in candle batch")
            ts_err = validate_15m_timestamps(dts)
            if ts_err is not None:
                raise ValueError(f"Write blocked: {ts_err}")
        conn = self._conn
        assert conn is not None
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        lock_dir = os.path.dirname(os.path.abspath(self._path)) or DATA_FOLDER
        with store_write_lock(
            lock_dir,
            owner="candle_db.commit_chunk",
            timeout_s=10.0,
            should_abort=should_abort,
        ):
            if os.path.isfile(self._path):
                report = inspect_store_interval(self._path)
                if not report.writable:
                    raise ValueError(
                        f"Write blocked for {os.path.basename(self._path)}: {report.reason}"
                    )
            with conn:
                inserted = 0
                if rows:
                    before = conn.total_changes
                    conn.executemany(
                        "INSERT OR IGNORE INTO ohlcv "
                        "(candle_time,open,high,low,close,volume) VALUES (?,?,?,?,?,?)",
                        rows,
                    )
                    inserted = conn.total_changes - before
                if checkpoint_type:
                    # verified=0 distinguishes a chunk checkpoint from LISTING_START (verified=1).
                    conn.execute(
                        "INSERT OR REPLACE INTO history_boundaries "
                        "(boundary_type, boundary_date, verified, verified_at) "
                        "VALUES (?, ?, 0, ?)",
                        (checkpoint_type, checkpoint_value, now_str),
                    )
                elif inserted > 0:
                    conn.execute(
                        "INSERT OR IGNORE INTO history_boundaries "
                        "(boundary_type, boundary_date, verified, verified_at) "
                        "VALUES (?, ?, 0, ?)",
                        ("CHECKPOINT_15m", "base_15m", now_str),
                    )
        if inserted > 0 or checkpoint_type:
            invalidate_store_interval_cache(self._path)
        return inserted

    def remove_duplicates(self) -> int:
        before = self.count()
        self._conn.execute("""
            DELETE FROM ohlcv WHERE rowid NOT IN (
                SELECT MIN(rowid) FROM ohlcv GROUP BY candle_time
            )
        """)
        self._conn.commit()
        return before - self.count()

    def remove_corruption(self) -> int:
        n = self._conn.execute(
            "SELECT COUNT(*) FROM ohlcv "
            "WHERE open IS NULL OR high IS NULL OR low IS NULL "
            "    OR close IS NULL OR volume IS NULL"
        ).fetchone()[0]
        if n:
            self._conn.execute(
                "DELETE FROM ohlcv "
                "WHERE open IS NULL OR high IS NULL OR low IS NULL "
                "    OR close IS NULL OR volume IS NULL"
            )
            self._conn.commit()
        return n

    def migrate_normalise_timestamps(self) -> int:
        bad_rows = self._conn.execute(
            "SELECT candle_time FROM ohlcv "
            "WHERE substr(candle_time, 18, 2) != '00' "
            "   OR instr(candle_time, 'T') > 0"
        ).fetchall()
        if not bad_rows:
            return 0
        updates: List[Tuple[str, str]] = []
        for (raw_ts,) in bad_rows:
            try:
                normalised = normalise_ts_str(raw_ts)
                if normalised != raw_ts:
                    updates.append((normalised, raw_ts))
            except Exception as exc:
                log.warning(f"[Migration] Cannot normalise {raw_ts!r}: {exc}")
        if not updates:
            return 0
        try:
            self._conn.execute("BEGIN")
            replaced = 0
            for normalised, raw_ts in updates:
                row = self._conn.execute(
                    "SELECT open, high, low, close, volume FROM ohlcv WHERE candle_time = ?",
                    (raw_ts,),
                ).fetchone()
                if row is None:
                    continue
                self._conn.execute(
                    "INSERT OR IGNORE INTO ohlcv "
                    "(candle_time, open, high, low, close, volume) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (normalised, row["open"], row["high"], row["low"], row["close"], row["volume"]),
                )
                self._conn.execute("DELETE FROM ohlcv WHERE candle_time = ?", (raw_ts,))
                replaced += 1
            self._conn.execute("COMMIT")
        except Exception as exc:
            self._conn.execute("ROLLBACK")
            log.error(f"[Migration] Rolled back: {exc}")
            return 0
        if replaced:
            log.info(f"[Migration] Normalised {replaced} candle_time row(s).")
        return replaced


# =============================================================================
#  DATABASE SCANNER  —  DOWNLOAD STATE ONLY
# =============================================================================


def _next_eligible_15m_after(
    latest: datetime,
    req_end: datetime,
    now_naive: datetime,
) -> Optional[datetime]:
    """Return the first eligible closed 15m slot strictly after ``latest`` up to ``req_end``.

    Uses the shared Smart NSE Calendar and user exclusion policy. Handles weekends,
    holidays, Muhurat/Budget/DR special sessions, verified interruptions, and partial
    final sessions without arbitrary day tolerances.
    """
    from data.candle_store import expected_closed_15m_slots_for_day

    end_day = min(req_end.date(), now_naive.date())
    cur_day = latest.date()
    latest_str = latest.strftime("%Y-%m-%d %H:%M:00")
    cal = get_smart_nse_calendar()
    one_day = timedelta(days=1)
    first = True
    while cur_day <= end_day:
        if not first and (is_excluded(cur_day) or cal.is_confirmed_closed(cur_day)):
            cur_day += one_day
            continue
        slots, _special = expected_closed_15m_slots_for_day(
            cur_day,
            end_dt=req_end,
            now_ist=now_naive,
        )
        for s in slots:
            if s > latest_str:
                return parse_dt(s)
        first = False
        cur_day += one_day
    return None


def _has_eligible_slot_before(
    req_start: datetime,
    earliest: datetime,
    now_naive: datetime,
) -> bool:
    """True when at least one eligible closed 15m slot exists in ``[req_start, earliest)``."""
    from data.candle_store import expected_closed_15m_slots_for_day

    end_dt = min(earliest - timedelta(minutes=1), now_naive)
    if end_dt < req_start:
        return False
    cal = get_smart_nse_calendar()
    earliest_day = earliest.date()
    # Check strictly earlier calendar days first (fast path — skips confirmed closed days).
    prev_end = earliest_day - timedelta(days=1)
    if prev_end >= req_start.date() and cal.range_has_possible_trading_session(
        req_start.date(),
        min(prev_end, now_naive.date()),
        excluded_dates=EXCLUDED_SESSIONS,
    ):
        return True
    # Same calendar day as earliest: only missing if an eligible slot starts strictly before earliest.
    if earliest_day >= req_start.date() and earliest_day <= now_naive.date():
        if not is_excluded(earliest_day) and not cal.is_confirmed_closed(earliest_day):
            slots, _sp = expected_closed_15m_slots_for_day(
                earliest_day,
                start_dt=req_start,
                end_dt=end_dt,
                now_ist=now_naive,
            )
            earliest_stamp = earliest.strftime("%Y-%m-%d %H:%M:00")
            if any(s < earliest_stamp for s in slots):
                return True
    return False


def _scan_one_fast_boundary(
    symbol: str,
    interval: str,
    path: str,
    target: datetime,
    today_end: datetime,
    now_naive: datetime,
) -> SymbolInfo:
    """Fast O(log N) boundary-only DB check (Cases A-F; ignores old internal gaps)."""
    from data.candle_store import expected_closed_15m_slots_for_day

    if not os.path.isfile(path):
        cal = get_smart_nse_calendar()
        has_work = cal.range_has_possible_trading_session(
            target, min(today_end, now_naive), excluded_dates=EXCLUDED_SESSIONS
        )
        return SymbolInfo(
            symbol=symbol,
            interval=interval,
            state=DLState.NOT_STARTED if has_work else DLState.DOWNLOAD_COMPLETE,
            earliest=None,
            latest=None,
            row_count=0,
            trading_days=0,
            coverage_pct=0.0 if has_work else 100.0,
            missing_ranges=((target, today_end),) if has_work else (),
        )

    cdb = CandleDB(path)
    cdb.connect()
    try:
        earliest = cdb.earliest()
        latest = cdb.latest()
        listing_boundary = cdb.get_boundary("LISTING_START")
        latest_day_slots = (
            cdb.boundary_day_slots(latest.strftime("%Y-%m-%d")) if latest is not None else set()
        )
    finally:
        cdb.close()

    # Case A: Empty database.
    if earliest is None or latest is None:
        cal = get_smart_nse_calendar()
        has_work = cal.range_has_possible_trading_session(
            target, min(today_end, now_naive), excluded_dates=EXCLUDED_SESSIONS
        )
        return SymbolInfo(
            symbol=symbol,
            interval=interval,
            state=DLState.NOT_STARTED if has_work else DLState.DOWNLOAD_COMPLETE,
            earliest=None,
            latest=None,
            row_count=0,
            trading_days=0,
            coverage_pct=0.0 if has_work else 100.0,
            missing_ranges=((target, today_end),) if has_work else (),
        )

    # Check LISTING_START boundary (PK lookup only).
    listing_start_verified = False
    if listing_boundary and listing_boundary.get("verified") == 1:
        try:
            b_dt = datetime.strptime(str(listing_boundary["boundary_date"]), "%Y-%m-%d").date()
            if b_dt <= earliest.date():
                listing_start_verified = True
        except ValueError:
            listing_start_verified = False

    # Case C: Missing historical beginning (no arbitrary 5-day tolerance).
    missing_ranges: List[Tuple[datetime, datetime]] = []
    missing_head = False
    if not listing_start_verified and _has_eligible_slot_before(target, earliest, now_naive):
        head_to = min(today_end, earliest - timedelta(minutes=1))
        if target <= head_to:
            missing_head = True
            missing_ranges.append((target, head_to))

    # Case D: Missing latest data (even 1 single eligible candle after latest).
    missing_tail = False
    cal = get_smart_nse_calendar()
    tail_probe_from: Optional[datetime] = latest
    if not cal.is_review_day(latest.date()) and latest.date() <= min(
        today_end.date(), now_naive.date()
    ):
        day_expected, _sp = expected_closed_15m_slots_for_day(
            latest.date(),
            start_dt=target,
            end_dt=today_end,
            now_ist=now_naive,
        )
        latest_stamp = latest.strftime("%Y-%m-%d %H:%M:00")
        first_missing_on_boundary = next(
            (s for s in day_expected if s > latest_stamp and s[11:] not in latest_day_slots),
            None,
        )
        if first_missing_on_boundary is not None:
            m_dt = parse_dt(first_missing_on_boundary)
            if m_dt is not None:
                missing_tail = True
                missing_ranges.append((max(target, m_dt), today_end))
                tail_probe_from = None
    if tail_probe_from is not None:
        next_slot = _next_eligible_15m_after(tail_probe_from, today_end, now_naive)
        if next_slot is not None and next_slot <= today_end:
            missing_tail = True
            missing_ranges.append((max(target, next_slot), today_end))

    # Case B: Requested boundaries complete (Case F: old internal gaps intentionally ignored!).
    is_complete = not missing_head and not missing_tail
    return SymbolInfo(
        symbol=symbol,
        interval=interval,
        state=DLState.DOWNLOAD_COMPLETE if is_complete else DLState.PARTIAL_DOWNLOAD,
        earliest=earliest,
        latest=latest,
        row_count=1,
        trading_days=0,
        missing_head=missing_head,
        missing_tail=missing_tail,
        coverage_pct=100.0 if is_complete else 0.0,
        listing_start_verified=listing_start_verified,
        missing_ranges=tuple(missing_ranges),
    )


class DatabaseScanner:
    """
    Derives DLState exclusively from candle DB boundaries.
    Normal downloads NEVER run internal historical gap detection or repair.
    """

    def __init__(self):
        self._logged_listing_starts: Set[str] = set()

    def scan(
        self,
        symbols: List[Dict],
        min_history_fn: Optional[Callable[[str], Optional[datetime]]] = None,
        *,
        start_dt: Optional[datetime] = None,
        end_dt: Optional[datetime] = None,
        should_abort: Optional[Callable[[], bool]] = None,
        internal_audit: bool = False,
    ) -> List[SymbolInfo]:
        infos: List[SymbolInfo] = []
        for sym in symbols:
            if should_abort is not None and should_abort():
                break
            min_dt = min_history_fn(sym["interval"]) if min_history_fn else None
            info = self._scan_one(
                sym["trading_symbol"],
                sym["interval"],
                min_history_dt=min_dt,
                requested_start=start_dt,
                requested_end=end_dt,
                should_abort=should_abort,
                internal_audit=internal_audit,
            )
            infos.append(info)
        return infos

    def _scan_one(
        self,
        symbol: str,
        interval: str,
        min_history_dt: Optional[datetime] = None,
        *,
        requested_start: Optional[datetime] = None,
        requested_end: Optional[datetime] = None,
        should_abort: Optional[Callable[[], bool]] = None,
        internal_audit: bool = False,
    ) -> SymbolInfo:
        path = db_path(symbol, interval)
        target = requested_start if requested_start is not None else target_start_dt(min_history_dt)
        today_end = requested_end if requested_end is not None else today_end_dt()
        now_naive = ist_now().replace(tzinfo=None)

        # Normal download workflow: fast indexed boundary-only check (no internal gap scan!).
        if not internal_audit:
            return _scan_one_fast_boundary(symbol, interval, path, target, today_end, now_naive)

        # Isolated diagnostic full-range audit (only when explicitly requested by caller).
        from data.candle_store import inspect_range_coverage

        if not os.path.isfile(path):
            cov = inspect_range_coverage(
                path,
                target,
                today_end,
                now_ist=now_naive,
                should_abort=should_abort,
            )
            is_complete = not cov.missing_ranges
            return SymbolInfo(
                symbol=symbol,
                interval=interval,
                state=DLState.DOWNLOAD_COMPLETE if is_complete else DLState.NOT_STARTED,
                earliest=None,
                latest=None,
                row_count=0,
                trading_days=0,
                coverage_pct=100.0 if is_complete else 0.0,
                listing_start_verified=cov.listing_start_verified,
                missing_ranges=cov.missing_ranges,
                expected_slots=cov.expected_slots,
                present_valid_slots=cov.present_valid_slots,
                invalid_rows=cov.invalid_rows,
                special_session_uncertain=cov.special_session_uncertain,
            )

        cdb = CandleDB(path)
        cdb.connect()
        earliest = cdb.earliest()
        latest = cdb.latest()
        row_count = cdb.count()
        trading_days = cdb.trading_day_count()
        cdb.close()

        cov = inspect_range_coverage(
            path,
            target,
            today_end,
            now_ist=now_naive,
            should_abort=should_abort,
        )
        cov_pct = (
            min(100.0, round(cov.present_valid_slots / cov.expected_slots * 100.0, 2))
            if cov.expected_slots > 0
            else 100.0
        )
        has_gaps = bool(cov.missing_ranges)
        if earliest is None or latest is None or row_count == 0:
            state = DLState.DOWNLOAD_COMPLETE if not has_gaps else DLState.NOT_STARTED
            missing_head = False
            missing_tail = False
        else:
            state = DLState.PARTIAL_DOWNLOAD if has_gaps else DLState.DOWNLOAD_COMPLETE
            missing_head = (
                any(r_to < earliest for _r_from, r_to in cov.missing_ranges)
                and not cov.listing_start_verified
            )
            missing_tail = any(r_from > latest for r_from, _r_to in cov.missing_ranges)
        return SymbolInfo(
            symbol=symbol,
            interval=interval,
            state=state,
            earliest=earliest if row_count > 0 else None,
            latest=latest if row_count > 0 else None,
            row_count=row_count,
            trading_days=trading_days if row_count > 0 else 0,
            missing_head=missing_head,
            missing_tail=missing_tail,
            coverage_pct=cov_pct,
            listing_start_verified=cov.listing_start_verified,
            missing_ranges=cov.missing_ranges,
            expected_slots=cov.expected_slots,
            present_valid_slots=cov.present_valid_slots,
            invalid_rows=cov.invalid_rows,
            special_session_uncertain=cov.special_session_uncertain,
        )


# =============================================================================
#  IN-MEMORY DOWNLOAD QUEUE
# =============================================================================


@dataclass
class DownloadJob:
    symbol: str
    interval: str
    from_dt: datetime
    to_dt: datetime
    reason: str
    broker_clipped: bool = False
    broker_bounds_verified: bool = False

    @property
    def key(self) -> str:
        return f"{self.symbol}|{self.interval}"


class DownloadQueue:
    """
    Pure in-memory queue. Never touches disk.
    Rebuilt from DB scan on every startup — losing it costs nothing.

    Historical Remaining Coverage Rule:
        Target Start = authoritative user requested start (or MAX_HISTORY_YEARS fallback)
        If earliest DB candle is later than target → head gap exists.
        Only missing ranges within proven broker capability are queued — already downloaded data
        is NEVER re-fetched and older unsupported ranges are recorded as unavailable.
    """

    def __init__(self):
        self._jobs: List[DownloadJob] = []
        self._unavailable_ranges: List[Tuple[str, str, datetime, datetime, str]] = []

    @property
    def unavailable_ranges(self) -> List[Tuple[str, str, datetime, datetime, str]]:
        return list(self._unavailable_ranges)

    def build_from_scan(
        self,
        infos: List[SymbolInfo],
        token_map: Dict[str, int],
        min_history_fn: Optional[Callable[[str], Optional[datetime]]] = None,
        exclude_pairs: Optional[Set[Tuple[str, str]]] = None,
        *,
        start_dt: Optional[datetime] = None,
        end_dt: Optional[datetime] = None,
        broker_bounds_fn: Optional[
            Callable[[str], Tuple[Optional[datetime], Optional[datetime]]]
        ] = None,
        force_full: bool = False,
        should_abort: Optional[Callable[[], bool]] = None,
    ):
        self._jobs = []
        self._unavailable_ranges = []
        default_end = end_dt if end_dt is not None else today_end_dt()
        excluded = exclude_pairs or set()

        # Priority: PARTIAL first, then NOT_STARTED, skip DOWNLOAD_COMPLETE
        priority_map = {
            DLState.PARTIAL_DOWNLOAD: 1,
            DLState.NOT_STARTED: 2,
            DLState.DOWNLOAD_COMPLETE: 3,
        }
        sorted_infos = sorted(infos, key=lambda si: priority_map.get(si.state, 9))

        from data.candle_store import validate_base_write_interval

        for si in sorted_infos:
            if should_abort is not None and should_abort():
                return
            validate_base_write_interval(si.interval)
            if not force_full and si.state == DLState.DOWNLOAD_COMPLETE:
                # Nothing to download — skip entirely
                continue

            if (si.symbol, si.interval) in excluded:
                continue

            if token_map.get(si.symbol) is None:
                log.warning(f"[Queue] {si.symbol} not in NSE instrument map — skip.")
                continue

            target = (
                start_dt
                if start_dt is not None
                else target_start_dt(min_history_fn(si.interval) if min_history_fn else None)
            )
            b_from, b_to = broker_bounds_fn(si.interval) if broker_bounds_fn else (None, None)

            def _enqueue_clipped(
                gap_from: datetime,
                gap_to: datetime,
                reason: str,
                _sym: str = si.symbol,
                _iv: str = si.interval,
                _bf: Optional[datetime] = b_from,
                _bt: Optional[datetime] = b_to,
            ) -> None:
                if gap_from > gap_to:
                    return
                clipped = False
                if _bf is not None and gap_from < _bf:
                    u_end = min(gap_to, _bf - timedelta(seconds=1))
                    if gap_from <= u_end:
                        self._unavailable_ranges.append(
                            (_sym, _iv, gap_from, u_end, "unavailable_from_broker")
                        )
                    clipped = True
                if _bt is not None and gap_to > _bt:
                    u_start = max(gap_from, _bt + timedelta(seconds=1))
                    if u_start <= gap_to:
                        self._unavailable_ranges.append(
                            (_sym, _iv, u_start, gap_to, "beyond_broker_end")
                        )
                dl_from = max(gap_from, _bf) if _bf is not None else gap_from
                dl_to = min(gap_to, _bt) if _bt is not None else gap_to
                if dl_from <= dl_to:
                    # Zero broker candle requests for ranges containing only confirmed
                    # holidays, closed weekends (without special sessions), and exclusions.
                    # UNKNOWN future dates are never skipped as holidays.
                    cal = get_smart_nse_calendar()
                    if not cal.range_has_possible_trading_session(
                        dl_from, dl_to, excluded_dates=EXCLUDED_SESSIONS
                    ):
                        log.info(
                            "[Queue] Skipping closed-only range %s %s -> %s (0 broker requests).",
                            _sym,
                            dl_from.strftime("%Y-%m-%d"),
                            dl_to.strftime("%Y-%m-%d"),
                        )
                        return
                    self._jobs.append(
                        DownloadJob(
                            symbol=_sym,
                            interval=_iv,
                            from_dt=dl_from,
                            to_dt=dl_to,
                            reason=reason,
                            broker_clipped=clipped,
                            broker_bounds_verified=bool(_bf is not None and not clipped),
                        )
                    )

            def _enqueue_range(gap_from: datetime, gap_to: datetime, reason: str) -> None:
                # Shared exclusion policy: never request an excluded session,
                # even when it sits in the middle of the requested range.
                for seg_from, seg_to in clip_excluded(gap_from, gap_to):
                    _enqueue_clipped(seg_from, seg_to, reason)

            def _coalesced_missing() -> List[Tuple[datetime, datetime]]:
                merged: List[Tuple[datetime, datetime]] = []
                for r_from, r_to in si.missing_ranges:
                    b_from = max(r_from, target)
                    b_to = min(r_to, default_end)
                    if b_from > b_to:
                        continue
                    if merged and b_from.date() <= merged[-1][1].date():
                        merged[-1] = (merged[-1][0], max(merged[-1][1], b_to))
                    else:
                        merged.append((b_from, b_to))
                return merged

            if force_full:
                _enqueue_range(target, default_end, "FULL_HISTORY: backfill and verify range")
            elif si.state == DLState.NOT_STARTED:
                if si.missing_ranges:
                    for b_from, b_to in _coalesced_missing():
                        _enqueue_range(b_from, b_to, "NOT_STARTED: full history")
                else:
                    _enqueue_range(target, default_end, "NOT_STARTED: full history")

            elif si.state == DLState.PARTIAL_DOWNLOAD:
                if si.missing_ranges:
                    for b_from, b_to in _coalesced_missing():
                        if si.earliest is not None and b_to < si.earliest:
                            if si.listing_start_verified:
                                continue
                            reason = "PARTIAL: missing head coverage"
                        elif si.latest is not None and b_from > si.latest:
                            reason = "PARTIAL: missing tail coverage"
                        else:
                            reason = "PARTIAL: missing range coverage"
                        _enqueue_range(b_from, b_to, reason)
                else:
                    # Head gap: target_start → earliest DB candle
                    # Skip entirely when LISTING_START boundary already verified.
                    if si.missing_head and not si.listing_start_verified:
                        if si.earliest:
                            head_to = min(default_end, si.earliest - timedelta(minutes=1))
                            _enqueue_range(target, head_to, "PARTIAL: missing head coverage")
                        else:
                            _enqueue_range(
                                target, default_end, "PARTIAL: missing head (no earliest)"
                            )

                    # Tail gap: max(target, latest DB candle) → target_end
                    if si.missing_tail:
                        if si.latest:
                            tail_from = max(target, si.latest + timedelta(minutes=1))
                            _enqueue_range(tail_from, default_end, "PARTIAL: missing tail coverage")
                        else:
                            _enqueue_range(target, default_end, "PARTIAL: missing tail (no latest)")

        log.info(
            f"[DownloadQueue] Built {len(self._jobs)} job(s) from scan "
            f"(unavailable={len(self._unavailable_ranges)})."
        )

    def symbols_in_order(self) -> List[Tuple[str, str]]:
        seen: List[Tuple[str, str]] = []
        for job in self._jobs:
            pair = (job.symbol, job.interval)
            if pair not in seen:
                seen.append(pair)
        return seen

    def jobs_for(self, symbol: str, interval: str) -> List[DownloadJob]:
        return [j for j in self._jobs if j.symbol == symbol and j.interval == interval]

    def total(self) -> int:
        return len(self._jobs)


# =============================================================================
#  FETCH ENGINE
# =============================================================================


class FetchEngine:
    ABORT_INFLIGHT_TIMEOUT_S = 0.15
    REQUEST_TIMEOUT_S = 35.0
    MAX_LOCAL_COOLDOWN_WAITS = MAX_LOCAL_COOLDOWN_WAITS
    MAX_TOTAL_COOLDOWN_WAIT_S = MAX_TOTAL_COOLDOWN_WAIT_S

    def __init__(
        self,
        kite: KiteConnect,
        should_abort: Optional[Callable[[], bool]] = None,
        event_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
        abort_ctrl: Optional[AbortController] = None,
    ):
        self._kite = kite
        self._consec_429 = 0
        self._should_abort = should_abort or (lambda: False)
        self._event_cb = event_cb
        self._abort_ctrl = abort_ctrl
        self.request_count: int = 0
        self.local_rejection_count: int = 0
        self.wait_event_count: int = 0
        self.total_wait_s: float = 0.0
        self.last_failure_reason: str = ""
        self.last_failure_message: str = ""
        self.last_failure_http_status: Optional[int] = None

    def _governor(self) -> Any:
        return getattr(self._kite, "governor", None)

    def _governor_wait_info(self) -> tuple[float, float, str, str]:
        """Query the single authoritative APIGovernor deadline, if available."""
        gov = self._governor()
        fn = getattr(gov, "data_wait_info", None) if gov is not None else None
        if not callable(fn):
            return 0.0, 0.0, "", ""
        try:
            raw: Any = fn()
            if not isinstance(raw, (tuple, list)) or len(raw) != 4:
                return 0.0, 0.0, "", ""
            wait_s, deadline, reason, source = raw
            return (
                float(wait_s or 0.0),
                float(deadline or 0.0),
                str(reason or ""),
                str(source or ""),
            )
        except Exception:
            return 0.0, 0.0, "", ""

    def _wait_for_deadline(
        self,
        wait_s: float,
        *,
        deadline_epoch: float,
        symbol: str,
        chunk_num: int,
        reason: str,
        error_source: str,
        error_category: str,
        retry_after_source: str,
        network_attempt: int,
        request_dispatched: bool,
        base_message: str,
    ) -> tuple[bool, float]:
        """Wait once on monotonic time until ``wait_s`` elapses, interruptibly."""
        safe_wait = max(0.0, float(wait_s))
        target_epoch = deadline_epoch if deadline_epoch > 0.0 else (time.time() + safe_wait)
        retry_at_str = datetime.fromtimestamp(target_epoch, tz=IST).strftime("%H:%M:%S IST")
        self.wait_event_count += 1
        self.total_wait_s += safe_wait
        log.warning(
            "[FetchWait] symbol=%s chunk=%d category=%s source=%s dispatched=%s "
            "retry_after_source=%s wait=%.2fs next_eligible=%s network_attempt=%d",
            symbol or "?",
            chunk_num,
            error_category,
            error_source,
            request_dispatched,
            retry_after_source or "unknown",
            safe_wait,
            retry_at_str,
            network_attempt,
        )
        init_sec = max(1, int(math.ceil(safe_wait))) if safe_wait > 0.0 else 0
        self._emit(
            {
                "type": "waiting_retry",
                "symbol": symbol,
                "reason": reason,
                "error_source": error_source,
                "error_category": error_category,
                "retry_after_source": retry_after_source,
                "chunk": chunk_num,
                "retry_after_s": round(safe_wait, 2),
                "countdown_s": init_sec if safe_wait > 0.0 else None,
                "cooldown_until": target_epoch,
                "retry_at": retry_at_str,
                "request_dispatched": request_dispatched,
                "network_attempt": network_attempt,
                "message": base_message,
            }
        )
        if safe_wait <= 0.0:
            return True, 0.0

        def _tick(sec_left: float) -> None:
            self._emit(
                {
                    "type": "waiting_retry",
                    "symbol": symbol,
                    "reason": reason,
                    "error_source": error_source,
                    "error_category": error_category,
                    "retry_after_source": retry_after_source,
                    "chunk": chunk_num,
                    "retry_after_s": round(safe_wait, 2),
                    "countdown_s": int(sec_left),
                    "cooldown_until": target_epoch,
                    "retry_at": retry_at_str,
                    "request_dispatched": request_dispatched,
                    "network_attempt": network_attempt,
                    "message": f"{base_message} ({int(sec_left)}s)",
                }
            )

        started_mono = time.monotonic()
        completed = _sleep_interruptible(safe_wait, self._should_abort, on_tick=_tick)
        return completed, max(0.0, time.monotonic() - started_mono)

    def _emit(self, event: Dict[str, Any]) -> None:
        if self._event_cb is not None:
            try:
                self._event_cb(event)
            except Exception:
                pass

    def _call_with_abort(
        self, token: int, from_dt: datetime, to_dt: datetime, interval: str
    ) -> Any:
        """Run one broker history request with bounded wait and instant cancel unwind."""
        done = threading.Event()
        box: Dict[str, Any] = {}
        ctrl = self._abort_ctrl

        def _worker() -> None:
            try:
                if ctrl is not None:
                    with ctrl.bind():
                        box["data"] = self._kite.historical_data(
                            instrument_token=token,
                            from_date=from_dt,
                            to_date=to_dt,
                            interval=interval,
                            continuous=False,
                            oi=False,
                        )
                else:
                    box["data"] = self._kite.historical_data(
                        instrument_token=token,
                        from_date=from_dt,
                        to_date=to_dt,
                        interval=interval,
                        continuous=False,
                        oi=False,
                    )
            except BaseException as exc:
                box["exc"] = exc
            finally:
                done.set()

        t = threading.Thread(target=_worker, name="hist-dl-broker-call", daemon=True)
        t.start()
        started = time.monotonic()
        abort_seen_at: Optional[float] = None
        while not done.wait(0.02):
            now = time.monotonic()
            if self._should_abort():
                if abort_seen_at is None:
                    abort_seen_at = now
                elif (now - abort_seen_at) >= self.ABORT_INFLIGHT_TIMEOUT_S:
                    return _ABORTED
            if (now - started) >= self.REQUEST_TIMEOUT_S:
                raise TimeoutError(
                    f"Broker historical request timed out after {int(self.REQUEST_TIMEOUT_S)}s"
                )
        if self._should_abort() and abort_seen_at is not None:
            return _ABORTED
        if "exc" in box:
            if isinstance(box["exc"], InterruptedError) or self._should_abort():
                return _ABORTED
            raise box["exc"]
        return box.get("data") or []

    def fetch(
        self,
        token: int,
        interval: str,
        from_dt: datetime,
        to_dt: datetime,
        chunk_num: int = 0,
        *,
        symbol: str = "",
    ):
        attempt = 1
        local_waits = 0
        waited_this_fetch = 0.0
        sym_label = str(symbol or "").strip().upper()
        while attempt <= MAX_RETRIES:
            if self._should_abort():
                self.last_failure_reason = "aborted"
                self.last_failure_message = "Cancelled by user"
                self.last_failure_http_status = None
                return _ABORTED

            # Single authoritative pre-dispatch eligibility check (never stacks sleeps).
            gov_wait, gov_dl, gov_reason, gov_src = self._governor_wait_info()
            if gov_wait > 0.0:
                if (
                    local_waits >= self.MAX_LOCAL_COOLDOWN_WAITS
                    or (waited_this_fetch + gov_wait) > self.MAX_TOTAL_COOLDOWN_WAIT_S
                ):
                    self.last_failure_reason = gov_reason or "local_cooldown"
                    self.last_failure_message = (
                        f"API cooldown wait exceeded bound ({waited_this_fetch + gov_wait:.1f}s)"
                    )
                    self.last_failure_http_status = None
                    self._emit(
                        {
                            "type": "chunk_failed",
                            "symbol": sym_label,
                            "reason": self.last_failure_reason,
                            "chunk": chunk_num,
                            "message": self.last_failure_message,
                        }
                    )
                    return _FETCH_FAILED
                local_waits += 1
                self.local_rejection_count += 1
                ok_wait, slept_s = self._wait_for_deadline(
                    gov_wait,
                    deadline_epoch=gov_dl,
                    symbol=sym_label,
                    chunk_num=chunk_num,
                    reason=gov_reason or "local_cooldown",
                    error_source="local_governor",
                    error_category=gov_reason or "local_cooldown",
                    retry_after_source=gov_src or "governor_cooldown",
                    network_attempt=attempt,
                    request_dispatched=False,
                    base_message=f"Waiting for API ({gov_reason or 'local_cooldown'})",
                )
                waited_this_fetch += slept_s
                if not ok_wait:
                    self.last_failure_reason = "aborted"
                    self.last_failure_message = "Cancelled by user"
                    return _ABORTED
                # Recheck eligibility immediately before dispatching without burning attempt.
                continue

            if attempt > 1:
                self._emit(
                    {
                        "type": "chunk_retrying",
                        "symbol": sym_label,
                        "chunk": chunk_num,
                        "attempt": attempt,
                        "max_retries": MAX_RETRIES,
                    }
                )
            dispatched = False
            try:
                if not _throttle.wait(self._should_abort):
                    self.last_failure_reason = "aborted"
                    self.last_failure_message = "Cancelled by user"
                    self.last_failure_http_status = None
                    return _ABORTED
                if self._should_abort():
                    self.last_failure_reason = "aborted"
                    self.last_failure_message = "Cancelled by user"
                    self.last_failure_http_status = None
                    return _ABORTED
                self.request_count += 1
                dispatched = True
                data = self._call_with_abort(token, from_dt, to_dt, interval)
                if data is _ABORTED:
                    self.last_failure_reason = "aborted"
                    self.last_failure_message = "Cancelled by user"
                    self.last_failure_http_status = None
                    return _ABORTED
                rows_out = data or []
                if waited_this_fetch > 0.0:
                    log.info(
                        "[FetchRecovery] symbol=%s chunk=%d network_attempt=%d waited=%.2fs rows=%d",
                        sym_label or "?",
                        chunk_num,
                        attempt,
                        waited_this_fetch,
                        len(rows_out),
                    )
                self._consec_429 = 0
                self.last_failure_reason = ""
                self.last_failure_message = ""
                self.last_failure_http_status = None
                return rows_out

            except Exception as exc:
                if self._should_abort():
                    self.last_failure_reason = "aborted"
                    self.last_failure_message = "Cancelled by user"
                    self.last_failure_http_status = None
                    return _ABORTED
                msg = str(exc)
                lowered = msg.lower()
                status = getattr(exc, "http_status", None)
                err_type = str(getattr(exc, "error_type", "") or "").upper()
                err_source = str(getattr(exc, "error_source", "") or "").lower()
                err_category = str(getattr(exc, "error_category", "") or "").lower()
                ra_source = str(getattr(exc, "retry_after_source", "") or "")
                exc_dispatched = getattr(exc, "request_dispatched", None)
                if dispatched and exc_dispatched is False:
                    self.request_count = max(0, self.request_count - 1)
                self.last_failure_http_status = (
                    int(status) if isinstance(status, int) and exc_dispatched is not False else None
                )

                # Local governor cooldown / budget refusal: NOT a venue 429, does NOT burn
                # a network retry attempt or increment consecutive broker-error counters.
                if err_category in ("local_cooldown", "local_budget") or (
                    err_source == "local_governor" and err_category != "circuit_open"
                ):
                    self.local_rejection_count += 1
                    gov_w, gov_d, gov_r, gov_s = self._governor_wait_info()
                    exc_ra = getattr(exc, "retry_after_s", None)
                    exc_dl = getattr(exc, "cooldown_until", None)
                    cand_w = (
                        float(exc_ra) if isinstance(exc_ra, (int, float)) and exc_ra > 0 else 0.0
                    )
                    wait_s = (
                        max(gov_w, cand_w) if (gov_w > 0 or cand_w > 0) else float(RETRY_DELAY_S)
                    )
                    dl_epoch = max(
                        gov_d,
                        float(exc_dl) if isinstance(exc_dl, (int, float)) and exc_dl > 0 else 0.0,
                    )
                    wait_reason = err_category or gov_r or "local_cooldown"
                    if (
                        local_waits >= self.MAX_LOCAL_COOLDOWN_WAITS
                        or (waited_this_fetch + wait_s) > self.MAX_TOTAL_COOLDOWN_WAIT_S
                    ):
                        self.last_failure_reason = wait_reason
                        self.last_failure_message = msg
                        self._emit(
                            {
                                "type": "chunk_failed",
                                "symbol": sym_label,
                                "reason": wait_reason,
                                "chunk": chunk_num,
                                "message": msg,
                            }
                        )
                        return _FETCH_FAILED
                    local_waits += 1
                    ok_wait, slept_s = self._wait_for_deadline(
                        wait_s,
                        deadline_epoch=dl_epoch,
                        symbol=sym_label,
                        chunk_num=chunk_num,
                        reason=wait_reason,
                        error_source="local_governor",
                        error_category=wait_reason,
                        retry_after_source=ra_source or gov_s or "governor_cooldown",
                        network_attempt=attempt,
                        request_dispatched=False,
                        base_message=f"Waiting for API ({wait_reason})",
                    )
                    waited_this_fetch += slept_s
                    if not ok_wait:
                        self.last_failure_reason = "aborted"
                        self.last_failure_message = "Cancelled by user"
                        return _ABORTED
                    continue

                if status == 503 or err_category == "circuit_open" or "circuit open" in lowered:
                    self._consec_429 = 0
                    if attempt >= MAX_RETRIES:
                        self.last_failure_reason = "circuit_open"
                        self.last_failure_message = msg
                        log.error(
                            f"[Fetch] Circuit OPEN retries exhausted chunk={chunk_num}: {exc}"
                        )
                        self._emit(
                            {
                                "type": "chunk_failed",
                                "symbol": sym_label,
                                "reason": "circuit_open",
                                "chunk": chunk_num,
                                "message": msg,
                            }
                        )
                        return _FETCH_FAILED
                    retry_after_s = getattr(exc, "retry_after_s", None)
                    retry_at_epoch = getattr(exc, "retry_at", None)
                    gov_w, gov_d, _gov_r, _gov_s = self._governor_wait_info()
                    exc_w = (
                        max(0.5, float(retry_after_s) + 0.25)
                        if retry_after_s is not None
                        else float(RETRY_DELAY_S * attempt)
                    )
                    wait_s = max(gov_w, exc_w)
                    dl_epoch = max(
                        gov_d,
                        float(retry_at_epoch) + 0.25
                        if retry_at_epoch
                        else (time.time() + wait_s),
                    )
                    ok_wait, slept_s = self._wait_for_deadline(
                        wait_s,
                        deadline_epoch=dl_epoch,
                        symbol=sym_label,
                        chunk_num=chunk_num,
                        reason="circuit_open",
                        error_source="local_governor",
                        error_category="circuit_open",
                        retry_after_source=ra_source or "governor_circuit",
                        network_attempt=attempt,
                        request_dispatched=False,
                        base_message="Waiting to retry — venue circuit OPEN (request not sent)",
                    )
                    waited_this_fetch += slept_s
                    if not ok_wait:
                        self.last_failure_reason = "aborted"
                        self.last_failure_message = "Cancelled by user"
                        return _ABORTED
                    attempt += 1
                    continue
                if "conflicting ohlcv" in lowered:
                    self._consec_429 = 0
                    self.last_failure_reason = "conflicting_ohlcv"
                    self.last_failure_message = msg
                    log.error(
                        "[Fetch] Conflicting OHLCV across series transition sym=%s chunk=%d: %s",
                        sym_label or "?",
                        chunk_num,
                        exc,
                    )
                    self._emit(
                        {
                            "type": "chunk_failed",
                            "symbol": sym_label,
                            "reason": "conflicting_ohlcv",
                            "chunk": chunk_num,
                            "message": msg,
                        }
                    )
                    return _FETCH_FAILED
                if err_type == "UNSUPPORTED_SYMBOL" or any(
                    k in lowered
                    for k in (
                        "invalid symbol",
                        "unknown symbol",
                        "unsupported symbol",
                        "symbol not found",
                        "no matching symbol",
                        "invalid instrument token",
                    )
                ):
                    self._consec_429 = 0
                    self.last_failure_reason = "unsupported_symbol"
                    self.last_failure_message = msg
                    log.error(
                        "[Fetch] Unsupported symbol sym=%s chunk=%d: %s",
                        sym_label or "?",
                        chunk_num,
                        exc,
                    )
                    self._emit(
                        {
                            "type": "chunk_failed",
                            "symbol": sym_label,
                            "reason": "unsupported_symbol",
                            "chunk": chunk_num,
                            "message": msg,
                        }
                    )
                    return _FETCH_FAILED
                if err_type == "VALIDATION_ERROR":
                    self._consec_429 = 0
                    self.last_failure_reason = "validation_error"
                    self.last_failure_message = msg
                    raw_meta = str(getattr(exc, "raw_error", "") or "")
                    log.error(
                        f"[Fetch] Validation error chunk={chunk_num} status={status}: {exc}"
                        + (f" raw={raw_meta}" if raw_meta else "")
                    )
                    self._emit(
                        {
                            "type": "chunk_failed",
                            "symbol": sym_label,
                            "reason": "validation_error",
                            "chunk": chunk_num,
                            "message": msg,
                        }
                    )
                    return _FETCH_FAILED
                if (
                    err_type == "INVALID_DATE_RANGE"
                    or "invalid date" in lowered
                    or "invalid range" in lowered
                    or "date range" in lowered
                    or "range_from" in lowered
                    or "range_to" in lowered
                ):
                    self._consec_429 = 0
                    self.last_failure_reason = "invalid_date_range"
                    self.last_failure_message = msg
                    raw_meta = str(getattr(exc, "raw_error", "") or "")
                    log.error(
                        f"[Fetch] Invalid date range chunk={chunk_num} status={status}: {exc}"
                        + (f" raw={raw_meta}" if raw_meta else "")
                    )
                    self._emit(
                        {
                            "type": "chunk_failed",
                            "symbol": sym_label,
                            "reason": "invalid_date_range",
                            "chunk": chunk_num,
                            "message": msg,
                        }
                    )
                    return _FETCH_FAILED
                if (
                    status in (400, 422)
                    or "http 422" in lowered
                    or ("422" in lowered and "invalid" in lowered)
                ):
                    self._consec_429 = 0
                    self.last_failure_reason = "validation_error"
                    self.last_failure_message = msg
                    log.error(f"[Fetch] Validation error chunk={chunk_num} status={status}: {exc}")
                    self._emit(
                        {
                            "type": "chunk_failed",
                            "symbol": sym_label,
                            "reason": "validation_error",
                            "chunk": chunk_num,
                            "message": msg,
                        }
                    )
                    return _FETCH_FAILED
                if (
                    "TokenException" in msg
                    or status in (401, 403)
                    or "invalid broker token" in lowered
                    or "authentication failed" in lowered
                    or "session expired" in lowered
                    or "token expired" in lowered
                    or "unauthorized" in lowered
                    or "401" in msg
                    or "403" in msg
                ):
                    self.last_failure_reason = "token_expired"
                    self.last_failure_message = msg
                    log.error(f"[Fetch] Token expired chunk={chunk_num}: {exc}")
                    self._emit(
                        {
                            "type": "chunk_failed",
                            "symbol": sym_label,
                            "reason": "token_expired",
                            "chunk": chunk_num,
                            "message": msg,
                        }
                    )
                    return _TOKEN_EXPIRED
                if (
                    status == 429
                    or err_category == "rate_limit"
                    or "429" in msg
                    or "rate limit" in lowered
                    or "too many requests" in lowered
                ):
                    self._consec_429 += 1
                    if self._consec_429 >= MAX_CONSECUTIVE_429:
                        self.last_failure_reason = "rate_limited"
                        self.last_failure_message = f"{self._consec_429} consecutive 429 errors"
                        _print_box(
                            "⚠  RATE LIMIT — SYNC STOPPED",
                            f"{self._consec_429} consecutive 429 errors.",
                            "Wait a few minutes, then re-run.",
                        )
                        self._emit(
                            {
                                "type": "chunk_failed",
                                "symbol": sym_label,
                                "reason": "rate_limited",
                                "chunk": chunk_num,
                                "message": self.last_failure_message,
                            }
                        )
                        return _RATE_LIMITED
                    gov_w, gov_d, _gov_r, gov_s = self._governor_wait_info()
                    exc_ra = getattr(exc, "retry_after_s", None)
                    exc_dl = getattr(exc, "cooldown_until", None)
                    if gov_w > 0.0:
                        wait_s = gov_w
                        dl_epoch = gov_d
                        eff_src = ra_source or gov_s or "governor_cooldown"
                    elif isinstance(exc_ra, (int, float)) and exc_ra > 0:
                        wait_s = float(exc_ra)
                        dl_epoch = (
                            float(exc_dl)
                            if isinstance(exc_dl, (int, float)) and exc_dl > 0
                            else (time.time() + wait_s)
                        )
                        eff_src = ra_source or "broker_retry_after"
                    else:
                        wait_s = float(RETRY_DELAY_S * (2**attempt))
                        dl_epoch = time.time() + wait_s
                        eff_src = "engine_backoff_fallback"
                    ok_wait, slept_s = self._wait_for_deadline(
                        wait_s,
                        deadline_epoch=dl_epoch,
                        symbol=sym_label,
                        chunk_num=chunk_num,
                        reason="rate_limit",
                        error_source=err_source or "broker",
                        error_category="rate_limit",
                        retry_after_source=eff_src,
                        network_attempt=attempt,
                        request_dispatched=True,
                        base_message="Rate limited (429) — waiting for broker cooldown",
                    )
                    waited_this_fetch += slept_s
                    if not ok_wait:
                        self.last_failure_reason = "aborted"
                        self.last_failure_message = "Cancelled by user"
                        return _ABORTED
                    attempt += 1
                    continue
                self._consec_429 = 0
                is_timeout = (
                    isinstance(exc, TimeoutError)
                    or status in (408, 504)
                    or "timeout" in lowered
                    or "timed out" in lowered
                )
                fail_reason = "network_timeout" if is_timeout else "fetch_failed"
                wait = float(RETRY_DELAY_S * attempt)
                log.warning(
                    "[Fetch] symbol=%s attempt=%d: %s — retry in %.0fs",
                    sym_label or "?",
                    attempt,
                    exc,
                    wait,
                )
                if attempt < MAX_RETRIES:
                    ok_wait, slept_s = self._wait_for_deadline(
                        wait,
                        deadline_epoch=time.time() + wait,
                        symbol=sym_label,
                        chunk_num=chunk_num,
                        reason=fail_reason,
                        error_source=err_source or "broker",
                        error_category=fail_reason,
                        retry_after_source="engine_backoff_fallback",
                        network_attempt=attempt,
                        request_dispatched=True,
                        base_message=f"Retrying — {exc}",
                    )
                    waited_this_fetch += slept_s
                    if not ok_wait:
                        self.last_failure_reason = "aborted"
                        self.last_failure_message = "Cancelled by user"
                        return _ABORTED
                else:
                    self.last_failure_reason = fail_reason
                    self.last_failure_message = msg
                    log.error(f"[Fetch] All retries exhausted chunk={chunk_num}: {exc}")
                    self._emit(
                        {
                            "type": "chunk_failed",
                            "symbol": sym_label,
                            "reason": fail_reason,
                            "chunk": chunk_num,
                            "message": msg,
                        }
                    )
                    return _FETCH_FAILED
                attempt += 1
        self.last_failure_reason = "fetch_failed"
        self.last_failure_message = "Exhausted retries"
        return _FETCH_FAILED


# =============================================================================
#  FORWARD SWEEP  —  CHUNKED DOWNLOAD HELPER
# =============================================================================


def _extract_naive_ist_dt(raw_date: Any) -> Optional[datetime]:
    if isinstance(raw_date, datetime):
        dt = (
            raw_date.astimezone(IST).replace(tzinfo=None)
            if raw_date.tzinfo is not None
            else raw_date
        )
        return dt.replace(second=0, microsecond=0)
    text = str(raw_date or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(IST).replace(tzinfo=None)
        return parsed.replace(second=0, microsecond=0)
    except ValueError:
        return parse_dt(text)


def _filter_closed_eligible_candles(
    candles: list[Any],
    *,
    allowed_start: Optional[datetime] = None,
    allowed_end: Optional[datetime] = None,
    now_ist: Optional[datetime] = None,
    security_category: Optional[str] = None,
    provider: str = "FYERS",
) -> list[Any]:
    """Filter broker candles to closed, non-excluded, eligible 15m slots within bounds."""
    from data.candle_store import allowed_closed_15m_slots_for_day

    now_naive = (
        now_ist.astimezone(IST).replace(tzinfo=None)
        if now_ist is not None and now_ist.tzinfo is not None
        else (now_ist if now_ist is not None else ist_now().replace(tzinfo=None))
    )
    a_start = (
        allowed_start.astimezone(IST).replace(tzinfo=None)
        if allowed_start is not None and allowed_start.tzinfo is not None
        else allowed_start
    )
    a_end = (
        allowed_end.astimezone(IST).replace(tzinfo=None)
        if allowed_end is not None and allowed_end.tzinfo is not None
        else allowed_end
    )
    day_slots_cache: Dict[Any, Set[str]] = {}
    kept: list[Any] = []
    for candle in candles:
        if not isinstance(candle, dict):
            continue
        raw_d = candle.get("date")
        dt = _extract_naive_ist_dt(raw_d)
        if dt is None or is_excluded(dt):
            continue
        if a_start is not None and dt < a_start:
            continue
        if a_end is not None and dt > a_end:
            continue
        day = dt.date()
        slots = day_slots_cache.get(day)
        if slots is None:
            raw_slots = allowed_closed_15m_slots_for_day(
                day,
                now_ist=now_naive,
                security_category=security_category,
                provider=provider,
            )
            slots = set(raw_slots)
            day_slots_cache[day] = slots
        if dt.strftime("%Y-%m-%d %H:%M:00") not in slots:
            continue
        needs_norm = (isinstance(raw_d, datetime) and raw_d.tzinfo is not None) or (
            isinstance(raw_d, str) and ("+" in raw_d[10:] or raw_d.endswith("Z"))
        )
        if needs_norm:
            fixed = dict(candle)
            fixed["date"] = dt
            kept.append(fixed)
        else:
            kept.append(candle)
    return kept


def validate_incoming_continuity(
    candles: List[Dict[str, Any]],
    *,
    expected_start: Optional[datetime] = None,
    expected_end: Optional[datetime] = None,
    now_ist: Optional[datetime] = None,
    check_intra_batch_gaps: bool = True,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Optional[str]]:
    """Validate, deduplicate, sort, and split incoming candles at the first missing slot.

    Returns ``(continuous_prefix, held_back_tail, gap_timestamp_iso)``.
    """
    from data.candle_store import expected_closed_15m_slots_for_day

    if not candles:
        return [], [], None

    by_ts: Dict[datetime, Dict[str, Any]] = {}
    for c in candles:
        if not isinstance(c, dict):
            continue
        dt = _extract_naive_ist_dt(c.get("date"))
        if dt is None or dt.second != 0 or dt.minute % 15 != 0:
            continue
        try:
            o = float(c["open"])
            h = float(c["high"])
            lo = float(c["low"])
            cl = float(c["close"])
            v = float(c["volume"])
        except (KeyError, TypeError, ValueError):
            continue
        if not (
            math.isfinite(o)
            and math.isfinite(h)
            and math.isfinite(lo)
            and math.isfinite(cl)
            and math.isfinite(v)
        ):
            continue
        if lo <= 0 or h < max(o, cl) or lo > min(o, cl) or v < 0:
            continue
        norm = dict(c)
        norm["date"] = dt
        by_ts[dt] = norm

    if not by_ts:
        return [], [], None

    ordered_dts = sorted(by_ts.keys())
    ordered = [by_ts[dt] for dt in ordered_dts]

    if not check_intra_batch_gaps or len(ordered_dts) < 2:
        return ordered, [], None

    now_naive = (
        now_ist.astimezone(IST).replace(tzinfo=None)
        if now_ist is not None and now_ist.tzinfo is not None
        else (now_ist if now_ist is not None else ist_now().replace(tzinfo=None))
    )
    cal = get_smart_nse_calendar()
    day_slots_cache: Dict[Any, Tuple[str, ...]] = {}

    def _slots_for(day_obj: Any) -> Tuple[str, ...]:
        cached = day_slots_cache.get(day_obj)
        if cached is None:
            raw_slots, _sp = expected_closed_15m_slots_for_day(
                day_obj,
                start_dt=expected_start,
                end_dt=expected_end,
                now_ist=now_naive,
            )
            cached = raw_slots
            day_slots_cache[day_obj] = cached
        return cached

    for i in range(len(ordered_dts) - 1):
        cur_dt = ordered_dts[i]
        nxt_dt = ordered_dts[i + 1]
        if nxt_dt - cur_dt <= timedelta(minutes=15):
            continue
        cur_iso = cur_dt.strftime("%Y-%m-%d %H:%M:00")
        nxt_iso = nxt_dt.strftime("%Y-%m-%d %H:%M:00")
        d = cur_dt.date()
        end_d = nxt_dt.date()
        while d <= end_d:
            if not cal.is_review_day(d) and not is_excluded(d):
                for s in _slots_for(d):
                    if cur_iso < s < nxt_iso:
                        return ordered[: i + 1], ordered[i + 1 :], s
            d += timedelta(days=1)

    return ordered, [], None


def forward_sweep(
    fetcher: FetchEngine,
    candle_db: CandleDB,
    token: int,
    symbol: str,
    interval: str,
    sweep_start: datetime,
    sweep_end: datetime,
    is_head_sweep: bool = False,
    chunk_days: Optional[int] = None,
    should_abort: Optional[Callable[[], bool]] = None,
    on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
    reverse_chunks: Optional[bool] = None,
    allowed_start: Optional[datetime] = None,
    allowed_end: Optional[datetime] = None,
    filter_closed_eligible: bool = True,
) -> Tuple[bool, int, bool]:
    """
    Returns (ok, total_new_candles, all_chunks_zero).

    all_chunks_zero is True only when is_head_sweep=True and every chunk
    returned 0 new candles AND the earliest candle in DB did not change.
    The caller uses this to write the LISTING_START boundary.
    """
    eff_chunk_days = max(1, int(chunk_days or CHUNK_DAYS))
    # Build contiguous chunk windows; head/full sweeps run newest-to-oldest so
    # earliest DB candle moves backward without gaps and recent history commits
    # before hitting any older venue plan/listing boundary.
    chunks: List[Tuple[datetime, datetime]] = []
    _c = sweep_start
    while _c <= sweep_end:
        _e = min(_c + timedelta(days=eff_chunk_days), sweep_end)
        chunks.append((_c, _e))
        _c = _e + timedelta(minutes=1)
    if is_head_sweep if reverse_chunks is None else reverse_chunks:
        chunks.reverse()
    total_chunks = max(len(chunks), 1)

    # Record earliest before sweep (used for boundary verification)
    earliest_before: Optional[datetime] = None
    if is_head_sweep:
        earliest_before = candle_db.earliest()

    lbl = INTERVAL_LABEL.get(interval, interval)
    total_new = 0
    n = 0

    def _emit(payload: Dict[str, Any]) -> None:
        if on_event is not None:
            try:
                on_event(payload)
            except Exception:
                pass

    for idx, (chunk, end) in enumerate(chunks):
        if should_abort is not None and should_abort():
            return False, total_new, False
        n += 1
        req_from = chunk.strftime("%Y-%m-%d")
        req_to = end.strftime("%Y-%m-%d")
        _emit(
            {
                "type": "chunk_start",
                "symbol": symbol,
                "interval": lbl,
                "chunk": n,
                "total_chunks": total_chunks,
                "from_date": req_from,
                "to_date": req_to,
            }
        )
        result = (
            fetcher.fetch(token, interval, chunk, end, n, symbol=symbol)
            if isinstance(fetcher, FetchEngine)
            else fetcher.fetch(token, interval, chunk, end, n)
        )

        if (
            result is _TOKEN_EXPIRED
            or result is _RATE_LIMITED
            or result is _FETCH_FAILED
            or result is _ABORTED
        ):
            _emit(
                {
                    "type": "chunk_aborted",
                    "symbol": symbol,
                    "interval": lbl,
                    "chunk": n,
                    "total_chunks": total_chunks,
                    "from_date": req_from,
                    "to_date": req_to,
                    "reason": getattr(fetcher, "last_failure_reason", "failed"),
                    "message": getattr(fetcher, "last_failure_message", ""),
                    "broker_requests": getattr(fetcher, "request_count", 0),
                }
            )
            return False, total_new, False

        raw_candles = result or []
        filtered_candles = (
            _filter_closed_eligible_candles(
                raw_candles,
                allowed_start=allowed_start,
                allowed_end=allowed_end,
                now_ist=ist_now(),
            )
            if filter_closed_eligible and raw_candles
            else raw_candles
        )
        gap_ts: Optional[str] = None
        if filtered_candles:
            candles, held_back, gap_ts = validate_incoming_continuity(
                filtered_candles,
                expected_start=chunk,
                expected_end=end,
                now_ist=ist_now(),
                check_intra_batch_gaps=(not is_head_sweep),
            )
            if gap_ts is not None:
                for _retry_i in range(2):
                    if should_abort is not None and should_abort():
                        return False, total_new, False
                    retry_res = (
                        fetcher.fetch(token, interval, chunk, end, n, symbol=symbol)
                        if isinstance(fetcher, FetchEngine)
                        else fetcher.fetch(token, interval, chunk, end, n)
                    )
                    if retry_res in (_TOKEN_EXPIRED, _RATE_LIMITED, _FETCH_FAILED, _ABORTED):
                        break
                    r_filt = (
                        _filter_closed_eligible_candles(
                            retry_res or [],
                            allowed_start=allowed_start,
                            allowed_end=allowed_end,
                            now_ist=ist_now(),
                        )
                        if filter_closed_eligible and retry_res
                        else (retry_res or [])
                    )
                    candles, held_back, gap_ts = validate_incoming_continuity(
                        r_filt,
                        expected_start=chunk,
                        expected_end=end,
                        now_ist=ist_now(),
                        check_intra_batch_gaps=(not is_head_sweep),
                    )
                    if gap_ts is None:
                        break
        else:
            candles, held_back = [], []
        ckpt_value = f"{req_from}..{req_to}|rows={len(candles)}"
        _emit(
            {
                "type": "chunk_saving",
                "symbol": symbol,
                "interval": lbl,
                "chunk": n,
                "total_chunks": total_chunks,
                "from_date": req_from,
                "to_date": req_to,
                "rows": len(candles),
            }
        )
        try:
            if hasattr(candle_db, "commit_chunk"):
                try:
                    new = candle_db.commit_chunk(
                        candles,
                        checkpoint_type=f"CHECKPOINT_{lbl}",
                        checkpoint_value=ckpt_value,
                        should_abort=should_abort,
                    )
                except TypeError:
                    new = candle_db.commit_chunk(
                        candles,
                        checkpoint_type=f"CHECKPOINT_{lbl}",
                        checkpoint_value=ckpt_value,
                    )
            else:
                new = candle_db.upsert(candles) if candles else 0
        except Exception as exc:
            if should_abort is not None and should_abort():
                fetcher.last_failure_reason = "aborted"
                fetcher.last_failure_message = "Cancelled by user"
                return False, total_new, False
            err_msg = f"Database write failed: {exc}"
            fetcher.last_failure_reason = "db_write_error"
            fetcher.last_failure_message = err_msg
            fetcher.last_failure_http_status = None
            _emit(
                {
                    "type": "chunk_aborted",
                    "symbol": symbol,
                    "interval": lbl,
                    "chunk": n,
                    "total_chunks": total_chunks,
                    "from_date": req_from,
                    "to_date": req_to,
                    "reason": "db_write_error",
                    "message": err_msg,
                    "broker_requests": getattr(fetcher, "request_count", 0),
                }
            )
            return False, total_new, False
        if new:
            total_new += new
            log.info(f"  [{symbol}] chunk {n}: {chunk.date()}→{end.date()} +{new} rows")

        db_total = candle_db.count()
        e_now = candle_db.earliest()
        l_now = candle_db.latest()
        pct = n / total_chunks * 100
        _emit(
            {
                "type": "chunk_done",
                "symbol": symbol,
                "interval": lbl,
                "chunk": n,
                "total_chunks": total_chunks,
                "from_date": req_from,
                "to_date": req_to,
                "raw_rows": len(candles),
                "new_rows": new,
                "empty_response": len(raw_candles) == 0,
                "last_received_ts": (
                    candles[-1]["date"].strftime("%Y-%m-%d %H:%M:%S")
                    if candles and isinstance(candles[-1].get("date"), datetime)
                    else ""
                ),
                "db_total": db_total,
                "earliest": e_now.strftime("%Y-%m-%d %H:%M") if e_now else "",
                "latest": l_now.strftime("%Y-%m-%d %H:%M") if l_now else "",
                "pct": round(pct, 1),
                "broker_requests": getattr(fetcher, "request_count", 0),
                "checkpoint": ckpt_value,
            }
        )
        print(
            f"  {n:02d}/{total_chunks:02d} │ "
            f"{chunk.strftime('%Y-%m-%d')}→{end.strftime('%Y-%m-%d')} │ "
            f"+{new:<6} │ DB={db_total:,} │ {pct:.1f}%",
            flush=True,
        )

        if gap_ts is not None:
            gap_msg = (
                f"Incoming continuity gap for {symbol}: missing eligible candle {gap_ts}. "
                f"Committed continuous prefix ({new} rows); held back {len(held_back)} rows."
            )
            log.warning(f"[Sweep] {gap_msg}")
            fetcher.last_failure_reason = "incoming_continuity_gap"
            fetcher.last_failure_message = gap_msg
            fetcher.last_failure_http_status = None
            _emit(
                {
                    "type": "chunk_aborted",
                    "symbol": symbol,
                    "interval": lbl,
                    "chunk": n,
                    "total_chunks": total_chunks,
                    "from_date": req_from,
                    "to_date": req_to,
                    "reason": "incoming_continuity_gap",
                    "message": gap_msg,
                    "broker_requests": getattr(fetcher, "request_count", 0),
                }
            )
            return False, total_new, False

        if idx < len(chunks) - 1 and not _jitter_sleep(
            CHUNK_DELAY_MIN, CHUNK_DELAY_MAX, should_abort=should_abort
        ):
            return False, total_new, False

    # Determine whether the entire head sweep yielded nothing
    all_chunks_zero = False
    if is_head_sweep and total_new == 0:
        earliest_after = candle_db.earliest()
        # Earliest must still match the pre-sweep earliest (i.e. DB did not grow)
        if (
            earliest_before is not None
            and earliest_after is not None
            and earliest_after.date() == earliest_before.date()
        ):
            all_chunks_zero = True
            log.info(
                f"[Sweep] {symbol}/{interval}: head sweep returned 0 new candles. "
                f"Earliest unchanged at {earliest_before.date()}. "
                "Eligible for LISTING_START boundary."
            )

    return True, total_new, all_chunks_zero


# =============================================================================
#  INSTRUMENT RESOLVER
# =============================================================================


class InstrumentResolver:
    def __init__(self, kite: KiteConnect, abort_ctrl: Optional[AbortController] = None):
        self._kite = kite
        self._abort_ctrl = abort_ctrl
        self._map: Dict[str, int] = {}

    def fetch(self, should_abort: Optional[Callable[[], bool]] = None):
        if should_abort is not None and should_abort():
            return
        log.info("Fetching NSE instruments …")
        if not _throttle.wait(should_abort=should_abort):
            return
        done = threading.Event()
        box: Dict[str, Any] = {}
        ctrl = self._abort_ctrl

        def _worker() -> None:
            try:
                if ctrl is not None:
                    with ctrl.bind():
                        box["rows"] = list(self._kite.instruments("NSE"))
                else:
                    box["rows"] = list(self._kite.instruments("NSE"))
            except BaseException as exc:
                box["exc"] = exc
            finally:
                done.set()

        t = threading.Thread(target=_worker, name="hist-dl-instruments", daemon=True)
        t.start()
        abort_seen_at: Optional[float] = None
        while not done.wait(0.02):
            now = time.monotonic()
            if should_abort is not None and should_abort():
                if abort_seen_at is None:
                    abort_seen_at = now
                elif (now - abort_seen_at) >= 0.15:
                    log.info("Instrument resolution aborted by user.")
                    return
        if should_abort is not None and should_abort():
            log.info("Instrument resolution aborted by user.")
            return
        if "exc" in box:
            if isinstance(box["exc"], InterruptedError):
                log.info("Instrument resolution aborted by user.")
                return
            raise box["exc"]
        for inst in box.get("rows") or ():
            if should_abort is not None and should_abort():
                log.info("Instrument resolution aborted by user.")
                return
            sym = inst.get("tradingsymbol", "").strip().upper()
            tok = inst.get("instrument_token")
            if sym and tok:
                self._map[sym] = int(tok)
        log.info(f"Instrument map: {len(self._map)} symbols.")

    def map(self) -> Dict[str, int]:
        return dict(self._map)


# =============================================================================
#  SYMBOLS CSV LOADER
# =============================================================================


def load_symbols() -> List[Dict]:
    if not os.path.exists(SYMBOLS_CSV):
        log.error(f"symbols.csv not found: {SYMBOLS_CSV}")
        sys.exit(1)
    symbols: List[Dict] = []
    with open(SYMBOLS_CSV, newline="", encoding="utf-8") as f:
        for row in _csv.DictReader(f):
            row = {k.strip(): v.strip() for k, v in row.items()}
            ts = row.get("trading_symbol", "").strip()
            iv = row.get("interval", "minute").strip()
            if ts:
                symbols.append({"trading_symbol": ts, "interval": iv})
    if not symbols:
        log.error("symbols.csv is empty.")
        sys.exit(1)
    log.info(f"Loaded {len(symbols)} symbol(s).")
    return symbols


# =============================================================================
#  AUTH ENGINE  —  VAYREN CONNECTED-BROKER SEAM
# =============================================================================
#  The ORIGINAL file authenticated with its own Zerodha credentials via
#  Selenium auto-login. That is the ONLY behaviour changed in this integration:
#  the broker currently authenticated and CONNECTED in VAYREN's SYSTEM UI now
#  supplies the same two-call KiteConnect surface through a broker adapter.
#  Nothing below this seam (scan / queue / fetch retries / sweep / boundaries /
#  execution sequence) was modified.
#
#  No credentials from the original file were copied into the application.
#  The broker manager and its secure credential store are injected by app
#  composition; this module only holds the injected reference.

_broker_context: Optional[Tuple] = None


def configure_broker_context(broker_manager, data_dir: Optional[str] = None) -> None:
    """Inject VAYREN's authoritative broker manager (app composition owns wiring)."""
    global _broker_context
    _broker_context = (broker_manager, data_dir)


class AuthEngine:
    def __init__(self):
        self._kite: Optional[KiteConnect] = None

    def get_kite(self, symbols: Optional[List[str]] = None) -> KiteConnect:
        if self._kite:
            return self._kite
        return self._fresh_kite(symbols=symbols)

    def renew(self, symbols: Optional[List[str]] = None) -> KiteConnect:
        log.warning("[Auth] Connected-broker session refresh requested …")
        self._kite = None
        return self._fresh_kite(symbols=symbols)

    def _fresh_kite(self, symbols: Optional[List[str]] = None) -> KiteConnect:
        if _broker_context is None:
            raise RuntimeError(
                "No VAYREN broker context configured — historical download "
                "requires the broker CONNECTED in the SYSTEM UI."
            )
        from data.download_broker_adapter import build_selected_broker_shim

        broker_manager, data_dir = _broker_context
        kite = build_selected_broker_shim(broker_manager, data_dir, symbols=symbols)
        log.info("[Auth] ✅ Using broker CONNECTED in VAYREN SYSTEM UI.")
        self._kite = kite
        return kite


# =============================================================================
#  CONSOLE HELPERS
# =============================================================================


def _print_box(*lines: str):
    print(f"\n{'=' * W}")
    for line in lines:
        print(f"  {line}")
    print(f"{'=' * W}\n")


def _jitter_sleep(
    lo: float,
    hi: float,
    should_abort: Optional[Callable[[], bool]] = None,
) -> bool:
    return _sleep_interruptible(random.uniform(lo, hi), should_abort)


def _print_current_symbol_header(symbol: str, interval: str):
    lbl = INTERVAL_LABEL.get(interval, interval)
    print()
    print("═══════════════════════════════════════════════════════")
    print()
    print("CURRENT SYMBOL")
    print()
    print(f"  [{symbol}][{lbl}]")
    print()
    print("═══════════════════════════════════════════════════════")
    print()


def _print_download_status(infos: List[SymbolInfo]):
    total = len(infos)
    complete = sum(1 for si in infos if si.state == DLState.DOWNLOAD_COMPLETE)
    partial = sum(1 for si in infos if si.state == DLState.PARTIAL_DOWNLOAD)
    pending = sum(1 for si in infos if si.state == DLState.NOT_STARTED)
    total_c = sum(si.row_count for si in infos)
    target_td = MAX_HISTORY_YEARS * 252

    print()
    print("════════════════ HISTORICAL DOWNLOAD STATUS ════════════════")
    print()
    print(f"  TOTAL SYMBOLS        : {total}")
    print(f"  DOWNLOAD COMPLETE    : {complete}")
    print(f"  PARTIAL DOWNLOAD     : {partial}")
    print(f"  NOT STARTED          : {pending}")
    print()
    print(f"  TOTAL CANDLES STORED : {total_c:,}")
    print()
    print("═════════════════════════════════════════════════════════════")
    print()

    # Pending detail
    pending_list = [si for si in infos if si.state != DLState.DOWNLOAD_COMPLETE]
    if pending_list:
        print(f"  [PENDING DOWNLOAD] {len(pending_list)}/{total}")
        print()
        for si in sorted(pending_list, key=lambda x: x.symbol):
            lbl = INTERVAL_LABEL.get(si.interval, si.interval)
            td = si.trading_days
            miss = max(0, target_td - td)
            if si.listing_start_verified:
                head_s = "HEAD VERIFIED (LISTING START) "
            else:
                head_s = "HEAD_GAP " if si.missing_head else ""
            tail_s = "TAIL_GAP" if si.missing_tail else ""
            flags = (head_s + tail_s).strip() or "FULL_DOWNLOAD"
            print(f"  {si.symbol:<12} [{lbl}] │ TD={td}/{target_td} │ Missing={miss} TD │ {flags}")
        print()


def _print_live_download_summary(infos: List[SymbolInfo]):
    total = len(infos)
    complete = sum(1 for si in infos if si.state == DLState.DOWNLOAD_COMPLETE)
    partial = sum(1 for si in infos if si.state == DLState.PARTIAL_DOWNLOAD)
    pending = sum(1 for si in infos if si.state == DLState.NOT_STARTED)
    total_c = sum(si.row_count for si in infos)

    print()
    print("═══════════════════════════════════════════════════════")
    print()
    print("LIVE DOWNLOAD SUMMARY")
    print()
    print(f"  Download Complete    : {complete} / {total}")
    print(f"  Partial / Not Started: {partial + pending}")
    print()
    print(f"  Total Candles Stored : {total_c:,}")
    print()
    print("═══════════════════════════════════════════════════════")
    print()


# =============================================================================
#  DB HOUSEKEEPING
# =============================================================================


def cleanup_candle_dbs(
    infos: List[SymbolInfo],
    should_abort: Optional[Callable[[], bool]] = None,
):
    """
    Per-startup housekeeping:
      1. migrate_normalise_timestamps()
      2. remove_duplicates()
      3. remove_corruption()
    """
    from data.candle_store import detect_symbol_ambiguity, inspect_store_interval

    total_m = total_d = total_c = 0
    for si in infos:
        if should_abort is not None and should_abort():
            return
        if si.state == DLState.DOWNLOAD_COMPLETE:
            continue
        try:
            if detect_symbol_ambiguity(DATA_FOLDER, si.symbol) is not None:
                continue
            path = db_path(si.symbol, si.interval)
        except ValueError:
            continue
        if not os.path.isfile(path):
            continue
        if not inspect_store_interval(path).writable:
            continue
        cdb = CandleDB(path)
        cdb.connect()
        m = cdb.migrate_normalise_timestamps()
        d = cdb.remove_duplicates()
        c = cdb.remove_corruption()
        cdb.close()
        total_m += m
        total_d += d
        total_c += c
        if m:
            log.info(f"[Cleanup] {si.symbol}: normalised {m} timestamp(s).")
        if d:
            log.info(f"[Cleanup] {si.symbol}: removed {d} duplicates.")
        if c:
            log.info(f"[Cleanup] {si.symbol}: removed {c} corrupted rows.")
    parts = []
    if total_m:
        parts.append(f"{total_m} timestamp(s) normalised")
    if total_d:
        parts.append(f"{total_d} duplicate(s) removed")
    if total_c:
        parts.append(f"{total_c} corrupted row(s) removed")
    if parts:
        print(f"  Startup cleanup: {', '.join(parts)}.\n")


# =============================================================================
#  HISTORICAL DOWNLOAD ENGINE  —  MAIN ORCHESTRATOR
# =============================================================================


class HistoricalDownloadEngine:
    """
    MODE 1 — HISTORICAL DOWNLOAD ENGINE

    Execution Flow:
      START
        ↓ Scan Candle DBs
        ↓ Determine Historical Remaining Coverage
        ↓ Build Download Queue
        ↓ Download Missing History
        ↓ Update DB
        ↓ Move To Next Symbol
      END

    NEVER performs: audit, repair, verification, non-trading validation.
    """

    MAX_PASSES = 5

    def __init__(self):
        self._auth: AuthEngine = AuthEngine()
        self._lock: EngineLock = EngineLock()
        self._scanner: DatabaseScanner = DatabaseScanner()
        self._kite: Optional[KiteConnect] = None
        self._fetcher: Optional[FetchEngine] = None
        self._resolver: Optional[InstrumentResolver] = None
        self._abort = False
        self._paused = False
        self._abort_ctrl: AbortController = AbortController()
        self._force_full = False
        self._symbols_ref: List[Dict] = []
        self._event_cb: Optional[Callable[[Dict[str, Any]], None]] = None
        self._failed_pairs: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._last_failed_range: Dict[Tuple[str, str], Tuple[str, str]] = {}
        self._incomplete_pairs: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._stalled_pairs: Set[Tuple[str, str]] = set()
        self._hb_stop: threading.Event = threading.Event()
        self._requested_start_dt: Optional[datetime] = None
        self._requested_end_dt: Optional[datetime] = None
        self._broker_bounds_by_interval: Dict[
            str, Tuple[Optional[datetime], Optional[datetime]]
        ] = {}
        self._unavailable_pairs: List[Dict[str, Any]] = []

    def configure_range(
        self,
        *,
        start_dt: Optional[datetime] = None,
        end_dt: Optional[datetime] = None,
        broker_bounds_by_interval: Optional[
            Dict[str, Tuple[Optional[datetime], Optional[datetime]]]
        ] = None,
        force_full: bool = False,
    ) -> None:
        """Set authoritative user request dates, optional broker bounds, and mode."""
        self._requested_start_dt = start_dt
        self._requested_end_dt = end_dt
        self._broker_bounds_by_interval = dict(broker_bounds_by_interval or {})
        self._force_full = bool(force_full)

    def request_pause(self) -> None:
        """Pause the download cleanly after committing any finished chunk."""
        self._paused = True
        self._abort = True

    def trigger_abort(self) -> None:
        """Immediately abort active fetches/sockets and unwind without waiting."""
        self._abort = True
        self._abort_ctrl.abort()

    def is_paused(self) -> bool:
        """Return True if interruption was triggered by a cooperative Pause."""
        return self._paused

    def _broker_bounds_for(self, interval: str) -> Tuple[Optional[datetime], Optional[datetime]]:
        lbl = INTERVAL_LABEL.get(interval, interval)
        for key in (interval, lbl):
            if key in self._broker_bounds_by_interval:
                return self._broker_bounds_by_interval[key]
        return None, None

    def set_event_callback(self, callback: Optional[Callable[[Dict[str, Any]], None]]) -> None:
        """Register structured progress callback for service/UI consumers."""
        self._event_cb = callback

    def _emit_event(self, payload: Dict[str, Any]) -> None:
        if payload.get("type") == "chunk_aborted":
            sym = str(payload.get("symbol") or "").strip().upper()
            lbl = str(payload.get("interval") or "").strip()
            from_d = str(payload.get("from_date") or "")
            to_d = str(payload.get("to_date") or "")
            if sym and (from_d or to_d):
                self._last_failed_range[(sym, lbl)] = (from_d, to_d)
        if self._event_cb is not None:
            try:
                self._event_cb(payload)
            except Exception:
                pass

    def _chunk_days_for(self, interval: str) -> int:
        fn = getattr(self._kite, "chunk_days_for", None)
        if callable(fn):
            try:
                val = int(fn(interval))
                if val > 0:
                    return val
            except Exception:
                pass
        return CHUNK_DAYS

    def _min_history_for(self, interval: str) -> Optional[datetime]:
        fn = getattr(self._kite, "min_history_date", None)
        if callable(fn):
            try:
                return cast(Optional[datetime], fn(interval))
            except Exception:
                pass
        return None

    def run(self):
        from data.candle_store import StoreWriteLockBusyError, store_write_lock

        os.makedirs(DATA_FOLDER, exist_ok=True)

        if not self._lock.try_acquire():
            raise RuntimeError(
                "Download engine lock is busy (another download worker is already active)"
            )

        self._hb_stop.clear()
        self._start_heartbeat()
        try:
            with store_write_lock(
                DATA_FOLDER,
                owner="desktop-downloader",
                timeout_s=10.0,
                respect_engine_lock=False,
            ):
                self._run_inner()
        except StoreWriteLockBusyError as exc:
            log.error("[Lock] %s", exc)
            self._emit_event({"type": "error", "message": str(exc)})
        finally:
            self._hb_stop.set()
            self._lock.release()

    def _run_inner(self):
        with self._abort_ctrl.bind():
            self._run_inner_bound()

    def _run_inner_bound(self):
        # Lazy daily catch-up check against official NSE calendar (max once per IST day,
        # non-blocking daemon thread, never calls broker candle APIs or blocks startup).
        if (
            os.environ.get("VAYREN_DISABLE_CALENDAR_AUTO_UPDATE") != "1"
            and "PYTEST_CURRENT_TEST" not in os.environ
        ):
            try:
                get_smart_nse_calendar().maybe_check_for_update_async()
            except Exception:
                pass
        if is_market_open():
            now = ist_now()
            _print_box(
                "⚠  MARKET IS OPEN — HISTORICAL DOWNLOAD DISABLED",
                f"Current IST : {now.strftime('%Y-%m-%d %H:%M:%S %Z')}",
                f"Re-run after {MARKET_CLOSE_H:02d}:{MARKET_CLOSE_M:02d} IST.",
            )
            self._emit_event(
                {
                    "type": "market_open",
                    "message": (
                        f"Market is open ({now.strftime('%H:%M:%S IST')}) — "
                        f"historical download blocked until {MARKET_CLOSE_H:02d}:{MARKET_CLOSE_M:02d} IST."
                    ),
                }
            )
            try:
                _syms = load_symbols()
                _infos = self._scanner.scan(_syms)
                _print_download_status(_infos)
            except Exception:
                pass
            return

        _print_box(
            "AFML HISTORICAL DOWNLOAD ENGINE  —  MODE 1",
            ist_now().strftime("%Y-%m-%d %H:%M:%S %Z"),
            "Purpose  : Download historical OHLCV data only",
            "Recovery : State derived from candle DBs — no progress files",
            f"History  : {MAX_HISTORY_YEARS} years back from today",
            "Policy   : Closed 15m slots within requested range",
        )
        symbols = load_symbols()
        self._symbols_ref = symbols
        if self._abort:
            return
        self._emit_event(
            {
                "type": "phase",
                "phase": "CHECKING LOCAL DATA",
                "message": f"Checking local candle DB for {len(symbols)} symbol(s)…",
            }
        )
        infos = self._scanner.scan(
            symbols,
            min_history_fn=self._min_history_for,
            start_dt=self._requested_start_dt,
            end_dt=self._requested_end_dt,
            should_abort=lambda: self._abort,
        )
        if self._abort:
            return
        # Normal download workflow does NOT delete, rewrite, or normalize
        # existing historical rows across unaffected databases.

        TARGET_TRADING_DAYS = MAX_HISTORY_YEARS * 252

        print()
        print("═" * 100)
        print()
        print("LOCAL DATABASES")
        print()
        print("─" * 100)
        print()

        db_count = 0
        total_candles = 0

        for si in infos:
            if si.row_count <= 0:
                continue

            db_count += 1
            total_candles += si.row_count

            pct = min(100.0, (si.trading_days / TARGET_TRADING_DAYS) * 100)

            bar_width = 25
            filled = int((pct / 100.0) * bar_width)

            bar = "█" * filled + "░" * (bar_width - filled)

            print(
                f"{si.symbol:<12} "
                f"{si.trading_days:>5} trading days   "
                f"{si.row_count:>12,} candles   "
                f"{bar}"
            )

        print()
        print("─" * 100)
        print()

        print(f"Total Databases : {db_count}")
        print(f"Total Candles   : {total_candles:,}")

        print()
        print("═" * 100)
        print()

        # Emit already-covered symbols cleanly so status tables reflect pre-verified state.
        if not self._force_full:
            for si in infos:
                if si.state == DLState.DOWNLOAD_COMPLETE:
                    self._emit_event(
                        {
                            "type": "symbol_done",
                            "broker": "",
                            "symbol": si.symbol,
                            "interval": INTERVAL_LABEL.get(si.interval, si.interval),
                            "new_rows": 0,
                            "db_total": si.row_count,
                            "trading_days": si.trading_days,
                            "earliest": si.earliest.strftime("%Y-%m-%d %H:%M")
                            if si.earliest
                            else "",
                            "latest": si.latest.strftime("%Y-%m-%d %H:%M") if si.latest else "",
                            "already_complete": True,
                        }
                    )

        # DB-first guarantee: if all selected symbols are already covered in local
        # SQLite stores (and not in Full History mode), skip broker auth and fetch.
        initial_remaining = (
            list(infos)
            if self._force_full
            else [si for si in infos if si.state != DLState.DOWNLOAD_COMPLETE]
        )
        if not initial_remaining:
            print()
            print("  ✔  All symbols DOWNLOAD_COMPLETE (covered in local DB — 0 broker requests).")
            print()
            log.info("[HistDL] All symbols DOWNLOAD_COMPLETE (local DB covered).")
            self._emit_event({"type": "complete", "message": "Download complete"})
            return

        if self._abort:
            if self._paused:
                self._emit_event({"type": "run_paused", "message": "Download paused cleanly"})
            return

        # Pre-check against already-configured broker bounds: if no downloadable job exists
        # inside supported bounds while older missing data is unavailable, stop cleanly with
        # zero broker requests and preserve local DB untouched.
        if self._broker_bounds_by_interval:
            preview_queue = DownloadQueue()
            preview_tokens = {si.symbol: idx + 1 for idx, si in enumerate(infos) if si.symbol}
            preview_queue.build_from_scan(
                infos,
                preview_tokens,
                min_history_fn=self._min_history_for,
                start_dt=self._requested_start_dt,
                end_dt=self._requested_end_dt,
                broker_bounds_fn=self._broker_bounds_for,
                force_full=self._force_full,
            )
            if preview_queue.total() == 0 and preview_queue.unavailable_ranges:
                unavail_payload = [
                    {
                        "symbol": s,
                        "interval": INTERVAL_LABEL.get(iv, iv),
                        "from_date": u_from.strftime("%Y-%m-%d"),
                        "to_date": u_to.strftime("%Y-%m-%d"),
                        "reason": reason,
                    }
                    for s, iv, u_from, u_to, reason in preview_queue.unavailable_ranges
                ]
                self._unavailable_pairs = unavail_payload
                self._emit_event(
                    {
                        "type": "run_incomplete",
                        "partial_broker_limit": True,
                        "failed": [],
                        "unavailable": unavail_payload,
                        "message": "No downloadable range available from broker. Local data is unchanged.",
                        "broker_requests": 0,
                    }
                )
                return

        requested_syms = [si.symbol for si in initial_remaining if si.symbol]

        print("  Authenticating …", end="", flush=True)
        self._kite = self._auth.get_kite(symbols=requested_syms)
        broker_id = str(getattr(self._kite, "broker_id", "") or "").upper()
        self._emit_event({"type": "broker_ready", "broker": broker_id})
        print(" ✓")

        # Resolve per-interval capability dynamically only when needed (skip preliminary
        # probe for strictly recent tail updates where the real candle request suffices).
        cap_fn = getattr(self._kite, "history_capability", None)
        if callable(cap_fn):
            now_ist_probe = ist_now().replace(tzinfo=None)
            probe_cutoff_date = now_ist_probe.date() - timedelta(days=RECENT_PROBE_SKIP_DAYS)
            intervals_to_probe: list[str] = []
            for iv in sorted({si.interval for si in initial_remaining if si.interval}):
                lbl = INTERVAL_LABEL.get(iv, iv)
                if iv in self._broker_bounds_by_interval or lbl in self._broker_bounds_by_interval:
                    continue
                iv_infos = [si for si in initial_remaining if si.interval == iv]
                needs_probe = False
                if self._force_full:
                    needs_probe = True
                else:
                    for si in iv_infos:
                        if si.earliest is None or si.latest is None:
                            needs_probe = True
                            break
                        if (
                            not si.listing_start_verified
                            and self._requested_start_dt is not None
                            and _has_eligible_slot_before(
                                si.earliest, self._requested_start_dt, now_ist_probe
                            )
                        ):
                            needs_probe = True
                            break
                        if si.latest.date() < probe_cutoff_date:
                            needs_probe = True
                            break
                if needs_probe:
                    intervals_to_probe.append(iv)
                else:
                    log.info(
                        "[Bounds] Skipping preliminary %s capability probe (recent tail <= %dd; "
                        "actual candle request will validate).",
                        lbl,
                        RECENT_PROBE_SKIP_DAYS,
                    )
            if intervals_to_probe:
                self._emit_event(
                    {
                        "type": "phase",
                        "phase": "RESOLVING BROKER BOUNDS",
                        "message": f"Checking {broker_id or 'broker'} supported range…",
                    }
                )
            probe_sym = requested_syms[0] if requested_syms else "RELIANCE"
            for iv in intervals_to_probe:
                if self._abort:
                    return
                lbl = INTERVAL_LABEL.get(iv, iv)
                try:
                    cap_kwargs: Dict[str, Any] = {
                        "requested_from": self._requested_start_dt,
                        "requested_to": self._requested_end_dt,
                        "probe_symbol": probe_sym,
                    }
                    try:
                        if "should_abort" in inspect.signature(cap_fn).parameters:
                            cap_kwargs["should_abort"] = lambda: self._abort
                    except (TypeError, ValueError):
                        pass
                    cap = cap_fn(lbl, **cap_kwargs)
                    if getattr(cap, "proven", False):
                        self._broker_bounds_by_interval[iv] = (
                            getattr(cap, "supported_from", None),
                            getattr(cap, "supported_to", None),
                        )
                    else:
                        log.warning(
                            "[Bounds] %s %s capability unproven (probe=%s): %s",
                            broker_id or "broker",
                            lbl,
                            probe_sym,
                            getattr(cap, "reason", "unknown"),
                        )
                except Exception as exc:
                    log.warning(
                        "[Bounds] %s %s capability probe failed (probe=%s): %s",
                        broker_id or "broker",
                        lbl,
                        probe_sym,
                        exc,
                    )

        if self._abort:
            return

        print("  Loading instruments …", end="", flush=True)
        self._resolver = InstrumentResolver(self._kite, abort_ctrl=self._abort_ctrl)
        self._resolver.fetch(should_abort=lambda: self._abort)
        print(" ✓\n")
        if self._abort:
            return

        self._fetcher = FetchEngine(
            self._kite,
            should_abort=lambda: self._abort,
            event_cb=self._emit_event,
            abort_ctrl=self._abort_ctrl,
        )
        token_map = self._resolver.map()

        self._failed_pairs.clear()
        self._last_failed_range.clear()
        self._incomplete_pairs.clear()
        self._stalled_pairs.clear()
        self._completed_pairs: Set[Tuple[str, str]] = set()
        self._unavailable_pairs = []

        for pass_num in range(1, self.MAX_PASSES + 1):
            if self._abort:
                if self._paused:
                    self._emit_event({"type": "run_paused", "message": "Download paused cleanly"})
                return
            log.info(f"[HistDL] === PASS {pass_num}/{self.MAX_PASSES} ===")

            if pass_num > 1:
                log.debug(f"[HistDL] Pass {pass_num}: reusing boundary snapshot (no full re-scan).")

            _print_download_status(infos)

            remaining = [
                si
                for si in infos
                if ((self._force_full and pass_num == 1) or si.state != DLState.DOWNLOAD_COMPLETE)
                and (si.symbol, si.interval) not in self._failed_pairs
                and (si.symbol, si.interval) not in self._stalled_pairs
                and (si.symbol, si.interval) not in self._completed_pairs
            ]
            from data.candle_store import (
                detect_symbol_ambiguity,
                inspect_store_interval,
                validate_base_write_interval,
            )

            guarded_remaining: List[SymbolInfo] = []
            for si in remaining:
                lbl = INTERVAL_LABEL.get(si.interval, si.interval)
                block_reason = ""
                block_code = ""
                try:
                    validate_base_write_interval(si.interval)
                except ValueError as exc:
                    block_reason = str(exc)
                    block_code = "unsupported_interval"
                if not block_reason:
                    try:
                        ambig = detect_symbol_ambiguity(DATA_FOLDER, si.symbol)
                    except ValueError as exc:
                        block_reason = str(exc)
                        block_code = "invalid_symbol"
                    else:
                        if ambig is not None:
                            block_reason = ambig.reason
                            block_code = "ambiguous_db"
                if not block_reason:
                    try:
                        target_db = db_path(si.symbol, si.interval)
                        if os.path.isfile(target_db):
                            rep = inspect_store_interval(target_db)
                            if not rep.writable:
                                block_reason = rep.reason
                                block_code = f"unsafe_legacy_db_{rep.status.lower()}"
                    except ValueError as exc:
                        block_reason = str(exc)
                        block_code = "invalid_store"
                if block_reason:
                    failure_entry = {
                        "type": "symbol_failed",
                        "symbol": si.symbol,
                        "interval": lbl,
                        "from_date": "",
                        "to_date": "",
                        "reason": block_code,
                        "message": block_reason,
                    }
                    self._failed_pairs[(si.symbol, si.interval)] = failure_entry
                    log.error(f"[HistDL] {si.symbol}: {block_reason}")
                    self._emit_event(failure_entry)
                else:
                    guarded_remaining.append(si)
            remaining = guarded_remaining
            if not remaining:
                if self._failed_pairs or self._unavailable_pairs or self._incomplete_pairs:
                    self._emit_event(
                        {
                            "type": "run_incomplete",
                            "partial_broker_limit": bool(
                                self._unavailable_pairs
                                and not self._failed_pairs
                                and not self._incomplete_pairs
                            ),
                            "failed": list(self._failed_pairs.values()),
                            "unavailable": list(self._unavailable_pairs),
                            "incomplete": list(self._incomplete_pairs.values()),
                            "broker_requests": self._fetcher.request_count if self._fetcher else 0,
                        }
                    )
                    return
                print()
                print("  ✔  All symbols DOWNLOAD_COMPLETE.")
                print()
                log.info("[HistDL] All symbols DOWNLOAD_COMPLETE.")
                self._emit_event(
                    {
                        "type": "complete",
                        "message": "Download complete",
                        "broker_requests": self._fetcher.request_count if self._fetcher else 0,
                    }
                )
                return

            unresolved_infos = [si for si in remaining if token_map.get(si.symbol) is None]
            for si in unresolved_infos:
                lbl = INTERVAL_LABEL.get(si.interval, si.interval)
                t_start = (
                    self._requested_start_dt
                    if self._requested_start_dt is not None
                    else target_start_dt(self._min_history_for(si.interval))
                ).strftime("%Y-%m-%d")
                t_end = (
                    self._requested_end_dt if self._requested_end_dt is not None else today_end_dt()
                ).strftime("%Y-%m-%d")
                err_msg = (
                    f"Unsupported symbol: {si.symbol} was not found on {broker_id or 'broker'}."
                )
                failure_entry = {
                    "type": "symbol_failed",
                    "symbol": si.symbol,
                    "interval": lbl,
                    "from_date": t_start,
                    "to_date": t_end,
                    "reason": "unsupported_symbol",
                    "message": err_msg,
                }
                self._failed_pairs[(si.symbol, si.interval)] = failure_entry
                log.error(f"[HistDL] {err_msg}")
                self._emit_event(failure_entry)

            self._emit_event(
                {
                    "type": "phase",
                    "phase": "FINDING MISSING CANDLES",
                    "message": "Computing missing candle ranges…",
                }
            )
            queue = DownloadQueue()
            queue.build_from_scan(
                infos,
                token_map,
                min_history_fn=self._min_history_for,
                exclude_pairs=(
                    set(self._failed_pairs) | set(self._stalled_pairs) | set(self._completed_pairs)
                ),
                start_dt=self._requested_start_dt,
                end_dt=self._requested_end_dt,
                broker_bounds_fn=self._broker_bounds_for,
                force_full=self._force_full and pass_num == 1,
                should_abort=lambda: self._abort,
            )
            if self._abort:
                return
            for s, iv, u_from, u_to, reason in queue.unavailable_ranges:
                entry = {
                    "symbol": s,
                    "interval": INTERVAL_LABEL.get(iv, iv),
                    "from_date": u_from.strftime("%Y-%m-%d"),
                    "to_date": u_to.strftime("%Y-%m-%d"),
                    "reason": reason,
                }
                if entry not in self._unavailable_pairs:
                    self._unavailable_pairs.append(entry)

            if queue.total() == 0:
                if self._failed_pairs or self._unavailable_pairs or self._incomplete_pairs:
                    self._emit_event(
                        {
                            "type": "run_incomplete",
                            "partial_broker_limit": bool(
                                self._unavailable_pairs
                                and not self._failed_pairs
                                and not self._incomplete_pairs
                            ),
                            "failed": list(self._failed_pairs.values()),
                            "unavailable": list(self._unavailable_pairs),
                            "incomplete": list(self._incomplete_pairs.values()),
                            "message": (
                                f"Partial coverage saved: requested history before broker limit "
                                f"is unavailable from {broker_id or 'broker'}."
                                if (
                                    self._unavailable_pairs
                                    and not self._failed_pairs
                                    and not self._incomplete_pairs
                                )
                                else ""
                            ),
                            "broker_requests": self._fetcher.request_count if self._fetcher else 0,
                        }
                    )
                    return
                print("  ✔  No download jobs — all historical ranges covered.")
                self._emit_event(
                    {
                        "type": "complete",
                        "message": "Download complete",
                        "broker_requests": self._fetcher.request_count if self._fetcher else 0,
                    }
                )
                return

            print(f"  Download queue: {queue.total()} job(s)\n")

            self._execute_queue(queue, infos, token_map)

            if self._abort:
                if self._paused:
                    self._emit_event({"type": "run_paused", "message": "Download paused cleanly"})
                else:
                    print(
                        "\n  ⚠  Engine aborted (rate-limit, error, cancel or broker state). Re-run to continue."
                    )
                break

        # No redundant final full-universe DB scan after download completes.
        if not self._abort and (
            self._failed_pairs or self._unavailable_pairs or self._incomplete_pairs
        ):
            self._emit_event(
                {
                    "type": "run_incomplete",
                    "partial_broker_limit": bool(
                        self._unavailable_pairs
                        and not self._failed_pairs
                        and not self._incomplete_pairs
                    ),
                    "failed": list(self._failed_pairs.values()),
                    "unavailable": list(self._unavailable_pairs),
                    "incomplete": list(self._incomplete_pairs.values()),
                    "broker_requests": self._fetcher.request_count if self._fetcher else 0,
                }
            )

    def _execute_queue(
        self,
        queue: DownloadQueue,
        infos: List[SymbolInfo],
        token_map: Dict[str, int],
    ):
        ordered = queue.symbols_in_order()

        for idx, (symbol, interval) in enumerate(ordered):
            if self._abort:
                break

            token = token_map.get(symbol)
            if token is None:
                log.warning(f"[HistDL] {symbol}: token not found — skip.")
                continue

            initial_si = next(
                (si for si in infos if si.symbol == symbol and si.interval == interval),
                None,
            )
            ok = self._process_symbol(symbol, interval, token, queue, initial_si=initial_si)

            if not ok:
                reason = self._fetcher.last_failure_reason if self._fetcher else ""
                err_msg = self._fetcher.last_failure_message if self._fetcher else ""
                lbl = INTERVAL_LABEL.get(interval, interval)
                from_d, to_d = self._last_failed_range.get((symbol, lbl), ("", ""))
                if self._abort or reason in ("aborted", "rate_limited"):
                    self._abort = True
                    break
                if reason == "token_expired":
                    if not self._try_renew_token():
                        self._abort = True
                        break
                    ok2 = self._process_symbol(symbol, interval, token, queue)
                    if not ok2:
                        self._abort = True
                        break
                else:
                    failure_entry = {
                        "type": "symbol_failed",
                        "symbol": symbol,
                        "interval": lbl,
                        "from_date": from_d,
                        "to_date": to_d,
                        "reason": reason or "fetch_failed",
                        "message": err_msg or "Download failed",
                        "broker_requests": self._fetcher.request_count if self._fetcher else 0,
                    }
                    self._failed_pairs[(symbol, interval)] = failure_entry
                    self._emit_event(failure_entry)

            if not self._abort and idx < len(ordered) - 1:
                if not _jitter_sleep(
                    SYMBOL_DELAY_MIN,
                    SYMBOL_DELAY_MAX,
                    should_abort=lambda: self._abort,
                ):
                    self._abort = True
                    break

    def _process_symbol(
        self,
        symbol: str,
        interval: str,
        token: int,
        queue: DownloadQueue,
        *,
        initial_si: Optional[SymbolInfo] = None,
    ) -> bool:
        """
        Download all missing ranges for one symbol.
        NEVER audits, repairs, or verifies.
        """
        jobs = queue.jobs_for(symbol, interval)
        if not jobs:
            return True

        from data.candle_store import (
            detect_symbol_ambiguity,
            inspect_store_interval,
            validate_base_write_interval,
        )

        validate_base_write_interval(interval)
        ambig = detect_symbol_ambiguity(DATA_FOLDER, symbol)
        if ambig is not None:
            raise ValueError(ambig.reason)
        target_db = db_path(symbol, interval)
        if os.path.isfile(target_db):
            store_rep = inspect_store_interval(target_db)
            if not store_rep.writable:
                raise ValueError(store_rep.reason)
        cdb = CandleDB(target_db)
        cdb.connect()

        total_new = 0
        head_incomplete = False
        broker_id = str(getattr(self._kite, "broker_id", "") or "").upper()
        lbl = INTERVAL_LABEL.get(interval, interval)
        chunk_days = self._chunk_days_for(interval)

        try:
            _print_current_symbol_header(symbol, interval)

            total_jobs = len(jobs)
            for job_idx, job in enumerate(jobs):
                if self._abort:
                    return False
                print(f"  Reason : {job.reason}")
                print(
                    f"  Range  : {job.from_dt.strftime('%Y-%m-%d')} → "
                    f"{job.to_dt.strftime('%Y-%m-%d')}"
                )
                print()

                e_cur = cdb.earliest()
                l_cur = cdb.latest()
                self._emit_event(
                    {
                        "type": "job_start",
                        "broker": broker_id,
                        "symbol": symbol,
                        "interval": lbl,
                        "job_index": job_idx,
                        "total_jobs": total_jobs,
                        "from_date": job.from_dt.strftime("%Y-%m-%d"),
                        "to_date": job.to_dt.strftime("%Y-%m-%d"),
                        "reason": job.reason,
                        "earliest": e_cur.strftime("%Y-%m-%d %H:%M") if e_cur else "",
                        "latest": l_cur.strftime("%Y-%m-%d %H:%M") if l_cur else "",
                    }
                )

                # Detect head-gap and full-history jobs so both sweep newest-to-oldest;
                # only head-gap jobs write LISTING_START when all chunks return 0.
                is_head = "head" in job.reason.lower()
                is_full = "full history" in job.reason.lower()
                head_last_ts = ""

                def _capture_head_event(ev: Dict[str, Any]) -> None:
                    nonlocal head_last_ts
                    if ev.get("type") == "chunk_done" and ev.get("last_received_ts"):
                        ts_val = str(ev["last_received_ts"])
                        if ts_val > head_last_ts:
                            head_last_ts = ts_val
                    self._emit_event(ev)

                ok, new_rows, all_chunks_zero = forward_sweep(
                    self._fetcher,
                    cdb,
                    token,
                    symbol,
                    interval,
                    job.from_dt,
                    job.to_dt,
                    is_head_sweep=is_head,
                    chunk_days=chunk_days,
                    should_abort=lambda: self._abort,
                    on_event=_capture_head_event if is_head else self._emit_event,
                    reverse_chunks=(is_head or is_full),
                    allowed_start=self._requested_start_dt,
                    allowed_end=self._requested_end_dt,
                    filter_closed_eligible=True,
                )
                total_new += new_rows
                self._lock.heartbeat()

                if ok and is_head and new_rows > 0 and head_last_ts:
                    last_dt = parse_dt(head_last_ts)
                    if last_dt is not None:
                        unfilled_after = _next_eligible_15m_after(
                            last_dt, job.to_dt, ist_now().replace(tzinfo=None)
                        )
                        if unfilled_after is not None:
                            head_incomplete = True

                if not ok:
                    print()
                    return False

                # ── Listing boundary: only store verified boundary when broker range is proven ──────
                if is_head and all_chunks_zero and job.broker_bounds_verified:
                    earliest_now = cdb.earliest()
                    if earliest_now is not None:
                        boundary_date = earliest_now.strftime("%Y-%m-%d")
                        cdb.set_boundary("LISTING_START", boundary_date, verified=1)
                        print(
                            f"\n  ✔  LISTING_START boundary written: {boundary_date}"
                            f"\n     No historical data exists before earliest candle."
                            f"\n     Future runs will skip head-gap download for this symbol.\n"
                        )
                        log.info(
                            f"[HistDL] {symbol}/{interval}: LISTING_START={boundary_date} stored."
                        )
                        self._emit_event(
                            {
                                "type": "boundary_written",
                                "symbol": symbol,
                                "interval": lbl,
                                "boundary_date": boundary_date,
                            }
                        )
                # ────────────────────────────────────────────────────────────────

            if self._abort:
                return False
            # Refresh only the affected stock's boundaries (zero full-universe rescan,
            # zero COUNT(DISTINCT) or internal gap audit).
            e_end = cdb.earliest()
            l_end = cdb.latest()
            cdb.close()

            if total_new == 0 and initial_si is not None:
                post_info = initial_si
            else:
                post_info = self._scanner._scan_one(
                    symbol,
                    interval,
                    self._min_history_for(interval),
                    requested_start=self._requested_start_dt,
                    requested_end=self._requested_end_dt,
                    internal_audit=False,
                )
            if post_info.state != DLState.DOWNLOAD_COMPLETE or head_incomplete:
                self._stalled_pairs.add((symbol, interval))
                missing_count = len(post_info.missing_ranges)
                incomplete_payload: Dict[str, Any] = {
                    "type": "symbol_incomplete",
                    "broker": broker_id,
                    "symbol": symbol,
                    "interval": lbl,
                    "new_rows": total_new,
                    "db_total": 0,
                    "trading_days": 0,
                    "earliest": e_end.strftime("%Y-%m-%d %H:%M") if e_end else "",
                    "latest": l_end.strftime("%Y-%m-%d %H:%M") if l_end else "",
                    "expected_slots": post_info.expected_slots,
                    "present_valid_slots": post_info.present_valid_slots,
                    "missing_slots": missing_count,
                    "missing_ranges": [
                        (f.strftime("%Y-%m-%d %H:%M"), t.strftime("%Y-%m-%d %H:%M"))
                        for f, t in post_info.missing_ranges
                    ],
                    "reason": "incomplete_range" if total_new > 0 else "empty_broker_response",
                    "message": (
                        f"{symbol} incomplete: boundary data still missing "
                        f"({missing_count} range(s))."
                    ),
                }
                self._incomplete_pairs[(symbol, interval)] = incomplete_payload
                self._emit_event(incomplete_payload)
            else:
                self._incomplete_pairs.pop((symbol, interval), None)
                if hasattr(self, "_completed_pairs"):
                    self._completed_pairs.add((symbol, interval))
                self._emit_event(
                    {
                        "type": "symbol_done",
                        "broker": broker_id,
                        "symbol": symbol,
                        "interval": lbl,
                        "new_rows": total_new,
                        "db_total": 0,
                        "trading_days": 0,
                        "earliest": e_end.strftime("%Y-%m-%d %H:%M") if e_end else "",
                        "latest": l_end.strftime("%Y-%m-%d %H:%M") if l_end else "",
                    }
                )
            print()
            print(f"[{symbol}][{lbl}]")
            print()
            print(f"  Downloaded : +{total_new:,} new candles")
            print()

        finally:
            cdb.close()

        return True

    def _try_renew_token(self) -> bool:
        try:
            requested_syms = [
                str(s.get("trading_symbol", "")).strip()
                for s in self._symbols_ref
                if s.get("trading_symbol")
            ]
            new_kite = self._auth.renew(symbols=requested_syms)
            self._kite = new_kite
            self._fetcher = FetchEngine(
                new_kite,
                should_abort=lambda: self._abort,
                event_cb=self._emit_event,
                abort_ctrl=self._abort_ctrl,
            )
            log.info("[HistDL] Token renewed.")
            return True
        except Exception as e:
            log.error(f"[HistDL] Token renewal failed: {e}")
            return False

    def _start_heartbeat(self):
        def _beat():
            while not self._hb_stop.wait(30):
                try:
                    self._lock.heartbeat()
                except Exception:
                    pass

        threading.Thread(target=_beat, name="hist-dl-heartbeat", daemon=True).start()


# =============================================================================
#  MAIN
# =============================================================================


def main():
    os.makedirs(DATA_FOLDER, exist_ok=True)
    os.makedirs(LOGS_DIR, exist_ok=True)

    def _sigint(sig, frame):
        print("\n\n  Interrupted. Re-run to resume from DB state.\n")
        sys.exit(0)

    try:
        signal.signal(signal.SIGINT, _sigint)
    except Exception:
        pass

    HistoricalDownloadEngine().run()


if __name__ == "__main__":
    main()
