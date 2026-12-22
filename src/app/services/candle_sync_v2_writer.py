"""Optimized, separate local writer for event-driven EC2 candle sync v2.

Design goals:
* bounded reusable SQLite connections per symbol DB (no open/close per batch);
* efficient batched compare/insert/verify in one short per-symbol transaction;
* minimal lock duration (global ``store_write_lock`` held only for the commit);
* durability before ACK (``synchronous=FULL`` + commit + actual read-back);
* never silently overwrite verified candles: differing rows are conflicts and
  are never acknowledged as verified; zero-volume rows are preserved exactly.
"""

from __future__ import annotations

import contextlib
import logging
import sqlite3
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from app.services.candle_reconciliation_service import append_mismatch_event
from app.services.ec2_candle_buffer_service import (
    append_quarantine_records,
    parse_candle_timestamp_ist,
    validate_and_partition_15m_candles,
)
from data.candle_policy import VENUE_TZ
from data.candle_store import (
    BASE_STORE_INTERVAL,
    StoreWriteLockBusyError,
    detect_symbol_ambiguity,
    inspect_store_interval,
    invalidate_store_interval_cache,
    store_path,
    store_write_lock,
)

logger = logging.getLogger(__name__)

_OHLCV_DDL = """
CREATE TABLE IF NOT EXISTS ohlcv (
    candle_time  TEXT PRIMARY KEY,
    open         REAL    NOT NULL,
    high         REAL    NOT NULL,
    low          REAL    NOT NULL,
    close        REAL    NOT NULL,
    volume       INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ct ON ohlcv (candle_time);
CREATE TABLE IF NOT EXISTS non_trading (
    date_str       TEXT    NOT NULL,
    interval       TEXT    NOT NULL,
    confirmed_at   TEXT    NOT NULL,
    reason         TEXT    NOT NULL DEFAULT 'API_CONFIRMED_NO_DATA',
    before_count   INTEGER,
    expected_count INTEGER,
    PRIMARY KEY (date_str, interval)
);
CREATE TABLE IF NOT EXISTS history_boundaries (
    boundary_type TEXT PRIMARY KEY,
    boundary_date TEXT NOT NULL,
    verified      INTEGER NOT NULL DEFAULT 1,
    verified_at   TEXT NOT NULL
);
"""


@dataclass(frozen=True)
class WriteOutcome:
    """Result of one symbol batch write/verify attempt."""

    symbol: str
    inserted: int = 0
    identical: int = 0
    verified_rows: tuple[dict[str, Any], ...] = ()
    conflicts: tuple[dict[str, Any], ...] = ()
    rejected: tuple[dict[str, Any], ...] = ()
    error: str = ""
    lock_seconds: float = 0.0
    commit_seconds: float = 0.0
    verify_seconds: float = 0.0
    query_seconds: float = 0.0


def _to_naive_ist(now_ist: datetime | None) -> datetime:
    if now_ist is None:
        return datetime.now(VENUE_TZ).replace(tzinfo=None)
    if now_ist.tzinfo is not None:
        return now_ist.astimezone(VENUE_TZ).replace(tzinfo=None)
    return now_ist


def _ohlcv_equal(
    a: tuple[float, float, float, float, int],
    b: tuple[float, float, float, float, int],
) -> bool:
    return (
        abs(a[0] - b[0]) <= 1e-6
        and abs(a[1] - b[1]) <= 1e-6
        and abs(a[2] - b[2]) <= 1e-6
        and abs(a[3] - b[3]) <= 1e-6
        and int(a[4]) == int(b[4])
    )


