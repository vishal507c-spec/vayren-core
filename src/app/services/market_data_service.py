"""Canonical market-data adapter — the single OHLCV read path.

Composition-root glue (``00_app`` owns wiring): resolves the candle store,
discovers real per-symbol SQLite files, normalizes rows into the canonical
:class:`market.Bar` shape, and serves both the Chart snapshot and the
Strategy Lab / backtester from the SAME service instance. No second loader,
no duplicated market-data logic.

Source layout (written by the historical downloader, never modified here)::
    <data_dir>/<SYMBOL>.db  →  ohlcv(candle_time TEXT PK, open, high, low,
    close, volume) + non_trading + history_boundaries

Decisions that are math live in the Rust kernels and are only projected
here: base-bar detection via ``market.native_aggregate.mode``,
timeframe ladder/availability/fetch-plan via ``market.native_timeframe``,
bucket accumulation via ``market.native_aggregate.aggregate``. This module
does SQL IO, timestamp parsing/formatting and row validation only.
"""

from __future__ import annotations

import array
import hashlib
import json
import logging
import math
import os
import sqlite3
import struct
import sys
import threading
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_LEGACY_DATA_DIR = r"D:\ZerodhaTradingData"
_SESSION_ANCHOR = "09:15"
_STAMP_FORMAT = "%Y-%m-%d %H:%M:%S"
# Final-Bar cache bounds: an identical re-RUN (tweak → RUN → tweak → RUN)
# must not re-read SQLite. Entries are whole experiment windows; rows are
# shared Bar tuples (immutable), so a hit costs one dict lookup. LRU by
# re-insertion, oldest evicted first — both caps bind, entries first.
_BARS_CACHE_MAX_ENTRIES = 2048
_BARS_CACHE_MAX_ROWS = 6_000_000
# Persisted (disk) bars cache: a 523-symbol universe cannot live in RAM
# (~10M+ rows), but tweak→RUN repeats must not re-read/re-aggregate SQLite.
# One pickle per (symbol, timeframe, window, db-rev) under <data_dir>/.bars_cache;
# the db-rev in the key self-invalidates when a store file changes.
_DISK_BARS_DIRNAME = ".bars_cache"
_DISK_BARS_MAX_ROWS_PER_ENTRY = 200_000
_VBC_MAGIC = b"VBC1"
_VBC_HDR = struct.Struct("<4sIII")
_INF = float("inf")
_DAY_STR_BY_ORD: dict[int, str] = {}
_TIME_STR_BY_SEC: dict[int, str] = {}
_EXCLUDED_DAYS_CACHE: tuple[dict[date, str], frozenset[str]] | None = None


def _excluded_days() -> frozenset[str]:
    global _EXCLUDED_DAYS_CACHE
    from data.candle_policy import EXCLUDED_SESSIONS

    cached = _EXCLUDED_DAYS_CACHE
    if cached is not None and cached[0] == EXCLUDED_SESSIONS:
        return cached[1]
    days = frozenset(day.isoformat() for day in EXCLUDED_SESSIONS)
    _EXCLUDED_DAYS_CACHE = (dict(EXCLUDED_SESSIONS), days)
    return days


def _day_str(ordinal: int) -> str:
    text = _DAY_STR_BY_ORD.get(ordinal)
    if text is None:
        text = date.fromordinal(ordinal).isoformat()
        _DAY_STR_BY_ORD[ordinal] = text
    return text


def _time_str(sec_of_day: int) -> str:
    text = _TIME_STR_BY_SEC.get(sec_of_day)
    if text is None:
        s = sec_of_day % 86_400
        text = f"{s // 3600:02d}:{(s % 3600) // 60:02d}:{s % 60:02d}"
        _TIME_STR_BY_SEC[sec_of_day] = text
    return text


def _open_ro(path: Path, timeout: float = 10.0) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=timeout)
    con.execute("PRAGMA temp_store=MEMORY")
    con.execute("PRAGMA cache_size=-16384")
    return con


class MarketDataError(Exception):
    """Actionable market-data failure (message is safe to show in the UI)."""


@dataclass(frozen=True)
class Quote:
    """Latest quote fact for one symbol (absent quote = N/A downstream).

    ``as_of`` is the SOURCE stamp of the candle the price came from (the
    store's own ``candle_time``), never the current clock. A caller that
    renders this must label the price with this stamp; stamping it with
    "now" is how a 19-hour-old close ends up looking like a live tick.
    """

    symbol: str
    price: float | None
    change_pct: float | None
    as_of: str = ""
    prev_close: float | None = None
    trend: tuple[float, ...] = ()


@dataclass(frozen=True)
class DiscoveryReport:
    """What symbol discovery found (and what it skipped, with reasons)."""

    data_dir: str
    symbols: tuple[str, ...]
    valid_sources: int
    skipped: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class HistoryPage:
    """Keyset-paginated historical slice with verified DB boundary metadata."""

    bars: tuple[Any, ...]
    has_older: bool
    history_start_verified: bool
    history_start_time: str
    oldest_source_ts: str


def resolve_data_dir(explicit: str | Path | None = None) -> Path:
    """Resolve the candle store (priority: explicit → env → legacy → home).

    An EXPLICIT dir that does not exist is an error the caller asked for: it
    raises instead of silently serving a different store's data (a typo'd
    ``--data-dir`` must never answer with someone else's candles). With no
    explicit dir the next usable candidate (env, legacy, home) wins, and the
    home default always resolves — it is app-owned and created on demand, so
    resolution itself never raises; readers treat a missing store as empty.
    """
    if explicit is not None and str(explicit).strip():
        chosen = Path(str(explicit)).expanduser()
        if not chosen.is_dir():
            raise MarketDataError(
                f"Data directory not found: {chosen} "
                "(explicit --data-dir never falls back to another store)"
            )
        return chosen
    candidates: list[tuple[str, Path]] = []
    env_dir = (os.environ.get("VAYREN_DATA_DIR") or "").strip()
    if env_dir:
        candidates.append(("VAYREN_DATA_DIR", Path(env_dir).expanduser()))
    legacy = Path(_LEGACY_DATA_DIR)
    candidates.append(("legacy", legacy))
    home_default = Path.home() / ".vayren" / "data"
    candidates.append(("default", home_default))
    for origin, path in candidates:
        if path.is_dir():
            logger.info("Data directory resolved from %s: %s", origin, path)
            return path
    return home_default


def _parse_stamp(raw: object) -> datetime | None:
    """Parse a store timestamp to a ``datetime`` (``None`` when unparseable).

    HOT PATH. A 527-symbol backtest parses ~500k stamps, and
    ``datetime.strptime`` was 57% of the whole run (it re-reads the locale for
    every call). The fixed-shape ISO stamps this store writes are sliced
    directly; anything else still goes through ``strptime`` so a non-standard
    row keeps parsing exactly as before. The returned value is identical either
    way — this is a speed change, never a semantic one.
    """
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if len(text) == 16:  # "YYYY-MM-DD HH:MM" → pad seconds
        text += ":00"
    if len(text) >= 19 and text[4] == "-" and text[7] == "-" and text[13] == ":":
        try:
            return datetime(
                int(text[0:4]),
                int(text[5:7]),
                int(text[8:10]),
                int(text[11:13]),
                int(text[14:16]),
                int(text[17:19]),
            )
        except ValueError:
            return None
    try:
        return datetime.strptime(text, _STAMP_FORMAT)
    except ValueError:
        return None


def _format_stamp(moment: datetime) -> str:
    """``datetime`` → the store's stamp format (the inverse of `_parse_stamp`).

    HOT PATH companion to `_parse_stamp`: ``date.strftime`` was the third
    hottest frame when rebuilding aggregated bar stamps, and slicing is both
    faster and locale-independent.
    """
    return (
        f"{moment.year:04d}-{moment.month:02d}-{moment.day:02d} "
        f"{moment.hour:02d}:{moment.minute:02d}:{moment.second:02d}"
    )


