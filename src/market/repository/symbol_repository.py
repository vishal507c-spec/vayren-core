"""Symbol repository — per-symbol candle store access for the execution engine.

Restored legacy slice (tracked debt: `docs/language_retention.json`). It holds
NO market maths: base-bar detection, the timeframe ladder, bucket alignment
and aggregation are all Rust-owned and are called through the
`market.native_aggregate` / `market.native_timeframe` bridges. What lives here
is the row read (one read-only SQLite file per symbol, the store layout the
downloader writes) and the `Bar` payload construction.

The session anchor is the canonical 09:15 constant resolved THROUGH the Rust
kernel — the same anchor `app.services.market_data_service` uses for the chart
and the Lab, so all three readers bucket identically. This reader overlaps that
app-level adapter on purpose: the execution engine cannot import the app
composition root (that would be a cycle), and the Rust market store is the
migration target that removes the overlap.
"""

from __future__ import annotations

import logging
import math
import sqlite3
from datetime import date, datetime
from pathlib import Path

from market.models.bar import Bar
from market.native_aggregate import aggregate, mode, session_anchor_seconds
from market.native_timeframe import available_timeframes, fetch_plan, seconds_of
from market.repository.store_connection import read_store

logger = logging.getLogger(__name__)

_SESSION_ANCHOR = "09:15"
_DETECTION_SAMPLE = 2000
# Read-side defense matching data.candle_policy.EXCLUDED_SESSIONS exact date.
_EXCLUDED_SESSION_DATES = frozenset({"2026-12-05"})


def _normalize_store_symbol(symbol: object) -> str:
    """Resolve one NSE Equity symbol to its bare storage file key."""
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
    safe = "".join(c for c in bare if c.isalnum() or c in "-_").strip().upper()
    if not safe or safe != bare:
        raise ValueError(f"invalid symbol for store: {symbol!r}")
    return safe