class CandleSyncV2Writer:
    """Bounded-pool, short-lock, verify-before-ACK local SQLite writer."""

    def __init__(
        self,
        data_dir: str | Path,
        *,
        max_connections: int = 64,
        busy_timeout_s: float = 15.0,
        quarantine_path: str | Path | None = None,
        security_category: str | None = None,
        fault_hook: Callable[[str, Mapping[str, Any]], None] | None = None,
    ) -> None:
        self._dir = Path(data_dir)
        self._dir.mkdir(parents=True, exist_ok=True)
        self._max_connections = max(1, int(max_connections))
        self._busy_timeout_s = max(0.1, float(busy_timeout_s))
        self._quarantine_path = (
            Path(quarantine_path)
            if quarantine_path is not None
            else self._dir / "live" / "candle_collector_quarantine.jsonl"
        )
        self._security_category = security_category
        self._fault_hook = fault_hook
        self._pool: OrderedDict[str, sqlite3.Connection] = OrderedDict()
        self._pool_lock = threading.RLock()
        self._writable_cache: dict[str, tuple[str, bool, str]] = {}
        self._closed = False

    def close(self) -> None:
        with self._pool_lock:
            self._closed = True
            conns = list(self._pool.values())
            self._pool.clear()
        for con in conns:
            with contextlib.suppress(Exception):
                con.close()

    def _hook(self, stage: str, payload: Mapping[str, Any]) -> None:
        if self._fault_hook is not None:
            self._fault_hook(stage, payload)

    def _open_conn(self, db_path: Path) -> sqlite3.Connection:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(
            str(db_path),
            timeout=self._busy_timeout_s,
            isolation_level=None,
        )
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=FULL")
        con.execute(f"PRAGMA busy_timeout={int(self._busy_timeout_s * 1000)}")
        # Bounded page cache: 64 pooled connections must not cost 128 MiB RSS.
        con.execute("PRAGMA cache_size=-512")
        self._ensure_schema(con)
        return con

    def _get_conn(self, db_path: Path) -> sqlite3.Connection:
        key = str(db_path)
        with self._pool_lock:
            if self._closed:
                raise RuntimeError("CandleSyncV2Writer is closed")
            existing = self._pool.get(key)
            if existing is not None:
                self._pool.move_to_end(key)
                return existing
            con = self._open_conn(db_path)
            self._pool[key] = con
            while len(self._pool) > self._max_connections:
                _old_key, old_con = self._pool.popitem(last=False)
                with contextlib.suppress(Exception):
                    old_con.close()
            return con

    def _drop_conn(self, db_path: Path) -> None:
        with self._pool_lock:
            con = self._pool.pop(str(db_path), None)
        if con is not None:
            with contextlib.suppress(Exception):
                con.close()

    def _check_writable(self, db_path: Path) -> tuple[bool, str]:
        if not db_path.is_file():
            return True, ""
        try:
            st = db_path.stat()
            stat_key = f"{st.st_size}:{st.st_mtime_ns}"
        except OSError as exc:
            return False, f"Local DB stat failed: {exc}"
        key = str(db_path)
        cached = self._writable_cache.get(key)
        if cached is not None and cached[0] == stat_key:
            return cached[1], cached[2]
        try:
            rep = inspect_store_interval(db_path)
        except Exception as exc:  # noqa: BLE001
            return False, f"Store interval inspection failed: {exc}"
        self._writable_cache[key] = (stat_key, bool(rep.writable), str(rep.reason))
        return bool(rep.writable), str(rep.reason)

    def _refresh_writable_cache_after_own_write(self, db_path: Path) -> None:
        with contextlib.suppress(OSError):
            st = db_path.stat()
            stat_key = f"{st.st_size}:{st.st_mtime_ns}"
            prev = self._writable_cache.get(str(db_path))
            if prev is not None:
                self._writable_cache[str(db_path)] = (stat_key, prev[1], prev[2])
            else:
                self._writable_cache[str(db_path)] = (stat_key, True, "")

    @staticmethod
    def _ensure_schema(con: sqlite3.Connection) -> None:
        con.executescript(_OHLCV_DDL)

    @staticmethod
    def _existing_rows(
        con: sqlite3.Connection,
        stamps: Sequence[str],
    ) -> dict[str, tuple[float, float, float, float, int]]:
        out: dict[str, tuple[float, float, float, float, int]] = {}
        for idx in range(0, len(stamps), 500):
            batch = stamps[idx : idx + 500]
            marks = ",".join("?" for _ in batch)
            try:
                rows = con.execute(
                    f"SELECT candle_time, open, high, low, close, volume "
                    f"FROM ohlcv WHERE candle_time IN ({marks})",
                    batch,
                ).fetchall()
            except sqlite3.OperationalError as exc:
                if "no such table" in str(exc).lower():
                    return {}
                raise
            for ts, o, h, low, c, v in rows:
                out[str(ts)] = (
                    float(o),
                    float(h),
                    float(low),
                    float(c),
                    int(v),
                )
        return out

    def write_symbol_rows(
        self,
        symbol: str,
        rows: Sequence[Mapping[str, Any]],
        *,
        now_naive: datetime | None = None,
        source_label: str = "ec2_delta",
    ) -> WriteOutcome:
        """Validate, compare, insert missing, commit, then read-back verify."""
        sym = str(symbol or "").strip().upper()
        now_dt = _to_naive_ist(now_naive)
        detected_at = now_dt.isoformat()
        if not sym or not rows:
            return WriteOutcome(symbol=sym)

        ambig = detect_symbol_ambiguity(self._dir, sym)
        if ambig is not None:
            return WriteOutcome(symbol=sym, error=ambig.reason)

        db_path = store_path(self._dir, sym)
        writable, reason = self._check_writable(db_path)
        if not writable:
            return WriteOutcome(symbol=sym, error=reason)

        meta_by_stamp: dict[str, dict[str, Any]] = {}
        conflicts: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        dedup_inputs: list[dict[str, Any]] = []
        seen_values: dict[str, tuple[float, float, float, float, int]] = {}
        for raw in rows:
            if not isinstance(raw, Mapping):
                rejected.append(
                    {
                        "symbol": sym,
                        "candle_time": "",
                        "reason": "malformed_row",
                        "event_id": 0,
                        "revision": 1,
                        "source": "",
                    }
                )
                continue
            stamp_raw = str(raw.get("candle_time") or raw.get("date") or "").strip()
            parsed = parse_candle_timestamp_ist(stamp_raw)
            stamp = parsed.strftime("%Y-%m-%d %H:%M:%S") if parsed is not None else stamp_raw
            try:
                vals = (
                    float(raw["open"]),
                    float(raw["high"]),
                    float(raw["low"]),
                    float(raw["close"]),
                    int(float(raw["volume"])),
                )
            except (KeyError, TypeError, ValueError):
                rejected.append(
                    {
                        "symbol": sym,
                        "candle_time": stamp,
                        "reason": "malformed_ohlcv",
                        "event_id": int(raw.get("event_id") or 0),
                        "revision": int(raw.get("revision") or 1),
                        "source": str(raw.get("source") or ""),
                    }
                )
                continue
            clean = {
                "symbol": sym,
                "candle_time": stamp,
                "open": vals[0],
                "high": vals[1],
                "low": vals[2],
                "close": vals[3],
                "volume": vals[4],
            }
            prev = seen_values.get(stamp)
            if prev is not None:
                if not _ohlcv_equal(prev, vals):
                    conflicts.append(
                        {
                            "symbol": sym,
                            "candle_time": stamp,
                            "reason": "duplicate_conflicting_rows_in_batch",
                            "event_id": int(raw.get("event_id") or 0),
                            "revision": int(raw.get("revision") or 1),
                            "source": str(raw.get("source") or ""),
                        }
                    )
                    meta_by_stamp.pop(stamp, None)
                continue
            seen_values[stamp] = vals
            dedup_inputs.append(clean)
            meta_by_stamp[stamp] = {
                "event_id": int(raw.get("event_id") or 0),
                "revision": max(1, int(raw.get("revision") or 1)),
                "source": str(raw.get("source") or ""),
            }
        if conflicts:
            conflict_stamps = {str(c["candle_time"]) for c in conflicts}
            dedup_inputs = [r for r in dedup_inputs if str(r["candle_time"]) not in conflict_stamps]

        batch = validate_and_partition_15m_candles(
            sym,
            dedup_inputs,
            now_ist=now_dt,
            security_category=self._security_category,
            provider="FYERS",
        )
        if batch.quarantined:
            append_quarantine_records(self._quarantine_path, batch.quarantined)
            for q in batch.quarantined:
                rejected.append(
                    {
                        "symbol": sym,
                        "candle_time": str(q.raw_stamp or ""),
                        "reason": str(q.reason or "quarantined"),
                        "event_id": int(
                            (meta_by_stamp.get(str(q.raw_stamp)) or {}).get("event_id") or 0
                        ),
                        "revision": int(
                            (meta_by_stamp.get(str(q.raw_stamp)) or {}).get("revision") or 1
                        ),
                        "source": str(
                            (meta_by_stamp.get(str(q.raw_stamp)) or {}).get("source") or ""
                        ),
                    }
                )
        valid_rows = list(batch.valid_rows)
        if not valid_rows:
            return WriteOutcome(
                symbol=sym,
                conflicts=tuple(conflicts),
                rejected=tuple(rejected),
            )

        try:
            con = self._get_conn(db_path)
        except Exception as exc:  # noqa: BLE001
            return WriteOutcome(
                symbol=sym,
                conflicts=tuple(conflicts),
                rejected=tuple(rejected),
                error=f"Local DB open failed: {exc}",
            )
        query_t0 = time.perf_counter()
        try:
            existing = (
                self._existing_rows(con, [r.candle_time for r in valid_rows])
                if db_path.is_file()
                else {}
            )
        except Exception as exc:  # noqa: BLE001
            self._drop_conn(db_path)
            return WriteOutcome(
                symbol=sym,
                conflicts=tuple(conflicts),
                rejected=tuple(rejected),
                error=f"Local DB read failed: {exc}",
                query_seconds=time.perf_counter() - query_t0,
            )
        query_seconds = time.perf_counter() - query_t0

        to_insert: list[Any] = []
        identical: list[Any] = []
        conflict_rows: list[tuple[Any, tuple[float, float, float, float, int]]] = []
        for row in valid_rows:
            cur = existing.get(row.candle_time)
            incoming = (
                float(row.open),
                float(row.high),
                float(row.low),
                float(row.close),
                int(row.volume),
            )
            if cur is None:
                to_insert.append(row)
            elif _ohlcv_equal(cur, incoming):
                identical.append(row)
            else:
                conflict_rows.append((row, cur))

        for row, cur in conflict_rows:
            meta = meta_by_stamp.get(row.candle_time) or {}
            rec = {
                "detected_at": detected_at,
                "symbol": sym,
                "candle_time": row.candle_time,
                "interval": BASE_STORE_INTERVAL,
                "source": source_label,
                "action": "CONFLICT_KEPT_LOCAL",
                "resolved": False,
                "manual_review_required": True,
                "local": {"o": cur[0], "h": cur[1], "l": cur[2], "c": cur[3], "v": cur[4]},
                "incoming": {
                    "o": row.open,
                    "h": row.high,
                    "l": row.low,
                    "c": row.close,
                    "v": row.volume,
                },
                "reason": "Local verified candle differs from EC2 delta; kept local",
            }
            with contextlib.suppress(Exception):
                append_mismatch_event(self._dir, sym, rec, deduplicate=True)
            conflicts.append(
                {
                    **rec,
                    "event_id": int(meta.get("event_id") or 0),
                    "revision": int(meta.get("revision") or 1),
                    "source": str(meta.get("source") or ""),
                }
            )

        inserted = 0
        lock_seconds = 0.0
        commit_seconds = 0.0
        error = ""
        insert_stamps = [r.candle_time for r in to_insert]
        if to_insert:
            lock_t0 = time.perf_counter()
            try:
                with store_write_lock(
                    self._dir,
                    owner="local-candle-sync-v2",
                    timeout_s=0.0,
                ):
                    lock_seconds = time.perf_counter() - lock_t0
                    commit_t0 = time.perf_counter()
                    committed = False
                    try:
                        con.execute("BEGIN IMMEDIATE")
                        before = con.total_changes
                        con.executemany(
                            "INSERT OR IGNORE INTO ohlcv "
                            "(candle_time, open, high, low, close, volume) "
                            "VALUES (?, ?, ?, ?, ?, ?)",
                            [
                                (
                                    r.candle_time,
                                    float(r.open),
                                    float(r.high),
                                    float(r.low),
                                    float(r.close),
                                    int(r.volume),
                                )
                                for r in to_insert
                            ],
                        )
                        inserted = con.total_changes - before
                        if inserted > 0:
                            con.execute(
                                "INSERT OR IGNORE INTO history_boundaries "
                                "(boundary_type, boundary_date, verified, verified_at) "
                                "VALUES ('CHECKPOINT_15m', 'base_15m', 0, ?)",
                                (detected_at,),
                            )
                        self._hook(
                            "before_commit",
                            {
                                "symbol": sym,
                                "db_path": str(db_path),
                                "inserted": inserted,
                                "stamps": insert_stamps,
                            },
                        )
                        con.commit()
                        committed = True
                        commit_seconds = time.perf_counter() - commit_t0
                        self._hook(
                            "after_commit",
                            {
                                "symbol": sym,
                                "db_path": str(db_path),
                                "inserted": inserted,
                                "stamps": insert_stamps,
                            },
                        )
                    except BaseException as exc:
                        with contextlib.suppress(Exception):
                            con.rollback()
                        if not committed:
                            inserted = 0
                        commit_seconds = time.perf_counter() - commit_t0
                        if not isinstance(exc, Exception):
                            self._drop_conn(db_path)
                        raise
            except StoreWriteLockBusyError as exc:
                lock_seconds = time.perf_counter() - lock_t0
                error = str(exc)
            except sqlite3.OperationalError as exc:
                lock_seconds = time.perf_counter() - lock_t0
                error = f"Local DB commit failed: {exc}"
                self._drop_conn(db_path)
            except Exception as exc:  # noqa: BLE001
                lock_seconds = time.perf_counter() - lock_t0
                error = f"Local DB commit failed: {exc}"
                self._drop_conn(db_path)
            if inserted > 0 and not error:
                with contextlib.suppress(Exception):
                    invalidate_store_interval_cache(db_path)
                self._refresh_writable_cache_after_own_write(db_path)

        verify_t0 = time.perf_counter()
        candidate_rows = [*to_insert, *identical]
        verified_rows: list[dict[str, Any]] = []
        if candidate_rows and not error:
            try:
                if error or con is None:
                    con = self._get_conn(db_path)
                actual = self._existing_rows(con, [r.candle_time for r in candidate_rows])
            except Exception as exc:  # noqa: BLE001
                error = f"Local DB read-back verification failed: {exc}"
                self._drop_conn(db_path)
                actual = {}
            if not error:
                self._hook(
                    "during_verify",
                    {"symbol": sym, "db_path": str(db_path), "stamps": insert_stamps},
                )
                insert_stamp_set = set(insert_stamps)
                for row in candidate_rows:
                    got = actual.get(row.candle_time)
                    expected = (
                        float(row.open),
                        float(row.high),
                        float(row.low),
                        float(row.close),
                        int(row.volume),
                    )
                    meta = meta_by_stamp.get(row.candle_time) or {}
                    if got is not None and _ohlcv_equal(got, expected):
                        verified_rows.append(
                            {
                                "symbol": sym,
                                "candle_time": row.candle_time,
                                "open": expected[0],
                                "high": expected[1],
                                "low": expected[2],
                                "close": expected[3],
                                "volume": expected[4],
                                "event_id": int(meta.get("event_id") or 0),
                                "revision": int(meta.get("revision") or 1),
                                "source": str(meta.get("source") or ""),
                                "status": (
                                    "inserted"
                                    if row.candle_time in insert_stamp_set
                                    else "identical"
                                ),
                            }
                        )
                    else:
                        rec = {
                            "detected_at": detected_at,
                            "symbol": sym,
                            "candle_time": row.candle_time,
                            "interval": BASE_STORE_INTERVAL,
                            "source": source_label,
                            "action": "CONFLICT_KEPT_LOCAL",
                            "resolved": False,
                            "manual_review_required": True,
                            "local": (
                                {
                                    "o": got[0],
                                    "h": got[1],
                                    "l": got[2],
                                    "c": got[3],
                                    "v": got[4],
                                }
                                if got is not None
                                else {}
                            ),
                            "incoming": {
                                "o": expected[0],
                                "h": expected[1],
                                "l": expected[2],
                                "c": expected[3],
                                "v": expected[4],
                            },
                            "reason": "Read-back verification mismatch after commit",
                        }
                        with contextlib.suppress(Exception):
                            append_mismatch_event(self._dir, sym, rec, deduplicate=True)
                        conflicts.append(
                            {
                                **rec,
                                "event_id": int(meta.get("event_id") or 0),
                                "revision": int(meta.get("revision") or 1),
                                "source": str(meta.get("source") or ""),
                            }
                        )
        verify_seconds = time.perf_counter() - verify_t0
        return WriteOutcome(
            symbol=sym,
            inserted=inserted,
            identical=len(identical),
            verified_rows=tuple(verified_rows),
            conflicts=tuple(conflicts),
            rejected=tuple(rejected),
            error=error,
            lock_seconds=lock_seconds,
            commit_seconds=commit_seconds,
            verify_seconds=verify_seconds,
            query_seconds=query_seconds,
        )


__all__ = ["CandleSyncV2Writer", "WriteOutcome"]