def _epoch(date_value: date) -> int:
    return date_value.toordinal()


def _valid_ohlcv(o: float, h: float, lo: float, c: float) -> bool:
    if isinstance(o, bool) or isinstance(h, bool) or isinstance(lo, bool) or isinstance(c, bool):
        return False
    if not (
        isinstance(o, (int, float))
        and isinstance(h, (int, float))
        and isinstance(lo, (int, float))
        and isinstance(c, (int, float))
    ):
        return False
    if not (math.isfinite(o) and math.isfinite(h) and math.isfinite(lo) and math.isfinite(c)):
        return False
    if o <= 0 or h <= 0 or lo <= 0 or c <= 0:
        return False
    return h >= lo and h >= o and h >= c and lo <= o and lo <= c


_CachedRows = list[tuple[str, float, float, float, float, int]]
_DbRev = tuple[int, int, int, int]


def _file_rev(path: Path) -> _DbRev:
    """Revision signature tracking both main DB and SQLite WAL/SHM changes."""
    try:
        st = path.stat()
        db_mtime_ns = st.st_mtime_ns
        db_size = st.st_size
    except OSError:
        return (-1, -1, -1, -1)
    wal_mtime_ns = 0
    wal_size = 0
    try:
        wst = Path(f"{path}-wal").stat()
        wal_mtime_ns = wst.st_mtime_ns
        wal_size = wst.st_size
    except OSError:
        pass
    return (db_mtime_ns, db_size, wal_mtime_ns, wal_size)