class SymbolRepository:
    """Read-only candle access, one SQLite file per symbol."""

    def __init__(self, directory: str | Path) -> None:
        self._directory = Path(directory)

    @property
    def directory(self) -> Path:
        return self._directory

    # ── store access ───────────────────────────────────────────────────

    def _path(self, symbol: str) -> Path:
        """Store file for `symbol`, enforcing NSE Equity identity without collisions.

        Configured symbols arrive venue-qualified (`NSE:KAYNES`, `NSE:KAYNES-EQ`,
        `NSE:EQUITY:KAYNES`) while historical DBs are keyed as `<SYMBOL>.db`.
        Foreign exchanges (`BSE:RELIANCE`), unsupported segments, and ambiguous
        duplicate/stripped filenames fail closed.
        """
        clean = _normalize_store_symbol(symbol)
        bare = clean[:-3] if clean.endswith("-EQ") else clean
        eq_name = f"{bare}-EQ"
        stripped = "".join(c for c in bare if c.isalnum() or c == "_")
        plain_db = self._directory / f"{bare}.db"
        eq_db = self._directory / f"{eq_name}.db"
        if plain_db.is_file() and eq_db.is_file():
            raise ValueError(
                f"Ambiguous candle DB files for {clean}: {plain_db.name}, {eq_db.name}"
            )
        if stripped and stripped != bare:
            stripped_db = self._directory / f"{stripped}.db"
            if stripped_db.is_file():
                raise ValueError(f"Ambiguous candle DB files for {clean}: {stripped_db.name}")
        for prefix_db in (
            self._directory / f"NSE{bare}.db",
            self._directory / f"NSE{stripped}.db",
        ):
            if prefix_db.is_file() and clean != prefix_db.stem.upper():
                raise ValueError(
                    f"Ambiguous NSE-prefixed candle DB file for {clean}: {prefix_db.name}"
                )
        if self._directory.is_dir():
            for cand in sorted(self._directory.glob("*.db")):
                cstem = cand.stem.upper()
                if cstem in (bare, eq_name):
                    continue
                cfold = "".join(
                    c
                    for c in (cstem[:-3] if cstem.endswith("-EQ") else cstem)
                    if c.isalnum() or c == "_"
                )
                if cfold == stripped and cstem != clean:
                    raise ValueError(f"Ambiguous candle DB files for {clean}: {cand.name}")
        exact = self._directory / f"{clean}.db"
        if exact.is_file() or not clean.endswith("-EQ"):
            return exact
        if bare and plain_db.is_file():
            return plain_db
        return exact

    def list_symbols(self) -> tuple[str, ...]:
        """Every symbol with a store file, sorted (never invented)."""
        try:
            return tuple(sorted(path.stem for path in self._directory.glob("*.db")))
        except OSError as exc:
            logger.warning("Symbol discovery failed for %s: %s", self._directory, exc)
            return ()

    def store_fingerprint(self, symbol: str) -> tuple[int, int, int, int, int, int] | None:
        """Store change signal, or None when absent.

        `(mtime_ns, size, change_counter, wal_size, wal_mtime_ns, inode)`.
        Three change sources are covered because each alone has a blind spot:
        * ``(mtime_ns, size)`` can collide when a same-size rewrite lands
          inside one filesystem timestamp tick;
        * the SQLite header change counter (bytes 24..28) increments on
          direct main-file transactions but NOT on WAL commits (measured:
          it stayed constant across WAL commit and checkpoint);
        * the WAL sidecar ``(size, mtime_ns)`` moves on every WAL append and
          truncate - the same fields ``store_connection._fingerprint`` uses.
        The file index additionally separates a replaced store file. Header
        is one 28-byte read; an unreadable header yields -1, an absent WAL
        yields -1 for both WAL fields.
        """
        path = self._path(symbol)
        try:
            stat = path.stat()
        except OSError:
            return None
        change_counter = -1
        try:
            with path.open("rb") as handle:
                header = handle.read(28)
            if len(header) == 28:
                change_counter = int.from_bytes(header[24:28], "big")
        except OSError:
            logger.warning("Cannot read store header for fingerprint: %s", symbol)
        try:
            wal = Path(f"{path}-wal").stat()
            wal_size, wal_mtime_ns = wal.st_size, wal.st_mtime_ns
        except OSError:
            wal_size, wal_mtime_ns = -1, -1
        return (
            stat.st_mtime_ns,
            stat.st_size,
            change_counter,
            wal_size,
            wal_mtime_ns,
            stat.st_ino,
        )

    def _rows(
        self,
        symbol: str,
        limit: int | None = None,
        start: str | None = None,
        end: str | None = None,
    ) -> list[tuple[str, float, float, float, float, int]]:
        """Validated `(stamp, o, h, l, c, v)` rows ascending.

        The window is pushed into SQL (`candle_time` is ISO TEXT, so the bounds
        are lexicographic) and a non-positive `limit` returns nothing.
        """
        path = self._path(symbol)
        if not path.is_file():
            return []
        clauses: list[str] = []
        window: list[object] = []
        if start is not None:
            clauses.append("candle_time >= ?")
            window.append(f"{start} 00:00:00")
        if end is not None:
            clauses.append("candle_time <= ?")
            window.append(f"{end} 23:59:59")
        tail = " ORDER BY candle_time ASC"
        if limit is not None:
            if limit <= 0:
                return []
            tail = " ORDER BY candle_time DESC LIMIT ?"
            window.append(int(limit))
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        query = f"SELECT candle_time, open, high, low, close, volume FROM ohlcv{where}{tail}"
        try:
            raw = read_store(path, lambda con: con.execute(query, tuple(window)).fetchall())
        except sqlite3.Error as exc:
            logger.warning("%s: cannot read store: %s", symbol, exc)
            return []
        if limit is not None:
            raw = list(reversed(raw))
        rows: list[tuple[str, float, float, float, float, int]] = []
        for stamp, o, h, low, c, v in raw:
            stamp_str = str(stamp or "").strip()
            if len(stamp_str) < 10:
                continue
            try:
                datetime.fromisoformat(stamp_str)
            except ValueError:
                continue
            if stamp_str[:10] in _EXCLUDED_SESSION_DATES:
                continue
            if (
                isinstance(o, bool)
                or isinstance(h, bool)
                or isinstance(low, bool)
                or isinstance(c, bool)
            ):
                continue
            try:
                fo, fh, fl, fc = float(o), float(h), float(low), float(c)
            except (TypeError, ValueError):
                continue
            if not (
                math.isfinite(fo) and math.isfinite(fh) and math.isfinite(fl) and math.isfinite(fc)
            ):
                continue
            if fo <= 0 or fh <= 0 or fl <= 0 or fc <= 0 or fh < fl:
                continue
            if not (fh >= fo and fh >= fc and fh >= fl and fl <= fo and fl <= fc and fl <= fh):
                logger.warning(
                    "%s: invalid OHLC row skipped (o=%s h=%s l=%s c=%s)",
                    symbol,
                    fo,
                    fh,
                    fl,
                    fc,
                )
                continue
            if isinstance(v, bool):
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
            rows.append((stamp_str, fo, fh, fl, fc, volume))
        return rows

    # ── kernel-backed detection ────────────────────────────────────────

    def _base_seconds(self, rows: list[tuple]) -> int | None:
        """Dominant bar duration in seconds (Rust mode over real deltas)."""
        if len(rows) < 2:
            return None
        epochs: list[float] = []
        for stamp, *_ in rows:
            try:
                epochs.append(datetime.strptime(stamp[:19], "%Y-%m-%d %H:%M:%S").timestamp())
            except ValueError:
                continue
        deltas = [int(b - a) for a, b in zip(epochs, epochs[1:], strict=False) if b > a]
        if not deltas:
            return None
        base = mode(deltas)
        return int(base) if base and base > 0 else None

    def detect(self, symbol: str, sample: int = _DETECTION_SAMPLE) -> tuple[int, int] | None:
        """One-shot `(base_seconds, session_start)` for polling callers.

        Tail providers cache this per symbol and pass it back as the
        `detection` hint, so the steady state costs one bounded window read
        instead of a sample scan per poll.
        """
        rows = self._rows(symbol, sample)
        base = self._base_seconds(rows)
        if base is None:
            return None
        return base, int(session_anchor_seconds(_SESSION_ANCHOR))

    def detect_timeframes(self, symbol: str) -> tuple[str, ...]:
        """Ladder the symbol's own rows can produce (Rust ladder)."""
        base = self._base_seconds(self._rows(symbol, _DETECTION_SAMPLE))
        if base is None:
            return ()
        return available_timeframes(base)

    def date_range(self, symbol: str) -> tuple[str, str]:
        """First and last stored bar date for `symbol`."""
        last = self._rows(symbol)
        if not last:
            return ("", "")
        return (last[0][0][:10], last[-1][0][:10])

    # ── bars ───────────────────────────────────────────────────────────

    def _bars(self, symbol: str, rows: list[tuple], label: str) -> list[Bar]:
        return [
            Bar(
                symbol=symbol,
                open=o,
                high=h,
                low=low,
                close=c,
                volume=v,
                timestamp=stamp,
                bar_size=label,
                source="zerodha-sqlite",
            )
            for stamp, o, h, low, c, v in rows
        ]

    def get_candles(self, symbol: str, limit: int | None) -> list[Bar]:
        """Base-timeframe candles ascending; `limit=None` = full history."""
        rows = self._rows(symbol, limit)
        # Detect the base bar size from the same rows already fetched (the
        # newest up-to-200 of them), instead of a second database scan.
        base = self._base_seconds(rows[-200:])
        label = _label_of(base)
        if not label:
            logger.warning("%s: base bar size undetectable; returning no candles", symbol)
            return []
        return self._bars(symbol, rows, label)

    def get_candles_timeframe(
        self,
        symbol: str,
        timeframe: str,
        limit: int | None,
        start: str | None = None,
        end: str | None = None,
        detection: tuple[int, int] | None = None,
    ) -> list[Bar]:
        """Candles at `timeframe`, aggregated by the Rust kernel.

        `detection` is the cached `(base_seconds, session_start)` hint from
        :meth:`detect`; without it one bounded sample read pays for detection.
        Bounds apply to the aggregation window only, so bucket alignment never
        shifts with the window.
        """
        seconds = seconds_of(timeframe)
        if seconds is None:
            return []
        if detection is not None:
            base, anchor = detection
        else:
            detected = self.detect(symbol)
            if detected is None:
                return []
            base, anchor = detected
        frames = available_timeframes(base)
        if seconds not in {seconds_of(frame) for frame in frames}:
            # Server-authoritative ladder (Rust `available_timeframes`): only
            # the base duration itself and its whole multiples are servable.
            # A finer request must NOT come back as base rows wearing the
            # requested label (the 2026-10-18 "3m"-against-30m relabel), and a
            # non-aligned multiple would be bucket-approximated — refuse both.
            logger.warning(
                "%s: timeframe %s is not servable from the %ss base; returning no candles",
                symbol,
                timeframe,
                base,
            )
            return []
        plan = fetch_plan(timeframe, base, limit)
        if plan.plain:
            rows = self._rows(symbol, limit, start, end)
            return self._bars(symbol, rows, timeframe)
        rows = self._rows(symbol, plan.row_budget, start, end)
        if not rows:
            return []
        days: list[int] = []
        secs: list[int] = []
        for stamp, *_ in rows:
            days.append(date(int(stamp[0:4]), int(stamp[5:7]), int(stamp[8:10])).toordinal())
            secs.append(int(stamp[11:13]) * 3600 + int(stamp[14:16]) * 60 + int(stamp[17:19]))
        buckets = aggregate(
            days,
            secs,
            [r[1] for r in rows],
            [r[2] for r in rows],
            [r[3] for r in rows],
            [r[4] for r in rows],
            [float(r[5]) for r in rows],
            plan.seconds,
            anchor,
        )
        bars: list[Bar] = []
        for day, index, o, h, low, c, v in buckets:
            total = (int(anchor) + int(index) * int(plan.seconds)) % 86_400
            stamp = datetime.combine(date.fromordinal(int(day)), datetime.min.time())
            stamp = stamp.replace(
                hour=total // 3600,
                minute=(total % 3600) // 60,
                second=total % 60,
            )
            bars.append(
                Bar(
                    symbol=symbol,
                    open=float(o),
                    high=float(h),
                    low=float(low),
                    close=float(c),
                    volume=int(v),
                    timestamp=stamp.strftime("%Y-%m-%d %H:%M:%S"),
                    bar_size=timeframe,
                    source="zerodha-sqlite",
                )
            )
        bars.sort(key=lambda bar: bar.timestamp)
        if plan.keep_last is not None:
            bars = bars[-plan.keep_last :]
        if limit is not None:
            bars = bars[-limit:]
        return bars


def _label_of(base_seconds: int | None) -> str:
    if not base_seconds:
        return ""
    from market.native_timeframe import name_of

    return name_of(base_seconds) or f"{base_seconds}s"


__all__ = ["SymbolRepository"]