class MarketDataService:
    """Single canonical reader for per-symbol SQLite OHLCV stores."""

    def __init__(self, data_dir: str | Path | None = None) -> None:
        self._data_dir = resolve_data_dir(data_dir)
        self._cache_lock = threading.RLock()
        self._discovery: DiscoveryReport | None = None
        self._row_cache: dict[str, tuple[_DbRev, _CachedRows]] = {}
        self._quote_cache: dict[str, tuple[_DbRev | float, Quote]] = {}
        self._load_persisted_quote_cache()
        self._base_seconds_cache: dict[str, int] = {}
        self._date_range_cache: dict[str, tuple[_DbRev, tuple[str, str]]] = {}
        self._bars_cache: dict[tuple, tuple] = {}
        self._bars_cache_rows = 0
        self._disk_bars_dir = self._data_dir / _DISK_BARS_DIRNAME
        self._ambiguity_cache: tuple[int, dict[str, str]] | None = None
        report = self.discovery_report()
        logger.info(
            "Market data ready: data_dir=%s discovered=%d valid=%d skipped=%d",
            report.data_dir,
            len(report.symbols),
            report.valid_sources,
            len(report.skipped),
        )
        for name, reason in report.skipped:
            logger.warning("Symbol file skipped: %s (%s)", name, reason)

    def refresh(self) -> DiscoveryReport:
        """Rescan the store (new downloads); returns the fresh report."""
        with self._cache_lock:
            self._discovery = None
            self._row_cache.clear()
            self._base_seconds_cache.clear()
            self._date_range_cache.clear()
            self._bars_cache.clear()
            self._bars_cache_rows = 0
            self._ambiguity_cache = None
            return self.discovery_report()

    @property
    def data_dir(self) -> Path:
        """The resolved candle store folder."""
        return self._data_dir

    def _db_path(self, symbol: str, *, skip_ambiguity: bool = False) -> Path:
        safe = "".join(c for c in symbol if c.isalnum() or c in "-_").strip().upper()
        if not safe or safe != symbol.upper():
            raise MarketDataError(f"Invalid symbol name: {symbol!r}")
        path = self._data_dir / f"{safe}.db"
        if not skip_ambiguity:
            ambig_map = self._ambiguous_db_reasons()
            reason = ambig_map.get(str(path).upper())
            if reason:
                raise MarketDataError(reason)
        return path

    @staticmethod
    def _probe_file(path: Path) -> tuple[str | None, tuple[str, str] | None]:
        """Validate one ``*.db`` file by its SQLite header (no DB open).

        A 16-byte magic read keeps full-store scans in milliseconds; deeper
        table problems surface lazily on first access as actionable
        ``MarketDataError``s — one bad file never aborts discovery either way.
        """
        if not path.is_file():
            return None, (path.name, "not a regular file")
        stem = path.stem.strip().upper()
        if not stem or any(ch.isspace() for ch in path.stem.strip()):
            return None, (path.name, "symbol name is empty or has whitespace")
        try:
            with open(path, "rb") as handle:
                magic = handle.read(16)
        except OSError as exc:
            return None, (path.name, f"unreadable file: {exc}")
        if magic != b"SQLite format 3\x00":
            return None, (path.name, "not a SQLite database")
        return stem, None

    def discovery_report(self) -> DiscoveryReport:
        """List real symbols; one invalid file never aborts discovery."""
        with self._cache_lock:
            if self._discovery is not None:
                return self._discovery
        from data.candle_store import detect_store_ambiguities

        try:
            entries = sorted(self._data_dir.glob("*.db"))
        except OSError as exc:
            raise MarketDataError(f"Cannot list data directory {self._data_dir}: {exc}") from exc
        ambiguous_reasons: dict[Path, str] = {}
        for issue in detect_store_ambiguities(self._data_dir):
            for cpath in issue.conflicting_paths:
                ambiguous_reasons[Path(cpath)] = issue.reason
        symbols: list[str] = []
        skipped: list[tuple[str, str]] = []
        for path in entries:
            if path in ambiguous_reasons:
                skipped.append((path.name, ambiguous_reasons[path]))
                continue
            stem, problem = MarketDataService._probe_file(path)
            if stem is not None:
                symbols.append(stem)
            elif problem is not None:
                skipped.append(problem)
        report = DiscoveryReport(
            data_dir=str(self._data_dir),
            symbols=tuple(sorted(symbols)),
            valid_sources=len(symbols),
            skipped=tuple(sorted(skipped)),
        )
        with self._cache_lock:
            self._discovery = report
        return report

    def list_symbols(self) -> list[str]:
        """Real discovered symbols, sorted (never invented)."""
        return list(self.discovery_report().symbols)

    def _read_rows(
        self,
        symbol: str,
        start: str | None,
        end: str | None,
        limit: int | None = None,
    ) -> list[tuple[str, float, float, float, float, int]]:
        """Raw validated base rows ``(stamp, o, h, l, c, v)`` ascending.

        Skips (never crashes on): unparseable stamps, non-finite or
        non-positive prices, high < low, duplicate stamps (keep-first wins,
        later copies are counted and warned about, never silently merged).
        ``limit`` trims newest-first inside SQL (indexed tail, no full scan).
        Non-positive limits return no rows.
        """
        if limit is not None and limit <= 0:
            return []
        path = self._db_path(symbol)
        cur_rev = _file_rev(path)
        if start is None and end is None and limit is None:
            with self._cache_lock:
                hit = self._row_cache.get(symbol)
                if hit is not None and hit[0] == cur_rev and cur_rev[0] >= 0:
                    return list(hit[1])
                self._row_cache.pop(symbol, None)
        if not path.is_file():
            raise MarketDataError(f"No database found for symbol {symbol}")
        if limit is not None and start is None and end is None:
            query = (
                "SELECT candle_time, open, high, low, close, volume FROM ohlcv "
                "ORDER BY candle_time DESC LIMIT ?"
            )
            params: tuple = (int(limit),)
        elif start is not None or end is not None:
            # Push the window into SQLite. `candle_time` is ISO TEXT, so the
            # comparison is lexicographic and identical to the row filter below
            # ("YYYY-MM-DD" bounds, day granularity) — but it stops reading
            # (and Python-parsing) the years outside the experiment.
            clauses = []
            window: list[object] = []
            if start is not None:
                clauses.append("candle_time >= ?")
                window.append(f"{start} 00:00:00")
            if end is not None:
                clauses.append("candle_time <= ?")
                window.append(f"{end} 23:59:59")
            where = " AND ".join(clauses)
            tail = " ORDER BY candle_time ASC"
            if limit is not None:
                tail = f"{tail} LIMIT ?"
                window.append(int(limit))
            query = (
                f"SELECT candle_time, open, high, low, close, volume FROM ohlcv WHERE {where}{tail}"
            )
            params = tuple(window)
        else:
            query = (
                "SELECT candle_time, open, high, low, close, volume FROM ohlcv "
                "ORDER BY candle_time ASC"
            )
            params = ()
        try:
            con = _open_ro(path, timeout=10.0)
        except sqlite3.Error as exc:
            raise MarketDataError(f"Cannot open {symbol} database: {exc}") from exc
        try:
            try:
                raw = con.execute(query, params).fetchall()
            except sqlite3.Error as exc:
                raise MarketDataError(
                    f"{symbol} database has no readable OHLCV records: {exc}"
                ) from exc
        finally:
            con.close()
        # Fast path: SQLite returns TEXT PK stamps in ascending order (except
        # the DESC limit-only tail). Validate ISO day/clock strings with tiny
        # per-day/per-clock caches and verify strict finiteness+positivity via
        # float comparisons; any unusual row drops straight into the exact
        # original slow validation path so malformed-row handling is unchanged.
        descending = limit is not None and start is None and end is None
        excluded_days = _excluded_days()
        rows: list[tuple[str, float, float, float, float, int]] = []
        by_stamp: dict[str, tuple[str, float, float, float, float, int]] | None = None
        invalid = 0
        duplicates = 0
        last_good_day = ""
        valid_clocks: dict[str, bool] = {}
        prev_stamp = ""
        inf = _INF
        for row in raw:
            stamp_raw, o, h, lo, c, v = row[0], row[1], row[2], row[3], row[4], row[5]
            if (
                type(stamp_raw) is str
                and len(stamp_raw) == 19
                and stamp_raw[4] == "-"
                and stamp_raw[7] == "-"
                and stamp_raw[10] == " "
                and stamp_raw[13] == ":"
                and stamp_raw[16] == ":"
                and type(o) is float
                and type(h) is float
                and type(lo) is float
                and type(c) is float
                and type(v) is int
                and v >= 0
                and lo > 0.0
                and h < inf
                and h >= lo
                and h >= o
                and h >= c
                and lo <= o
                and lo <= c
            ):
                dk = stamp_raw[:10]
                if dk != last_good_day:
                    try:
                        date(int(dk[0:4]), int(dk[5:7]), int(dk[8:10]))
                    except ValueError:
                        invalid += 1
                        continue
                    if dk in excluded_days:
                        continue
                    if start is not None and dk < start:
                        continue
                    if end is not None and dk > end:
                        continue
                    last_good_day = dk
                clk = stamp_raw[11:]
                clk_ok = valid_clocks.get(clk)
                if clk_ok is None:
                    try:
                        hh, mm, ss = int(clk[0:2]), int(clk[3:5]), int(clk[6:8])
                        clk_ok = 0 <= hh < 24 and 0 <= mm < 60 and 0 <= ss < 60
                    except ValueError:
                        clk_ok = False
                    valid_clocks[clk] = clk_ok
                if clk_ok:
                    rec = (stamp_raw, o, h, lo, c, v)
                    if by_stamp is None:
                        if not descending and stamp_raw > prev_stamp:
                            rows.append(rec)
                            prev_stamp = stamp_raw
                            continue
                        if descending and (not prev_stamp or stamp_raw < prev_stamp):
                            rows.append(rec)
                            prev_stamp = stamp_raw
                            continue
                        by_stamp = {r[0]: r for r in rows}
                    if stamp_raw in by_stamp:
                        duplicates += 1
                        continue
                    by_stamp[stamp_raw] = rec
                    continue
            moment = _parse_stamp(stamp_raw)
            if moment is None:
                invalid += 1
                continue
            stamp = _format_stamp(moment)
            if stamp[:10] in excluded_days:
                continue
            if (
                isinstance(o, bool)
                or isinstance(h, bool)
                or isinstance(lo, bool)
                or isinstance(c, bool)
                or isinstance(v, bool)
            ):
                invalid += 1
                continue
            try:
                fo, fh, fl, fc = float(o), float(h), float(lo), float(c)
            except (TypeError, ValueError):
                invalid += 1
                continue
            if not _valid_ohlcv(fo, fh, fl, fc):
                invalid += 1
                continue
            if v is None:
                volume = 0
            else:
                try:
                    v_num = float(v)
                except (TypeError, ValueError):
                    invalid += 1
                    continue
                if not math.isfinite(v_num) or v_num < 0 or v_num != int(v_num):
                    invalid += 1
                    continue
                volume = int(v_num)
            if start is not None and stamp[:10] < start:
                continue
            if end is not None and stamp[:10] > end:
                continue
            rec = (stamp, fo, fh, fl, fc, volume)
            if by_stamp is None:
                if not descending and stamp > prev_stamp:
                    rows.append(rec)
                    prev_stamp = stamp
                    continue
                if descending and (not prev_stamp or stamp < prev_stamp):
                    rows.append(rec)
                    prev_stamp = stamp
                    continue
                by_stamp = {r[0]: r for r in rows}
            if stamp in by_stamp:
                duplicates += 1
                continue
            by_stamp[stamp] = rec
        if invalid:
            logger.warning("%s: skipped %d invalid OHLCV rows", symbol, invalid)
        if duplicates:
            logger.warning(
                "%s: kept first of %d duplicate stamps (%d later copies ignored)",
                symbol,
                duplicates,
                duplicates,
            )
        if by_stamp is not None:
            rows = list(by_stamp.values())
        if descending:
            rows.reverse()
        if start is None and end is None and limit is None:
            rev = _file_rev(path)
            with self._cache_lock:
                self._row_cache[symbol] = (rev, rows)
                if len(self._row_cache) > 64:
                    oldest = next(iter(self._row_cache))
                    if oldest != symbol:
                        del self._row_cache[oldest]
        return list(rows)

    def _store_bars_cache(self, key: tuple | None, bars: tuple) -> None:
        """Remember one experiment window (memory LRU + persisted disk copy).

        ``None`` keys (unstatable DB) are never stored; a window bigger than
        the whole row budget is never stored either — one giant experiment
        must not evict hundreds of small reusable ones. The disk copy has
        its own per-entry cap and survives process restarts (tweak→RUN
        across shell launches), keyed by the same db-rev-bearing key.
        """
        if key is None:
            return
        self._remember_bars(key, bars)
        self._store_disk_bars(key, bars)

    def _remember_bars(self, key: tuple, bars: tuple) -> None:
        if len(bars) > _BARS_CACHE_MAX_ROWS:
            return
        with self._cache_lock:
            if key in self._bars_cache:
                self._bars_cache_rows -= len(self._bars_cache.pop(key))
            self._bars_cache[key] = bars
            self._bars_cache_rows += len(bars)
            while len(self._bars_cache) > 1 and (
                len(self._bars_cache) > _BARS_CACHE_MAX_ENTRIES
                or self._bars_cache_rows > _BARS_CACHE_MAX_ROWS
            ):
                old_key = next(iter(self._bars_cache))
                self._bars_cache_rows -= len(self._bars_cache.pop(old_key))

    def _disk_bars_enabled(self) -> bool:
        return not os.environ.get("VAYREN_DISABLE_DISK_BARS_CACHE")

    def _disk_bars_path(self, key: tuple) -> Path:
        digest = hashlib.sha256(repr(key).encode()).hexdigest()
        return self._disk_bars_dir / f"{digest}.vbc"

    def _load_disk_bars(self, key: tuple) -> tuple | None:
        """Persisted flat columnar window for `key`, or None (miss/corrupt/disabled)."""
        if not self._disk_bars_enabled():
            return None
        from market import Bar

        try:
            raw = self._disk_bars_path(key).read_bytes()
            if len(raw) < _VBC_HDR.size:
                return None
            magic, key_len, n, ts_len = _VBC_HDR.unpack_from(raw, 0)
            if magic != _VBC_MAGIC:
                return None
            expected_key = repr(key).encode("utf-8")
            off = _VBC_HDR.size
            if key_len != len(expected_key) or raw[off : off + key_len] != expected_key:
                return None
            off += key_len
            need = off + 40 * n + ts_len
            if len(raw) != need:
                return None
            if n == 0:
                return ()
            o_arr = array.array("d")
            o_arr.frombytes(raw[off : off + 8 * n])
            off += 8 * n
            h_arr = array.array("d")
            h_arr.frombytes(raw[off : off + 8 * n])
            off += 8 * n
            lo_arr = array.array("d")
            lo_arr.frombytes(raw[off : off + 8 * n])
            off += 8 * n
            c_arr = array.array("d")
            c_arr.frombytes(raw[off : off + 8 * n])
            off += 8 * n
            v_arr = array.array("q")
            v_arr.frombytes(raw[off : off + 8 * n])
            off += 8 * n
            stamps = raw[off : off + ts_len].decode("ascii").split("\n")
            if len(stamps) != n:
                return None
            sym = key[0]
            wanted = key[1]
            _new = object.__new__
            _set = object.__setattr__
            out: list[Any] = [None] * n
            for i in range(n):
                bar = _new(Bar)
                _set(bar, "symbol", sym)
                _set(bar, "open", o_arr[i])
                _set(bar, "high", h_arr[i])
                _set(bar, "low", lo_arr[i])
                _set(bar, "close", c_arr[i])
                _set(bar, "volume", v_arr[i])
                _set(bar, "timestamp", stamps[i])
                _set(bar, "bar_size", wanted)
                _set(bar, "vwap", None)
                _set(bar, "trades", None)
                _set(bar, "source", "zerodha-sqlite")
                out[i] = bar
            return tuple(out)
        except Exception:  # noqa: BLE001 - cache is best-effort by contract
            return None

    def _store_disk_bars(self, key: tuple, bars: tuple) -> None:
        if not self._disk_bars_enabled() or len(bars) > _DISK_BARS_MAX_ROWS_PER_ENTRY:
            return
        try:
            key_bytes = repr(key).encode("utf-8")
            n = len(bars)
            o_arr = array.array("d", (b.open for b in bars))
            h_arr = array.array("d", (b.high for b in bars))
            lo_arr = array.array("d", (b.low for b in bars))
            c_arr = array.array("d", (b.close for b in bars))
            v_arr = array.array("q", (b.volume for b in bars))
            ts_bytes = "\n".join(b.timestamp for b in bars).encode("ascii")
            hdr = _VBC_HDR.pack(_VBC_MAGIC, len(key_bytes), n, len(ts_bytes))
            payload = (
                hdr
                + key_bytes
                + o_arr.tobytes()
                + h_arr.tobytes()
                + lo_arr.tobytes()
                + c_arr.tobytes()
                + v_arr.tobytes()
                + ts_bytes
            )
            self._disk_bars_dir.mkdir(parents=True, exist_ok=True)
            path = self._disk_bars_path(key)
            tmp = path.with_name(f"{path.stem}.{os.getpid()}.tmp")
            tmp.write_bytes(payload)
            os.replace(tmp, path)
        except Exception:  # noqa: BLE001 - cache is best-effort by contract
            pass

    def _base_seconds_from_rows(
        self, symbol: str, rows: list[tuple[str, float, float, float, float, int]]
    ) -> int:
        from market.native_aggregate import mode

        sample = rows[-200:] if len(rows) > 200 else rows
        if len(sample) < 2:
            raise MarketDataError(
                f"Insufficient data for {symbol}: only {len(sample)} usable candle(s)"
            )
        epochs: list[int] = []
        last_dk = ""
        last_ord_secs = 0
        for stamp, *_ in sample:
            if len(stamp) == 19 and stamp[4] == "-" and stamp[7] == "-":
                dk = stamp[:10]
                if dk != last_dk:
                    last_dk = dk
                    last_ord_secs = (
                        date(int(dk[0:4]), int(dk[5:7]), int(dk[8:10])).toordinal() * 86_400
                    )
                epochs.append(
                    last_ord_secs
                    + int(stamp[11:13]) * 3600
                    + int(stamp[14:16]) * 60
                    + int(stamp[17:19])
                )
            else:
                moment = _parse_stamp(stamp)
                if moment is not None:
                    epochs.append(int(moment.timestamp()))
        deltas = [b - a for a, b in zip(epochs, epochs[1:], strict=False) if b > a]
        if not deltas:
            raise MarketDataError(f"{symbol} database has no ordered candle timestamps")
        base = mode(deltas)
        if base is None or base <= 0:
            raise MarketDataError(f"Cannot detect base timeframe for {symbol}")
        res = int(base)
        with self._cache_lock:
            self._base_seconds_cache[symbol.upper()] = res
        return res

    def _base_seconds(self, symbol: str) -> int:
        """Detected base bar duration via the kernel mode of timestamp deltas."""
        sym_key = symbol.upper()
        with self._cache_lock:
            cached_base = self._base_seconds_cache.get(sym_key)
        if cached_base is not None:
            return cached_base
        rows = self._read_rows(symbol, None, None, limit=200)
        if len(rows) < 2:
            rows = self._read_rows(symbol, None, None)
        return self._base_seconds_from_rows(symbol, rows)

    def available_timeframes(self, symbol: str) -> tuple[str, ...]:
        """Producible timeframes for `symbol` (kernel ladder, never invented)."""
        from market import native_timeframe

        base = self._base_seconds(symbol)
        return native_timeframe.available_timeframes(base)

    def base_timeframe(self, symbol: str) -> str:
        """Base timeframe label (e.g. ``15m``) for `symbol`."""
        from market import native_timeframe

        base = self._base_seconds(symbol)
        return native_timeframe.name_of(base) or f"{base}s"

    @staticmethod
    def _scan_bounds(
        con: sqlite3.Connection, symbol: str
    ) -> tuple[datetime | None, datetime | None]:
        """First/last PARSEABLE stamp, so one bad row cannot poison the symbol."""
        first: datetime | None = None
        last: datetime | None = None
        try:
            for row in con.execute("SELECT candle_time FROM ohlcv ORDER BY candle_time ASC"):
                moment = _parse_stamp(row[0])
                if moment is not None:
                    first = moment
                    break
            for row in con.execute("SELECT candle_time FROM ohlcv ORDER BY candle_time DESC"):
                moment = _parse_stamp(row[0])
                if moment is not None:
                    last = moment
                    break
        except sqlite3.Error as exc:
            raise MarketDataError(
                f"{symbol} database has no readable OHLCV records: {exc}"
            ) from exc
        return first, last

    def date_range(self, symbol: str) -> tuple[str, str]:
        """Actual ``(first_date, last_date)`` history bounds for `symbol`."""
        sym_key = symbol.upper()
        path = self._db_path(symbol)
        rev = _file_rev(path)
        if rev[0] >= 0:
            with self._cache_lock:
                hit = self._date_range_cache.get(sym_key)
                if hit is not None and hit[0] == rev:
                    return hit[1]
        if not path.is_file():
            raise MarketDataError(f"No database found for symbol {symbol}")
        try:
            con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10.0)
        except sqlite3.Error as exc:
            raise MarketDataError(f"Cannot open {symbol} database: {exc}") from exc
        try:
            try:
                row = con.execute("SELECT MIN(candle_time), MAX(candle_time) FROM ohlcv").fetchone()
            except sqlite3.Error as exc:
                raise MarketDataError(
                    f"{symbol} database has no readable OHLCV records: {exc}"
                ) from exc
            if not row or row[0] is None or row[1] is None:
                raise MarketDataError(f"{symbol} database found but contains no OHLCV records")
            first, last = _parse_stamp(row[0]), _parse_stamp(row[1])
            if first is None or last is None:
                # A single malformed extreme (e.g. a "bad-stamp" row) must not
                # fail thousands of valid bars: find the parseable bounds.
                first, last = self._scan_bounds(con, symbol)
        finally:
            con.close()
        if first is None or last is None:
            raise MarketDataError(f"{symbol} database has no ordered candle timestamps")
        result = (first.strftime("%Y-%m-%d"), last.strftime("%Y-%m-%d"))
        if rev[0] >= 0:
            with self._cache_lock:
                self._date_range_cache[sym_key] = (rev, result)
        return result

    def _read_rows_before(
        self,
        symbol: str,
        cutoff_stamp: str,
        limit: int,
    ) -> list[tuple[str, float, float, float, float, int]]:
        """Indexed keyset read of validated rows strictly before ``cutoff_stamp`` ascending."""
        if limit <= 0:
            return []
        path = self._db_path(symbol)
        if not path.is_file():
            raise MarketDataError(f"No database found for symbol {symbol}")
        try:
            con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10.0)
        except sqlite3.Error as exc:
            raise MarketDataError(f"Cannot open {symbol} database: {exc}") from exc
        try:
            try:
                raw = con.execute(
                    "SELECT candle_time, open, high, low, close, volume FROM ohlcv "
                    "WHERE candle_time < ? ORDER BY candle_time DESC LIMIT ?",
                    (cutoff_stamp, int(limit)),
                ).fetchall()
            except sqlite3.Error as exc:
                raise MarketDataError(
                    f"{symbol} database has no readable OHLCV records: {exc}"
                ) from exc
        finally:
            con.close()
        from data.candle_policy import EXCLUDED_SESSIONS

        excluded_days = frozenset(day.isoformat() for day in EXCLUDED_SESSIONS)
        by_stamp: dict[str, tuple[str, float, float, float, float, int]] = {}
        for row in raw:
            stamp_raw, o, h, lo, c, v = row[0], row[1], row[2], row[3], row[4], row[5]
            if (
                isinstance(stamp_raw, str)
                and len(stamp_raw) == 19
                and stamp_raw[4] == "-"
                and stamp_raw[7] == "-"
                and stamp_raw[10] == " "
                and stamp_raw[13] == ":"
                and stamp_raw[16] == ":"
            ):
                stamp = stamp_raw
            else:
                moment = _parse_stamp(stamp_raw)
                if moment is None:
                    continue
                stamp = _format_stamp(moment)
            if stamp >= cutoff_stamp or stamp[:10] in excluded_days:
                continue
            if (
                isinstance(o, bool)
                or isinstance(h, bool)
                or isinstance(lo, bool)
                or isinstance(c, bool)
                or isinstance(v, bool)
            ):
                continue
            try:
                fo, fh, fl, fc = float(o), float(h), float(lo), float(c)
            except (TypeError, ValueError):
                continue
            if not _valid_ohlcv(fo, fh, fl, fc):
                continue
            if v is None:
                volume = 0
            else:
                try:
                    v_num = float(v)
                except (TypeError, ValueError):
                    continue
                if not math.isfinite(v_num) or v_num < 0 or v_num != int(v_num):
                    continue
                volume = int(v_num)
            if stamp not in by_stamp:
                by_stamp[stamp] = (stamp, fo, fh, fl, fc, volume)
        rows = list(by_stamp.values())
        rows.reverse()
        return rows

    def has_rows_before(self, symbol: str, cutoff_stamp: str) -> bool:
        """True iff at least one valid non-excluded OHLCV row exists before ``cutoff_stamp``.

        Raises ``MarketDataError`` on locks/IO errors so callers never treat a
        transient database failure as the beginning of history.
        """
        moment = _parse_stamp(cutoff_stamp)
        if moment is None:
            raise MarketDataError(f"Invalid history cursor for {symbol}: {cutoff_stamp!r}")
        cursor = _format_stamp(moment)
        path = self._db_path(symbol)
        if not path.is_file():
            raise MarketDataError(f"No database found for symbol {symbol}")
        from data.candle_policy import EXCLUDED_SESSIONS

        excluded_days = frozenset(day.isoformat() for day in EXCLUDED_SESSIONS)
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
        try:
            while True:
                batch = con.execute(
                    "SELECT candle_time, open, high, low, close, volume FROM ohlcv "
                    "WHERE candle_time < ? ORDER BY candle_time DESC LIMIT 64",
                    (cursor,),
                ).fetchall()
                if not batch:
                    return False
                next_cursor: str | None = None
                for row in batch:
                    raw_ts, o, h, lo, c, v = row[0], row[1], row[2], row[3], row[4], row[5]
                    ts_m = _parse_stamp(raw_ts)
                    next_cursor = str(raw_ts)
                    if ts_m is None:
                        continue
                    stamp = _format_stamp(ts_m)
                    if stamp >= cursor or stamp[:10] in excluded_days:
                        continue
                    if (
                        isinstance(o, bool)
                        or isinstance(h, bool)
                        or isinstance(lo, bool)
                        or isinstance(c, bool)
                        or isinstance(v, bool)
                    ):
                        continue
                    try:
                        fo, fh, fl, fc = float(o), float(h), float(lo), float(c)
                    except (TypeError, ValueError):
                        continue
                    if not _valid_ohlcv(fo, fh, fl, fc):
                        continue
                    if v is not None:
                        try:
                            v_num = float(v)
                        except (TypeError, ValueError):
                            continue
                        if not math.isfinite(v_num) or v_num < 0 or v_num != int(v_num):
                            continue
                    return True
                if next_cursor is None or next_cursor >= cursor:
                    return False
                cursor = next_cursor
        except sqlite3.Error as exc:
            raise MarketDataError(f"{symbol} database boundary check failed: {exc}") from exc
        finally:
            con.close()

    def history_boundary(
        self,
        symbol: str,
        timeframe: str,  # noqa: ARG002 - kept for uniform repository contract
        bars: tuple[Any, ...] | list[Any],
    ) -> tuple[bool, bool, str]:
        """Return ``(has_older, history_start_verified, history_start_time)``."""
        if not bars:
            return False, False, ""
        first_ts = str(bars[0].timestamp)
        try:
            has_older = self.has_rows_before(symbol, first_ts)
        except (MarketDataError, sqlite3.Error, OSError):
            return True, False, ""
        if has_older:
            return True, False, ""
        return False, True, first_ts

    def get_history_page(
        self,
        symbol: str,
        timeframe: str | None = None,
        *,
        before: str | None = None,
        limit: int = 2000,
    ) -> HistoryPage:
        """Load one keyset-paginated page of bars with boundary-safe aggregation.

        Uses indexed ``WHERE candle_time < ? ORDER BY candle_time DESC LIMIT ?``
        reads and trims incomplete boundary sessions/weeks only when older raw
        rows exist, so every aggregated candle matches full-history aggregation.
        """
        from market import Bar, native_aggregate, native_timeframe

        page_limit = max(1, min(10_000, int(limit)))
        if before is None or not str(before).strip():
            bars = self.get_bars(symbol, timeframe, limit=page_limit)
            has_older, verified, start_ts = self.history_boundary(
                symbol, timeframe or self.base_timeframe(symbol), bars
            )
            oldest_src = str(bars[0].timestamp) if bars else ""
            return HistoryPage(
                bars=bars,
                has_older=has_older,
                history_start_verified=verified,
                history_start_time=start_ts,
                oldest_source_ts=oldest_src,
            )
        moment = _parse_stamp(before)
        if moment is None:
            raise MarketDataError(f"Invalid history cursor for {symbol}: {before!r}")
        cursor = _format_stamp(moment)
        base = self._base_seconds(symbol)
        base_label = native_timeframe.name_of(base) or f"{base}s"
        wanted = (timeframe or "").strip() or base_label
        seconds = native_timeframe.seconds_of(wanted)
        frames = native_timeframe.available_timeframes(base)
        if seconds is None or seconds not in {
            native_timeframe.seconds_of(frame) for frame in frames
        }:
            valid = ", ".join(frames)
            raise MarketDataError(
                f"Unsupported timeframe {wanted!r} for {symbol} (available: {valid or base_label})"
            )
        sym = sys.intern(symbol.upper())
        if seconds == base:
            rows = self._read_rows_before(symbol, cursor, page_limit)
            if not rows:
                has_older = self.has_rows_before(symbol, cursor)
                return HistoryPage(
                    bars=(),
                    has_older=has_older,
                    history_start_verified=not has_older,
                    history_start_time="" if has_older else cursor,
                    oldest_source_ts=cursor,
                )
            bars = tuple(
                Bar.from_trusted(
                    symbol=sym,
                    open=o,
                    high=h,
                    low=lo,
                    close=c,
                    volume=v,
                    timestamp=stamp,
                    bar_size=wanted,
                    source="zerodha-sqlite",
                )
                for stamp, o, h, lo, c, v in rows
            )
            has_older = self.has_rows_before(symbol, rows[0][0])
            return HistoryPage(
                bars=bars,
                has_older=has_older,
                history_start_verified=not has_older,
                history_start_time="" if has_older else str(bars[0].timestamp),
                oldest_source_ts=rows[0][0],
            )
        ratio = max(1, seconds // max(1, base))
        # Extra session padding guarantees we can trim an incomplete oldest day/week.
        row_budget = min(250_000, page_limit * ratio + max(64, ratio * 8))
        raw_cursor = cursor
        rows = self._read_rows_before(symbol, raw_cursor, row_budget)
        if not rows:
            has_older = self.has_rows_before(symbol, raw_cursor)
            return HistoryPage(
                bars=(),
                has_older=has_older,
                history_start_verified=not has_older,
                history_start_time="" if has_older else cursor,
                oldest_source_ts=cursor,
            )
        has_more_raw = self.has_rows_before(symbol, rows[0][0])
        did_trim = False
        if has_more_raw:
            if seconds >= 7 * 86_400:
                first_wk = date(
                    int(rows[0][0][0:4]), int(rows[0][0][5:7]), int(rows[0][0][8:10])
                ).isocalendar()[:2]
                trimmed = [
                    r
                    for r in rows
                    if date(int(r[0][0:4]), int(r[0][5:7]), int(r[0][8:10])).isocalendar()[:2]
                    != first_wk
                ]
                if trimmed:
                    rows = trimmed
                    did_trim = True
            else:
                first_day = rows[0][0][:10]
                trimmed = [r for r in rows if r[0][:10] != first_day]
                if trimmed:
                    rows = trimmed
                    did_trim = True
        anchor = native_aggregate.session_anchor_seconds(_SESSION_ANCHOR)
        days: list[int] = []
        secs: list[int] = []
        opens: list[float] = []
        highs: list[float] = []
        lows: list[float] = []
        closes: list[float] = []
        volumes: list[float] = []
        last_day_key = ""
        last_day_ord = 0
        for stamp, o, h, lo, c, v in rows:
            dk = stamp[0:10]
            if dk != last_day_key:
                last_day_key = dk
                last_day_ord = date(int(dk[0:4]), int(dk[5:7]), int(dk[8:10])).toordinal()
            days.append(last_day_ord)
            secs.append(int(stamp[11:13]) * 3600 + int(stamp[14:16]) * 60 + int(stamp[17:19]))
            opens.append(o)
            highs.append(h)
            lows.append(lo)
            closes.append(c)
            volumes.append(float(v))
        buckets = native_aggregate.aggregate(
            days,
            secs,
            opens,
            highs,
            lows,
            closes,
            volumes,
            seconds,
            anchor,
        )
        bars_list = [self._bucket_bar(sym, wanted, seconds, anchor, b) for b in buckets]
        bars_list.sort(key=lambda bar: bar.timestamp)
        bars_list = [b for b in bars_list if str(b.timestamp) < cursor]
        if not bars_list:
            has_older = has_more_raw
            return HistoryPage(
                bars=(),
                has_older=has_older,
                history_start_verified=not has_older,
                history_start_time="" if has_older else cursor,
                oldest_source_ts=rows[0][0],
            )
        has_older = has_more_raw or did_trim
        if did_trim and not has_more_raw:
            has_older = self.has_rows_before(symbol, str(bars_list[0].timestamp))
        out = tuple(bars_list)
        return HistoryPage(
            bars=out,
            has_older=has_older,
            history_start_verified=not has_older,
            history_start_time="" if has_older else str(out[0].timestamp),
            oldest_source_ts=rows[0][0],
        )

    def get_bars(
        self,
        symbol: str,
        timeframe: str | None = None,
        limit: int | None = None,
        start: str | None = None,
        end: str | None = None,
    ):
        """Canonical bars for `symbol` as ``tuple[Bar, ...]`` ascending.

        ``timeframe=None`` returns base bars; higher multiples aggregate via
        the Rust kernel. ``limit=None`` means full history (never SQL-bound).
        Date bounds filter before aggregation (``YYYY-MM-DD``).
        """
        from market import Bar, native_aggregate, native_timeframe

        if start is not None and end is not None and start > end:
            raise MarketDataError(f"Invalid date range for {symbol}: {start} is after {end}")
        sym = sys.intern(symbol.upper())
        db_path = self._db_path(symbol)
        rev = _file_rev(db_path)
        wanted = (timeframe or "").strip()
        # Check memory + disk cache BEFORE opening SQLite for `_base_seconds`
        # so a cache hit pays zero SQLite opens. Invalid timeframes never land
        # in the cache, so misses fall through to the exact ladder check below.
        if wanted:
            cache_key: tuple | None = (sym, wanted, limit, start, end, rev) if rev[0] >= 0 else None
            if cache_key is not None:
                with self._cache_lock:
                    hit = self._bars_cache.get(cache_key)
                    if hit is not None:
                        del self._bars_cache[cache_key]
                        self._bars_cache[cache_key] = hit
                        return hit
                disk_hit = self._load_disk_bars(cache_key)
                if disk_hit is not None:
                    self._remember_bars(cache_key, disk_hit)
                    return disk_hit
            try:
                seconds = native_timeframe.seconds_of(wanted)
            except Exception as exc:
                raise MarketDataError(
                    f"Unsupported timeframe {wanted!r} for {symbol}: {exc}"
                ) from exc
            if seconds is None:
                base = self._base_seconds(symbol)
                base_label = native_timeframe.name_of(base) or f"{base}s"
                valid = ", ".join(native_timeframe.available_timeframes(base))
                raise MarketDataError(
                    f"Unsupported timeframe {wanted!r} for {symbol} "
                    f"(available: {valid or base_label})"
                )
        else:
            base = self._base_seconds(symbol)
            base_label = native_timeframe.name_of(base) or f"{base}s"
            wanted = base_label
            cache_key = (sym, wanted, limit, start, end, rev) if rev[0] >= 0 else None
            if cache_key is not None:
                with self._cache_lock:
                    hit = self._bars_cache.get(cache_key)
                    if hit is not None:
                        del self._bars_cache[cache_key]
                        self._bars_cache[cache_key] = hit
                        return hit
                disk_hit = self._load_disk_bars(cache_key)
                if disk_hit is not None:
                    self._remember_bars(cache_key, disk_hit)
                    return disk_hit
            seconds = native_timeframe.seconds_of(wanted)

        # Single-open cache miss: fetch window rows once and derive base_seconds
        # directly from them when uncached, avoiding a second SQLite open.
        prefetched_rows: list[tuple[str, float, float, float, float, int]] | None = None
        with self._cache_lock:
            base_cached = self._base_seconds_cache.get(sym)
        if base_cached is not None:
            base = base_cached
        elif start is not None or end is not None:
            prefetched_rows = self._read_rows(symbol, start, end)
            if len(prefetched_rows) >= 2:
                base = self._base_seconds_from_rows(symbol, prefetched_rows)
            else:
                base = self._base_seconds(symbol)
        elif limit is None:
            prefetched_rows = self._read_rows(symbol, None, None)
            if len(prefetched_rows) >= 2:
                base = self._base_seconds_from_rows(symbol, prefetched_rows)
            else:
                base = self._base_seconds(symbol)
        else:
            base = self._base_seconds(symbol)
        base_label = native_timeframe.name_of(base) or f"{base}s"
        frames = native_timeframe.available_timeframes(base)
        if seconds is None or seconds not in {
            native_timeframe.seconds_of(frame) for frame in frames
        }:
            valid = ", ".join(frames)
            raise MarketDataError(
                f"Unsupported timeframe {wanted!r} for {symbol} (available: {valid or base_label})"
            )
        plan = native_timeframe.fetch_plan(wanted, base, limit)
        _new = object.__new__
        _set = object.__setattr__
        if plan.plain:
            rows = (
                prefetched_rows
                if prefetched_rows is not None
                else self._read_rows(symbol, start, end, limit)
            )
            if limit is not None:
                rows = rows[-limit:]
            bars_out: list[Any] = [None] * len(rows)
            for i, (stamp, o, h, lo, c, v) in enumerate(rows):
                bar = _new(Bar)
                _set(bar, "symbol", sym)
                _set(bar, "open", o)
                _set(bar, "high", h)
                _set(bar, "low", lo)
                _set(bar, "close", c)
                _set(bar, "volume", v)
                _set(bar, "timestamp", stamp)
                _set(bar, "bar_size", wanted)
                _set(bar, "vwap", None)
                _set(bar, "trades", None)
                _set(bar, "source", "zerodha-sqlite")
                bars_out[i] = bar
            bars = tuple(bars_out)
            self._store_bars_cache(cache_key, bars)
            return bars
        if start is not None or end is not None:
            rows = (
                prefetched_rows
                if prefetched_rows is not None
                else self._read_rows(symbol, start, end)
            )
        else:
            rows = (
                prefetched_rows
                if prefetched_rows is not None
                else self._read_rows(symbol, None, None, plan.row_budget)
            )
            if plan.row_budget is not None:
                rows = rows[-plan.row_budget :]
        if not rows:
            raise MarketDataError(f"No candle data for {symbol} on {wanted} timeframe")
        anchor = native_aggregate.session_anchor_seconds(_SESSION_ANCHOR)
        days = array.array("i")
        secs = array.array("i")
        opens = array.array("d")
        highs = array.array("d")
        lows = array.array("d")
        closes = array.array("d")
        volumes = array.array("d")
        last_day_key = ""
        last_day_ord = 0
        clock_secs: dict[str, int] = {}
        for stamp, o, h, lo, c, v in rows:
            dk = stamp[:10]
            if dk != last_day_key:
                last_day_key = dk
                last_day_ord = date(int(dk[0:4]), int(dk[5:7]), int(dk[8:10])).toordinal()
            clk = stamp[11:19]
            sod = clock_secs.get(clk)
            if sod is None:
                sod = int(clk[0:2]) * 3600 + int(clk[3:5]) * 60 + int(clk[6:8])
                clock_secs[clk] = sod
            days.append(last_day_ord)
            secs.append(sod)
            opens.append(o)
            highs.append(h)
            lows.append(lo)
            closes.append(c)
            volumes.append(float(v))
        buckets = native_aggregate.aggregate(
            days,
            secs,
            opens,
            highs,
            lows,
            closes,
            volumes,
            plan.seconds,
            anchor,
        )
        tf = plan.seconds
        intraday = tf < 86_400
        bars_list: list[Any] = [None] * len(buckets)
        prev_ts = ""
        ordered = True
        for i, (day, idx, o, h, lo, c, v) in enumerate(buckets):
            day_text = _day_str(day)
            if intraday:
                text = f"{day_text} {_time_str(anchor + idx * tf)}"
            else:
                text = f"{day_text} 00:00:00"
            if ordered and text < prev_ts:
                ordered = False
            prev_ts = text
            bar = _new(Bar)
            _set(bar, "symbol", sym)
            _set(bar, "open", float(o))
            _set(bar, "high", float(h))
            _set(bar, "low", float(lo))
            _set(bar, "close", float(c))
            _set(bar, "volume", int(v))
            _set(bar, "timestamp", text)
            _set(bar, "bar_size", wanted)
            _set(bar, "vwap", None)
            _set(bar, "trades", None)
            _set(bar, "source", "zerodha-sqlite")
            bars_list[i] = bar
        if not ordered:
            bars_list.sort(key=lambda bar: bar.timestamp)
        if plan.keep_last is not None and start is None and end is None:
            bars_list = bars_list[-plan.keep_last :]
        if limit is not None:
            bars_list = bars_list[-limit:]
        if not bars_list:
            raise MarketDataError(f"No candle data for {symbol} on {wanted} timeframe")
        out = tuple(bars_list)
        self._store_bars_cache(cache_key, out)
        return out

    def _bucket_bar(self, symbol: str, label: str, tf: int, anchor: int, bucket: tuple):
        """Format one kernel bucket (domain IO; grouping math stays in Rust)."""
        from market import Bar

        day, index, o, h, lo, c, v = bucket
        if tf < 86_400:
            stamp = datetime.combine(
                date.fromordinal(int(day)),
                datetime.min.time(),
            )
            total = int(anchor) + int(index) * int(tf)
            total %= 86_400
            stamp = stamp.replace(hour=total // 3600, minute=(total % 3600) // 60)
            text = _format_stamp(stamp)
        else:
            day_text = f"{date.fromordinal(int(day)).isoformat()} 00:00:00"
            text = day_text
        bo, bh, bl, bc = float(o), float(h), float(lo), float(c)
        # Trusted: buckets aggregate rows _read_rows already validated.
        return Bar.from_trusted(
            symbol=symbol.upper(),
            open=bo,
            high=bh,
            low=bl,
            close=bc,
            volume=int(v),
            timestamp=text,
            bar_size=label,
            source="zerodha-sqlite",
        )

    def _read_tail(self, symbol: str, count: int) -> list[tuple[str, float]]:
        """Last `count` validated ``(stamp, close)`` pairs (indexed tail read)."""
        path = self._db_path(symbol)
        if not path.is_file():
            raise MarketDataError(f"No database found for symbol {symbol}")
        try:
            con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10.0)
        except sqlite3.Error as exc:
            raise MarketDataError(f"Cannot open {symbol} database: {exc}") from exc
        try:
            try:
                raw = con.execute(
                    "SELECT candle_time, open, high, low, close FROM ohlcv "
                    "ORDER BY candle_time DESC LIMIT ?",
                    (int(count),),
                ).fetchall()
            except sqlite3.Error as exc:
                raise MarketDataError(
                    f"{symbol} database has no readable OHLCV records: {exc}"
                ) from exc
        finally:
            con.close()
        from data.candle_policy import EXCLUDED_SESSIONS

        excluded_days = frozenset(day.isoformat() for day in EXCLUDED_SESSIONS)
        closes: list[tuple[str, float]] = []
        for row in reversed(raw):
            moment = _parse_stamp(row[0])
            if moment is None:
                continue
            stamp = moment.strftime(_STAMP_FORMAT)
            if stamp[:10] in excluded_days:
                continue
            if (
                isinstance(row[1], bool)
                or isinstance(row[2], bool)
                or isinstance(row[3], bool)
                or isinstance(row[4], bool)
            ):
                continue
            try:
                fo, fh, fl, fc = float(row[1]), float(row[2]), float(row[3]), float(row[4])
            except (TypeError, ValueError):
                continue
            if not _valid_ohlcv(fo, fh, fl, fc):
                continue
            closes.append((stamp, fc))
        return closes

    def _quote_cache_path(self) -> Path:
        return self._data_dir / ".quotes_cache.json"

    def _load_persisted_quote_cache(self) -> None:
        cache_file = self._quote_cache_path()
        try:
            if not cache_file.is_file():
                return
            data = json.loads(cache_file.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return
            for sym, item in data.items():
                if not isinstance(item, dict):
                    continue
                mtime = item.get("mtime")
                price = item.get("price")
                change_pct = item.get("change_pct")
                prev_close = item.get("prev_close")
                as_of = str(item.get("as_of") or "")
                raw_trend = item.get("trend")
                cached_rev = item.get("rev")
                if (
                    isinstance(cached_rev, list)
                    and len(cached_rev) == 4
                    and all(isinstance(x, int) for x in cached_rev)
                ):
                    rev_val: _DbRev | float = (
                        cached_rev[0],
                        cached_rev[1],
                        cached_rev[2],
                        cached_rev[3],
                    )
                elif isinstance(mtime, (int, float)):
                    rev_val = float(mtime)
                else:
                    rev_val = -1.0
                if isinstance(raw_trend, list) and rev_val != -1.0:
                    trend = tuple(
                        float(x)
                        for x in raw_trend
                        if isinstance(x, (int, float)) and math.isfinite(float(x))
                    )
                    self._quote_cache[sym] = (
                        rev_val,
                        Quote(
                            symbol=sym,
                            price=float(price) if isinstance(price, (int, float)) else None,
                            change_pct=float(change_pct)
                            if isinstance(change_pct, (int, float))
                            else None,
                            as_of=as_of,
                            prev_close=float(prev_close)
                            if isinstance(prev_close, (int, float))
                            else None,
                            trend=trend,
                        ),
                    )
        except Exception:
            pass

    def _save_persisted_quote_cache(self) -> None:
        cache_file = self._quote_cache_path()
        try:
            to_save = {}
            with self._cache_lock:
                for sym, (rev, q) in self._quote_cache.items():
                    to_save[sym] = {
                        "rev": list(rev) if isinstance(rev, tuple) else None,
                        "mtime": rev if isinstance(rev, (int, float)) else None,
                        "price": q.price,
                        "change_pct": q.change_pct,
                        "as_of": q.as_of,
                        "prev_close": q.prev_close,
                        "trend": list(q.trend),
                    }
            tmp = cache_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(to_save), encoding="utf-8")
            tmp.replace(cache_file)
        except Exception:
            pass

    def _ambiguous_db_reasons(self) -> dict[str, str]:
        from data.candle_store import detect_store_ambiguities

        try:
            dir_mtime_ns = self._data_dir.stat().st_mtime_ns
        except OSError:
            dir_mtime_ns = -1
        with self._cache_lock:
            cached = self._ambiguity_cache
            if cached is not None and dir_mtime_ns >= 0 and cached[0] == dir_mtime_ns:
                return cached[1]
        reasons: dict[str, str] = {}
        for issue in detect_store_ambiguities(self._data_dir):
            reasons[issue.canonical_path.upper()] = issue.reason
            for cp in issue.conflicting_paths:
                reasons[str(cp).upper()] = issue.reason
        if dir_mtime_ns >= 0:
            with self._cache_lock:
                self._ambiguity_cache = (dir_mtime_ns, reasons)
        return reasons

    def _ambiguous_db_paths(self) -> set[str]:
        return set(self._ambiguous_db_reasons().keys())

    def get_quotes(self, symbols: list[str]) -> list[Quote]:
        """Latest close + session change for each symbol (honest N/A on gaps).

        Cached per DB+WAL revision: stores only change when a download/collector
        write lands, so repeated snapshots (symbol switches) stay sub-millisecond.
        """
        ambiguous_paths = self._ambiguous_db_paths()

        quotes: list[Quote] = []
        dirty = False
        for symbol in symbols:
            with self._cache_lock:
                prev_entry = self._quote_cache.get(symbol)
            quote = self._cached_quote(symbol, ambiguous_paths=ambiguous_paths)
            with self._cache_lock:
                cur_entry = self._quote_cache.get(symbol)
            if cur_entry is not None and cur_entry != prev_entry:
                dirty = True
            quotes.append(quote if quote is not None else Quote(symbol, None, None))
        if dirty:
            self._save_persisted_quote_cache()
        return quotes

    def get_previous_close(self, symbol: str, as_of: str | None = None) -> float | None:
        """Official closing price of the previous trading day strictly before as_of (YYYY-MM-DD)."""
        from data.candle_policy import EXCLUDED_SESSIONS
        from data.candle_store import normalize_store_symbol

        try:
            clean = normalize_store_symbol(symbol)
        except ValueError:
            return None
        path = self._db_path(clean)
        if not path.is_file() and clean.endswith("-EQ"):
            bare = clean[:-3]
            if bare:
                alt = self._db_path(bare)
                if alt.is_file():
                    path = alt
        if not path.is_file():
            return None
        if not as_of:
            from broker.providers.fyers.live_market_data import _VENUE_TZ

            as_of = datetime.now(_VENUE_TZ).strftime("%Y-%m-%d")
        cutoff = f"{as_of} 00:00:00"
        excluded_days = frozenset(day.isoformat() for day in EXCLUDED_SESSIONS)
        try:
            con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
            try:
                query = (
                    "SELECT candle_time, open, high, low, close FROM ohlcv "
                    "WHERE candle_time < ? ORDER BY candle_time DESC LIMIT 32"
                )
                rows = con.execute(query, (cutoff,)).fetchall()
                for row in rows:
                    moment = _parse_stamp(row[0])
                    if moment is None:
                        continue
                    if moment.strftime("%Y-%m-%d") in excluded_days:
                        continue
                    try:
                        fo, fh, fl, fc = (
                            float(row[1]),
                            float(row[2]),
                            float(row[3]),
                            float(row[4]),
                        )
                    except (TypeError, ValueError):
                        continue
                    if _valid_ohlcv(fo, fh, fl, fc):
                        return fc
            finally:
                con.close()
        except Exception:
            return None
        return None

    def _cached_quote(
        self, symbol: str, *, ambiguous_paths: set[str] | None = None
    ) -> Quote | None:
        try:
            path = self._db_path(symbol, skip_ambiguity=ambiguous_paths is not None)
            if ambiguous_paths is not None and str(path).upper() in ambiguous_paths:
                return None
            rev = _file_rev(path)
            if rev[0] < 0:
                return None
            mtime_legacy = path.stat().st_mtime
        except (OSError, MarketDataError):
            return None
        with self._cache_lock:
            cached = self._quote_cache.get(symbol)
            if cached is not None and (cached[0] == rev or cached[0] == mtime_legacy):
                if cached[0] != rev:
                    self._quote_cache[symbol] = (rev, cached[1])
                return cached[1]
        try:
            tail = self._read_tail(symbol, 16)
        except MarketDataError:
            return None
        if not tail:
            return Quote(symbol=symbol, price=None, change_pct=None, prev_close=None)
        last_stamp, last = tail[-1][0], tail[-1][1]
        last_date = last_stamp[:10]
        prev_close = self.get_previous_close(symbol, as_of=last_date)
        change = None
        if prev_close is not None and prev_close > 0 and last is not None and last > 0:
            change = round(100.0 * (last - prev_close) / prev_close, 2)
        elif len(tail) >= 2 and tail[-2][1]:
            # Single-day fallback for test fixtures where only 1 date exists
            change = 100.0 * (last - tail[-2][1]) / abs(tail[-2][1])
            prev_close = tail[-2][1]
        trend = tuple(round(float(close), 4) for _, close in tail)
        # as_of is the store's own candle stamp: the ONLY honest label for
        # this price. It is a candle close, not a live venue tick.
        quote = Quote(
            symbol=symbol,
            price=last,
            change_pct=change,
            as_of=last_stamp,
            prev_close=prev_close,
            trend=trend,
        )
        with self._cache_lock:
            self._quote_cache[symbol] = (rev, quote)
            if len(self._quote_cache) > 2048:
                self._quote_cache.pop(next(iter(self._quote_cache)))
        return quote
