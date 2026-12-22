"""Durable local state, worker lock, and DB-identity evidence for candle sync v2.

Additive sidecar storage only: the existing ``candle_recovery_state.json`` and
local CandleDB files remain the source of truth. The state database records
per-symbol/timeframe cursors, pending candle identities/revisions, an ACK
outbox for idempotent retries, and DB identity evidence so stale verification
checkpoints can be invalidated after restore/replace/modify events.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import sqlite3
import threading
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from data.candle_policy import VENUE_TZ
from data.candle_store import (
    BASE_STORE_INTERVAL,
    release_advisory_file_lock,
    try_advisory_file_lock,
)

SYNC_V2_ENV = "VAYREN_CANDLE_SYNC_V2"
SYNC_TIMEFRAME = BASE_STORE_INTERVAL
DEFAULT_WORKER_LOCK_TIMEOUT_S = 0.0

logger = logging.getLogger(__name__)

_V2_STATE_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sync_checkpoints (
    symbol           TEXT NOT NULL,
    timeframe        TEXT NOT NULL DEFAULT '15m',
    last_event_id    INTEGER NOT NULL DEFAULT 0,
    last_local_stamp TEXT NOT NULL DEFAULT '',
    last_acked_stamp TEXT NOT NULL DEFAULT '',
    db_identity      TEXT NOT NULL DEFAULT '',
    identity_valid   INTEGER NOT NULL DEFAULT 1,
    identity_note    TEXT NOT NULL DEFAULT '',
    updated_at       TEXT NOT NULL,
    PRIMARY KEY (symbol, timeframe)
);
CREATE TABLE IF NOT EXISTS pending_candles (
    symbol      TEXT NOT NULL,
    timeframe   TEXT NOT NULL DEFAULT '15m',
    candle_time TEXT NOT NULL,
    open        REAL NOT NULL,
    high        REAL NOT NULL,
    low         REAL NOT NULL,
    close       REAL NOT NULL,
    volume      INTEGER NOT NULL,
    event_id    INTEGER NOT NULL DEFAULT 0,
    revision    INTEGER NOT NULL DEFAULT 1,
    source      TEXT NOT NULL DEFAULT '',
    state       TEXT NOT NULL DEFAULT 'PENDING',
    detail      TEXT NOT NULL DEFAULT '',
    batch_id    TEXT NOT NULL DEFAULT '',
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (symbol, timeframe, candle_time)
);
CREATE INDEX IF NOT EXISTS idx_v2_pending_state
    ON pending_candles (state, symbol, candle_time);
CREATE TABLE IF NOT EXISTS ack_outbox (
    batch_id      TEXT PRIMARY KEY,
    digest        TEXT NOT NULL,
    items_json    TEXT NOT NULL,
    state         TEXT NOT NULL DEFAULT 'PENDING',
    response_json TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS symbol_health (
    symbol               TEXT PRIMARY KEY,
    last_success_at      TEXT NOT NULL DEFAULT '',
    last_error           TEXT NOT NULL DEFAULT '',
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    updated_at           TEXT NOT NULL
);
"""

_PROCESS_LOCKS_GUARD = threading.Lock()
_PROCESS_LOCKS: dict[str, threading.Lock] = {}


def candle_sync_v2_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Feature flag: new event-driven sync is OFF unless explicitly enabled."""
    source = os.environ if env is None else env
    raw = str(source.get(SYNC_V2_ENV, "") or "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def v2_state_path(data_dir: str | Path) -> Path:
    return Path(data_dir) / "live" / "candle_sync_v2_state.db"


def v2_status_path(data_dir: str | Path) -> Path:
    return Path(data_dir) / "live" / "candle_sync_v2_status.json"


def sync_worker_lock_path(data_dir: str | Path) -> Path:
    return Path(data_dir) / "live" / "candle_sync_worker.lock"


def _now_iso(now_ist: datetime | None = None) -> str:
    if now_ist is None:
        return datetime.now(VENUE_TZ).replace(tzinfo=None).isoformat()
    if now_ist.tzinfo is not None:
        return now_ist.astimezone(VENUE_TZ).replace(tzinfo=None).isoformat()
    return now_ist.isoformat()


class SyncWorkerLockBusy(RuntimeError):  # noqa: N818
    """Raised when another local sync worker (old or v2) owns the lock."""


class SyncWorkerLock:
    """Non-blocking process + OS advisory lock shared by old and v2 workers."""

    def __init__(self, data_dir: str | Path, owner: str = "candle-sync") -> None:
        self._root = Path(data_dir).resolve()
        self._owner = str(owner or "candle-sync")
        self._key = str(self._root)
        self._process_lock: threading.Lock | None = None
        self._fh: Any = None
        self._acquired = False

    def acquire(self) -> bool:
        if self._acquired:
            return True
        self._root.mkdir(parents=True, exist_ok=True)
        live_dir = self._root / "live"
        live_dir.mkdir(parents=True, exist_ok=True)
        with _PROCESS_LOCKS_GUARD:
            proc_lock = _PROCESS_LOCKS.setdefault(self._key, threading.Lock())
        if not proc_lock.acquire(blocking=False):
            return False
        fh: Any = None
        try:
            lock_path = sync_worker_lock_path(self._root)
            fh = open(lock_path, "a+b")  # noqa: SIM115
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"\0")
                fh.flush()
            if not try_advisory_file_lock(fh):
                fh.close()
                proc_lock.release()
                return False
            with contextlib.suppress(OSError, ValueError):
                meta = {
                    "pid": os.getpid(),
                    "owner": self._owner,
                    "acquired_at": _now_iso(),
                }
                (self._root / "live" / "candle_sync_worker.meta.json").write_text(
                    json.dumps(meta), encoding="utf-8"
                )
        except Exception:
            if fh is not None:
                with contextlib.suppress(Exception):
                    fh.close()
            proc_lock.release()
            raise
        self._process_lock = proc_lock
        self._fh = fh
        self._acquired = True
        return True

    def release(self) -> None:
        if not self._acquired:
            return
        self._acquired = False
        fh, self._fh = self._fh, None
        if fh is not None:
            with contextlib.suppress(Exception):
                release_advisory_file_lock(fh)
            with contextlib.suppress(Exception):
                fh.close()
        proc_lock, self._process_lock = self._process_lock, None
        if proc_lock is not None:
            with contextlib.suppress(Exception):
                proc_lock.release()

    def __enter__(self) -> SyncWorkerLock:
        if not self.acquire():
            raise SyncWorkerLockBusy(f"Another candle sync worker is active for {self._root}")
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


def sync_worker_lock(data_dir: str | Path, *, owner: str = "candle-sync") -> SyncWorkerLock:
    return SyncWorkerLock(data_dir, owner=owner)


def try_acquire_sync_worker_lock(
    data_dir: str | Path, *, owner: str = "candle-sync"
) -> SyncWorkerLock | None:
    lock = SyncWorkerLock(data_dir, owner=owner)
    return lock if lock.acquire() else None


def db_stat_identity(db_path: str | Path) -> dict[str, Any]:
    """Lightweight filesystem identity for one symbol DB (main + WAL sidecar)."""
    path = Path(db_path)
    out: dict[str, Any] = {"path": str(path)}
    for label, candidate in (
        ("db", path),
        ("wal", Path(f"{path}-wal")),
        ("shm", Path(f"{path}-shm")),
    ):
        try:
            st = candidate.stat()
            out[label] = {
                "exists": True,
                "size": int(st.st_size),
                "mtime_ns": int(st.st_mtime_ns),
            }
        except OSError:
            out[label] = {"exists": False, "size": 0, "mtime_ns": 0}
    return out


def _row_fingerprint(
    candle_time: Any,
    o: Any,
    h: Any,
    low: Any,
    c: Any,
    v: Any,
) -> int:
    """Stable 64-bit fingerprint of one OHLCV row (content evidence)."""
    payload = f"{candle_time}|{float(o)!r}|{float(h)!r}|{float(low)!r}|{float(c)!r}|{int(v)}"
    return int.from_bytes(hashlib.blake2b(payload.encode("utf-8"), digest_size=8).digest(), "big")


def compute_db_identity(db_path: str | Path) -> dict[str, Any]:
    """Full evidence identity: file stats + SQLite schema/row-count/watermarks."""
    path = Path(db_path)
    identity = db_stat_identity(path)
    identity["exists"] = path.is_file()
    identity["schema_version"] = 0
    identity["row_count"] = 0
    identity["min_stamp"] = ""
    identity["max_stamp"] = ""
    identity["xor_hash"] = ""
    identity["error"] = ""
    if not path.is_file():
        return identity
    con: sqlite3.Connection | None = None
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10.0)
        identity["schema_version"] = int(con.execute("PRAGMA schema_version").fetchone()[0] or 0)
        has_ohlcv = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ohlcv'"
        ).fetchone()
        if has_ohlcv:
            row = con.execute(
                "SELECT COUNT(*), MIN(candle_time), MAX(candle_time) FROM ohlcv"
            ).fetchone()
            if row:
                identity["row_count"] = int(row[0] or 0)
                identity["min_stamp"] = str(row[1] or "")
                identity["max_stamp"] = str(row[2] or "")
            # Order-independent content digest: detects modified values and
            # missing internal candles even when count/bounds are unchanged.
            xor_hash = 0
            for ts, o, h, low, c, v in con.execute(
                "SELECT candle_time, open, high, low, close, volume FROM ohlcv"
            ):
                xor_hash ^= _row_fingerprint(ts, o, h, low, c, v)
            identity["xor_hash"] = f"{xor_hash:016x}"
    except sqlite3.Error as exc:
        identity["error"] = str(exc)
    finally:
        if con is not None:
            with contextlib.suppress(Exception):
                con.close()
    return identity


def identity_json(identity: Mapping[str, Any]) -> str:
    return json.dumps(dict(identity), sort_keys=True, separators=(",", ":"))


def identity_stat_changed(stored_json: str, current_stat: Mapping[str, Any]) -> bool:
    """Return True when the stored DB identity is absent or filesystem stats moved."""
    if not str(stored_json or "").strip():
        return True
    try:
        stored = json.loads(stored_json)
    except (TypeError, ValueError):
        return True
    if not isinstance(stored, dict):
        return True
    return any(stored.get(key) != current_stat.get(key) for key in ("path", "db", "wal"))


def merge_identity_after_write(
    stored_json: str,
    db_path: str | Path,
    *,
    inserted: int = 0,
    stamps: Sequence[str] = (),
    inserted_rows: Sequence[Mapping[str, Any]] = (),
) -> str:
    """Update identity evidence after our own verified local write."""
    try:
        base = json.loads(stored_json) if str(stored_json or "").strip() else {}
    except (TypeError, ValueError):
        base = {}
    if not isinstance(base, dict):
        base = {}
    base.update(db_stat_identity(db_path))
    base["exists"] = Path(db_path).is_file()
    if inserted > 0:
        base["row_count"] = int(base.get("row_count") or 0) + int(inserted)
        clean_stamps = [str(s) for s in stamps if str(s)]
        if clean_stamps:
            lo, hi = min(clean_stamps), max(clean_stamps)
            cur_min = str(base.get("min_stamp") or "")
            cur_max = str(base.get("max_stamp") or "")
            base["min_stamp"] = min(cur_min, lo) if cur_min else lo
            base["max_stamp"] = max(cur_max, hi) if cur_max else hi
        # Keep the content digest accurate incrementally for inserted rows so a
        # later full check does not mistake our own write for external change.
        stored_xor = str(base.get("xor_hash") or "")
        if stored_xor and inserted_rows:
            xor_hash = int(stored_xor, 16)
            for row in inserted_rows:
                xor_hash ^= _row_fingerprint(
                    row.get("candle_time"),
                    row.get("open"),
                    row.get("high"),
                    row.get("low"),
                    row.get("close"),
                    row.get("volume"),
                )
            base["xor_hash"] = f"{xor_hash:016x}"
    return json.dumps(base, sort_keys=True, separators=(",", ":"))


def merge_identity_stat(stored_json: str, db_path: str | Path) -> str:
    """Refresh only filesystem stat evidence after our own verified write."""
    try:
        base = json.loads(stored_json) if str(stored_json or "").strip() else {}
    except (TypeError, ValueError):
        base = {}
    if not isinstance(base, dict):
        base = {}
    base.update(db_stat_identity(db_path))
    return json.dumps(base, sort_keys=True, separators=(",", ":"))


class CandleSyncV2State:
    """SQLite-backed durable checkpoint/pending/ACK-outbox store."""

    def __init__(self, data_dir: str | Path) -> None:
        self._dir = Path(data_dir)
        (self._dir / "live").mkdir(parents=True, exist_ok=True)
        self._path = v2_state_path(self._dir)
        self._lock = threading.RLock()
        try:
            self._ensure_schema()
        except sqlite3.DatabaseError:
            # Corrupt sidecar state must never block candle sync: quarantine
            # the bad file and rebuild. Cursors reset to 0, so events replay
            # and writes stay idempotent (verified candles are never overwritten).
            quarantine = self._path.with_name(
                f"{self._path.name}.corrupt-{datetime.now(VENUE_TZ).strftime('%Y%m%d%H%M%S')}"
            )
            with contextlib.suppress(OSError):
                self._path.replace(quarantine)
            for suffix in ("-wal", "-shm"):
                with contextlib.suppress(OSError):
                    Path(f"{self._path}{suffix}").replace(Path(f"{quarantine}{suffix}"))
            logger.warning("Corrupt candle sync state quarantined to %s; rebuilding", quarantine)
            self._ensure_schema()

    @property
    def path(self) -> Path:
        return self._path

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(str(self._path), timeout=20.0)
        try:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA synchronous=FULL")
            con.execute("PRAGMA busy_timeout=20000")
        except Exception:
            # Never leak an open handle on a corrupt/incompatible state file:
            # the recovery path must be able to quarantine and rebuild it.
            with contextlib.suppress(Exception):
                con.close()
            raise
        return con

    def _ensure_schema(self) -> None:
        with self._lock:
            con = self._connect()
            try:
                con.executescript(_V2_STATE_SCHEMA)
                con.commit()
            finally:
                con.close()

    def close(self) -> None:
        # Connections are short-lived per operation; nothing persistent to close.
        return

    def _query(self, sql: str, params: Sequence[Any] = ()) -> list[tuple[Any, ...]]:
        with self._lock:
            con = self._connect()
            try:
                return list(con.execute(sql, params).fetchall())
            finally:
                con.close()

    def _execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        with self._lock:
            con = self._connect()
            try:
                with con:
                    cur = con.execute(sql, params)
                    return int(cur.rowcount or 0)
            finally:
                con.close()

    def meta_get(self, key: str, default: str = "") -> str:
        rows = self._query("SELECT value FROM meta WHERE key = ?", (str(key),))
        return str(rows[0][0]) if rows else default

    def meta_set(self, key: str, value: str) -> None:
        self._execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(key), str(value)),
        )

    def get_checkpoint(self, symbol: str, timeframe: str = SYNC_TIMEFRAME) -> dict[str, Any]:
        rows = self._query(
            "SELECT symbol, timeframe, last_event_id, last_local_stamp, "
            "last_acked_stamp, db_identity, identity_valid, identity_note, updated_at "
            "FROM sync_checkpoints WHERE symbol = ? AND timeframe = ?",
            (str(symbol).upper(), timeframe),
        )
        if not rows:
            return {
                "symbol": str(symbol).upper(),
                "timeframe": timeframe,
                "last_event_id": 0,
                "last_local_stamp": "",
                "last_acked_stamp": "",
                "db_identity": "",
                "identity_valid": True,
                "identity_note": "",
                "updated_at": "",
            }
        r = rows[0]
        return {
            "symbol": str(r[0]),
            "timeframe": str(r[1]),
            "last_event_id": int(r[2] or 0),
            "last_local_stamp": str(r[3] or ""),
            "last_acked_stamp": str(r[4] or ""),
            "db_identity": str(r[5] or ""),
            "identity_valid": bool(r[6]),
            "identity_note": str(r[7] or ""),
            "updated_at": str(r[8] or ""),
        }

    def get_cursor(self, symbol: str, timeframe: str = SYNC_TIMEFRAME) -> int:
        return int(self.get_checkpoint(symbol, timeframe).get("last_event_id") or 0)

    def set_cursor(
        self,
        symbol: str,
        event_id: int,
        *,
        timeframe: str = SYNC_TIMEFRAME,
        now_iso: str | None = None,
    ) -> None:
        stamp = now_iso or _now_iso()
        self._execute(
            "INSERT INTO sync_checkpoints "
            "(symbol, timeframe, last_event_id, updated_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(symbol, timeframe) DO UPDATE SET "
            "last_event_id = MAX(sync_checkpoints.last_event_id, excluded.last_event_id), "
            "updated_at = excluded.updated_at",
            (str(symbol).upper(), timeframe, max(0, int(event_id)), stamp),
        )

    def update_checkpoint(
        self,
        symbol: str,
        *,
        timeframe: str = SYNC_TIMEFRAME,
        last_event_id: int | None = None,
        last_local_stamp: str | None = None,
        last_acked_stamp: str | None = None,
        db_identity: str | None = None,
        identity_valid: bool | None = None,
        identity_note: str | None = None,
        now_iso: str | None = None,
    ) -> None:
        cur = self.get_checkpoint(symbol, timeframe)
        stamp = now_iso or _now_iso()
        event_id = (
            max(int(cur["last_event_id"]), int(last_event_id))
            if last_event_id is not None
            else int(cur["last_event_id"])
        )
        local_stamp = (
            max(str(cur["last_local_stamp"]), str(last_local_stamp))
            if last_local_stamp is not None
            else str(cur["last_local_stamp"])
        )
        acked_stamp = (
            max(str(cur["last_acked_stamp"]), str(last_acked_stamp))
            if last_acked_stamp is not None
            else str(cur["last_acked_stamp"])
        )
        self._execute(
            "INSERT INTO sync_checkpoints "
            "(symbol, timeframe, last_event_id, last_local_stamp, last_acked_stamp, "
            "db_identity, identity_valid, identity_note, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(symbol, timeframe) DO UPDATE SET "
            "last_event_id = excluded.last_event_id, "
            "last_local_stamp = excluded.last_local_stamp, "
            "last_acked_stamp = excluded.last_acked_stamp, "
            "db_identity = excluded.db_identity, "
            "identity_valid = excluded.identity_valid, "
            "identity_note = excluded.identity_note, "
            "updated_at = excluded.updated_at",
            (
                str(symbol).upper(),
                timeframe,
                event_id,
                local_stamp,
                acked_stamp,
                str(cur["db_identity"] if db_identity is None else db_identity),
                int(
                    bool(cur["identity_valid"]) if identity_valid is None else bool(identity_valid)
                ),
                str(cur["identity_note"] if identity_note is None else identity_note),
                stamp,
            ),
        )

    def invalidate_identity(
        self,
        symbol: str,
        note: str,
        *,
        timeframe: str = SYNC_TIMEFRAME,
        now_iso: str | None = None,
    ) -> None:
        """Invalidate stale checkpoints: reset event cursor and require fresh evidence."""
        stamp = now_iso or _now_iso()
        self._execute(
            "INSERT INTO sync_checkpoints "
            "(symbol, timeframe, last_event_id, db_identity, identity_valid, "
            "identity_note, updated_at) VALUES (?, ?, 0, '', 0, ?, ?) "
            "ON CONFLICT(symbol, timeframe) DO UPDATE SET "
            "last_event_id = 0, db_identity = '', identity_valid = 0, "
            "identity_note = excluded.identity_note, updated_at = excluded.updated_at",
            (str(symbol).upper(), timeframe, str(note), stamp),
        )

    def record_pending_row(
        self,
        row: Mapping[str, Any],
        *,
        state: str = "PENDING",
        detail: str = "",
        batch_id: str = "",
        timeframe: str = SYNC_TIMEFRAME,
        now_iso: str | None = None,
    ) -> None:
        symbol = str(row.get("symbol") or "").upper()
        candle_time = str(row.get("candle_time") or "")
        if not symbol or not candle_time:
            return
        stamp = now_iso or _now_iso()
        existing = self.get_pending(symbol, candle_time, timeframe)
        next_state = state
        next_detail = detail
        next_batch = batch_id
        if existing is not None:
            same_revision = int(existing.get("revision") or 0) == int(row.get("revision") or 1)
            if same_revision and str(existing.get("state") or "") in (
                "CONFLICT",
                "REJECTED",
                "VERIFIED",
                "ACKED",
            ):
                next_state = str(existing["state"])
                next_detail = str(existing.get("detail") or detail)
                next_batch = str(existing.get("batch_id") or batch_id)
        event_id = max(
            int(existing.get("event_id") or 0) if existing else 0,
            int(row.get("event_id") or 0),
        )
        self._execute(
            "INSERT INTO pending_candles "
            "(symbol, timeframe, candle_time, open, high, low, close, volume, "
            "event_id, revision, source, state, detail, batch_id, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(symbol, timeframe, candle_time) DO UPDATE SET "
            "open = excluded.open, high = excluded.high, low = excluded.low, "
            "close = excluded.close, volume = excluded.volume, "
            "event_id = MAX(pending_candles.event_id, excluded.event_id), "
            "revision = excluded.revision, source = excluded.source, "
            "state = excluded.state, detail = excluded.detail, "
            "batch_id = excluded.batch_id, updated_at = excluded.updated_at",
            (
                symbol,
                timeframe,
                candle_time,
                float(row.get("open") or 0.0),
                float(row.get("high") or 0.0),
                float(row.get("low") or 0.0),
                float(row.get("close") or 0.0),
                int(row.get("volume") or 0),
                event_id,
                max(1, int(row.get("revision") or 1)),
                str(row.get("source") or ""),
                next_state,
                next_detail,
                next_batch,
                stamp,
            ),
        )

    def pending_states_for(
        self,
        rows: Sequence[Mapping[str, Any]],
        *,
        timeframe: str = SYNC_TIMEFRAME,
    ) -> dict[tuple[str, str], tuple[int, str]]:
        """Return pre-existing (revision, state) for the given candle identities."""
        pairs: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for row in rows:
            sym = str(row.get("symbol") or "").upper()
            ts = str(row.get("candle_time") or "")
            if not sym or not ts or (sym, ts) in seen:
                continue
            seen.add((sym, ts))
            pairs.append((sym, ts))
        out: dict[tuple[str, str], tuple[int, str]] = {}
        if not pairs:
            return out
        with self._lock:
            con = self._connect()
            try:
                for idx in range(0, len(pairs), 400):
                    chunk = pairs[idx : idx + 400]
                    values = ",".join("(?,?)" for _ in chunk)
                    params: list[Any] = []
                    for sym, ts in chunk:
                        params.extend([sym, ts])
                    params.append(str(timeframe))
                    rows_db = con.execute(
                        f"WITH r(symbol, candle_time) AS (VALUES {values}) "
                        "SELECT p.symbol, p.candle_time, p.revision, p.state "
                        "FROM pending_candles p JOIN r ON p.symbol = r.symbol "
                        "AND p.candle_time = r.candle_time WHERE p.timeframe = ?",
                        params,
                    ).fetchall()
                    for sym, ts, rev, state in rows_db:
                        out[(str(sym).upper(), str(ts))] = (
                            max(1, int(rev or 1)),
                            str(state or "PENDING"),
                        )
            finally:
                con.close()
        return out

    def record_pending_rows(
        self,
        rows: Sequence[Mapping[str, Any]],
        *,
        state: str = "PENDING",
        detail: str = "",
        batch_id: str = "",
        timeframe: str = SYNC_TIMEFRAME,
        now_iso: str | None = None,
    ) -> int:
        """Batch durable pending-row insert/update in one transaction."""
        stamp = now_iso or _now_iso()
        params: list[tuple[Any, ...]] = []
        for row in rows:
            symbol = str(row.get("symbol") or "").upper()
            candle_time = str(row.get("candle_time") or "")
            if not symbol or not candle_time:
                continue
            params.append(
                (
                    symbol,
                    timeframe,
                    candle_time,
                    float(row.get("open") or 0.0),
                    float(row.get("high") or 0.0),
                    float(row.get("low") or 0.0),
                    float(row.get("close") or 0.0),
                    int(row.get("volume") or 0),
                    max(0, int(row.get("event_id") or 0)),
                    max(1, int(row.get("revision") or 1)),
                    str(row.get("source") or ""),
                    str(state),
                    str(detail),
                    str(batch_id),
                    stamp,
                )
            )
        if not params:
            return 0
        sql = (
            "INSERT INTO pending_candles "
            "(symbol, timeframe, candle_time, open, high, low, close, volume, "
            "event_id, revision, source, state, detail, batch_id, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(symbol, timeframe, candle_time) DO UPDATE SET "
            "open = excluded.open, high = excluded.high, low = excluded.low, "
            "close = excluded.close, volume = excluded.volume, "
            "event_id = MAX(pending_candles.event_id, excluded.event_id), "
            "revision = excluded.revision, source = excluded.source, "
            "state = CASE WHEN excluded.revision = pending_candles.revision AND "
            "pending_candles.state IN ('CONFLICT','REJECTED','VERIFIED','ACKED') "
            "THEN pending_candles.state ELSE excluded.state END, "
            "detail = CASE WHEN excluded.revision = pending_candles.revision AND "
            "pending_candles.state IN ('CONFLICT','REJECTED','VERIFIED','ACKED') "
            "THEN pending_candles.detail ELSE excluded.detail END, "
            "batch_id = CASE WHEN excluded.revision = pending_candles.revision AND "
            "pending_candles.state IN ('CONFLICT','REJECTED','VERIFIED','ACKED') "
            "THEN pending_candles.batch_id ELSE excluded.batch_id END, "
            "updated_at = excluded.updated_at"
        )
        with self._lock:
            con = self._connect()
            try:
                with con:
                    con.executemany(sql, params)
            finally:
                con.close()
        return len(params)

    def mark_pending_many(
        self,
        items: Sequence[Mapping[str, Any]],
        state: str,
        *,
        detail: str = "",
        batch_id: str = "",
        timeframe: str = SYNC_TIMEFRAME,
        now_iso: str | None = None,
    ) -> int:
        """Batch state transition for pending rows in one transaction."""
        stamp = now_iso or _now_iso()
        params: list[tuple[Any, ...]] = []
        for item in items:
            symbol = str(item.get("symbol") or "").upper()
            candle_time = str(item.get("candle_time") or "")
            if not symbol or not candle_time:
                continue
            params.append(
                (str(state), str(detail), str(batch_id), stamp, symbol, timeframe, candle_time)
            )
        if not params:
            return 0
        with self._lock:
            con = self._connect()
            try:
                with con:
                    con.executemany(
                        "UPDATE pending_candles SET state = ?, detail = ?, batch_id = ?, "
                        "updated_at = ? WHERE symbol = ? AND timeframe = ? AND candle_time = ?",
                        params,
                    )
            finally:
                con.close()
        return len(params)

    def update_checkpoints_batch(
        self,
        updates: Sequence[Mapping[str, Any]],
        *,
        timeframe: str = SYNC_TIMEFRAME,
        now_iso: str | None = None,
    ) -> None:
        """Batch durable checkpoint updates in one transaction."""
        stamp = now_iso or _now_iso()
        params: list[tuple[Any, ...]] = []
        for item in updates:
            symbol = str(item.get("symbol") or "").upper()
            if not symbol:
                continue
            params.append(
                (
                    symbol,
                    timeframe,
                    max(0, int(item.get("event_id") or 0)),
                    str(item.get("local_stamp") or ""),
                    str(item.get("acked_stamp") or ""),
                    str(item.get("db_identity") or ""),
                    int(bool(item.get("identity_valid", True))),
                    str(item.get("identity_note") or ""),
                    stamp,
                )
            )
        if not params:
            return
        sql = (
            "INSERT INTO sync_checkpoints "
            "(symbol, timeframe, last_event_id, last_local_stamp, last_acked_stamp, "
            "db_identity, identity_valid, identity_note, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(symbol, timeframe) DO UPDATE SET "
            "last_event_id = MAX(sync_checkpoints.last_event_id, excluded.last_event_id), "
            "last_local_stamp = MAX(sync_checkpoints.last_local_stamp, excluded.last_local_stamp), "
            "last_acked_stamp = MAX(sync_checkpoints.last_acked_stamp, excluded.last_acked_stamp), "
            "db_identity = CASE WHEN excluded.db_identity != '' "
            "THEN excluded.db_identity ELSE sync_checkpoints.db_identity END, "
            "identity_valid = excluded.identity_valid, "
            "identity_note = excluded.identity_note, "
            "updated_at = excluded.updated_at"
        )
        with self._lock:
            con = self._connect()
            try:
                with con:
                    con.executemany(sql, params)
            finally:
                con.close()

    def get_checkpoints_batch(
        self,
        symbols: Sequence[str],
        *,
        timeframe: str = SYNC_TIMEFRAME,
    ) -> dict[str, dict[str, Any]]:
        """Fetch checkpoint rows for many symbols in one read connection."""
        clean = sorted({str(s or "").upper() for s in symbols if str(s or "").strip()})
        out: dict[str, dict[str, Any]] = {}
        if not clean:
            return out
        with self._lock:
            con = self._connect()
            try:
                for start in range(0, len(clean), 400):
                    chunk = clean[start : start + 400]
                    ph = ",".join("?" for _ in chunk)
                    rows = con.execute(
                        "SELECT symbol, timeframe, last_event_id, last_local_stamp, "
                        "last_acked_stamp, db_identity, identity_valid, identity_note, "
                        "updated_at FROM sync_checkpoints "
                        f"WHERE timeframe = ? AND symbol IN ({ph})",
                        [str(timeframe), *chunk],
                    ).fetchall()
                    for r in rows:
                        sym = str(r[0]).upper()
                        out[sym] = {
                            "symbol": sym,
                            "timeframe": str(r[1]),
                            "last_event_id": int(r[2] or 0),
                            "last_local_stamp": str(r[3] or ""),
                            "last_acked_stamp": str(r[4] or ""),
                            "db_identity": str(r[5] or ""),
                            "identity_valid": bool(r[6]),
                            "identity_note": str(r[7] or ""),
                            "updated_at": str(r[8] or ""),
                        }
            finally:
                con.close()
        return out

    def update_acked_stamps_batch(
        self,
        stamps_by_symbol: Mapping[str, str],
        *,
        timeframe: str = SYNC_TIMEFRAME,
        now_iso: str | None = None,
    ) -> None:
        """Update only last_acked_stamp; never alters cursor or DB identity evidence."""
        stamp = now_iso or _now_iso()
        params = [
            (str(sym).upper(), timeframe, str(ts or ""), stamp)
            for sym, ts in stamps_by_symbol.items()
            if str(sym or "").strip()
        ]
        if not params:
            return
        with self._lock:
            con = self._connect()
            try:
                with con:
                    con.executemany(
                        "UPDATE sync_checkpoints SET "
                        "last_acked_stamp = MAX(last_acked_stamp, ?), updated_at = ? "
                        "WHERE symbol = ? AND timeframe = ?",
                        [(ts, stamp, sym, tf) for sym, tf, ts, _ in params],
                    )
            finally:
                con.close()

    def update_symbol_health_batch(
        self,
        *,
        successes: Sequence[tuple[str, str]] = (),
        errors: Sequence[tuple[str, str]] = (),
        now_iso: str | None = None,
    ) -> None:
        """Batch symbol health upserts in one durable transaction."""
        stamp = now_iso or _now_iso()
        success_params = [
            (str(sym).upper(), max("", str(stamp_value or "")), stamp)
            for sym, stamp_value in successes
            if str(sym or "").strip()
        ]
        error_params = [
            (str(sym).upper(), str(err or "")[:500], stamp)
            for sym, err in errors
            if str(sym or "").strip()
        ]
        if not success_params and not error_params:
            return
        with self._lock:
            con = self._connect()
            try:
                with con:
                    if success_params:
                        con.executemany(
                            "INSERT INTO symbol_health "
                            "(symbol, last_success_at, last_error, consecutive_failures, "
                            "updated_at) VALUES (?, ?, '', 0, ?) "
                            "ON CONFLICT(symbol) DO UPDATE SET "
                            "last_success_at = MAX(symbol_health.last_success_at, "
                            "excluded.last_success_at), "
                            "last_error = '', consecutive_failures = 0, "
                            "updated_at = excluded.updated_at",
                            success_params,
                        )
                    if error_params:
                        con.executemany(
                            "INSERT INTO symbol_health "
                            "(symbol, last_success_at, last_error, consecutive_failures, "
                            "updated_at) VALUES (?, '', ?, 1, ?) "
                            "ON CONFLICT(symbol) DO UPDATE SET "
                            "last_error = excluded.last_error, "
                            "consecutive_failures = symbol_health.consecutive_failures + 1, "
                            "updated_at = excluded.updated_at",
                            error_params,
                        )
            finally:
                con.close()

    def get_pending(
        self,
        symbol: str,
        candle_time: str,
        timeframe: str = SYNC_TIMEFRAME,
    ) -> dict[str, Any] | None:
        rows = self._query(
            "SELECT symbol, timeframe, candle_time, open, high, low, close, volume, "
            "event_id, revision, source, state, detail, batch_id, updated_at "
            "FROM pending_candles WHERE symbol = ? AND timeframe = ? AND candle_time = ?",
            (str(symbol).upper(), timeframe, str(candle_time)),
        )
        if not rows:
            return None
        return self._pending_from_row(rows[0])

    @staticmethod
    def _pending_from_row(r: Sequence[Any]) -> dict[str, Any]:
        return {
            "symbol": str(r[0]),
            "timeframe": str(r[1]),
            "candle_time": str(r[2]),
            "open": float(r[3]),
            "high": float(r[4]),
            "low": float(r[5]),
            "close": float(r[6]),
            "volume": int(r[7]),
            "event_id": int(r[8] or 0),
            "revision": int(r[9] or 1),
            "source": str(r[10] or ""),
            "state": str(r[11] or "PENDING"),
            "detail": str(r[12] or ""),
            "batch_id": str(r[13] or ""),
            "updated_at": str(r[14] or ""),
        }

    def list_pending(
        self,
        states: Sequence[str] | None = None,
        *,
        symbol: str | None = None,
        timeframe: str = SYNC_TIMEFRAME,
    ) -> list[dict[str, Any]]:
        sql = (
            "SELECT symbol, timeframe, candle_time, open, high, low, close, volume, "
            "event_id, revision, source, state, detail, batch_id, updated_at "
            "FROM pending_candles WHERE timeframe = ?"
        )
        params: list[Any] = [timeframe]
        if states:
            marks = ",".join("?" for _ in states)
            sql += f" AND state IN ({marks})"
            params.extend(str(s) for s in states)
        if symbol:
            sql += " AND symbol = ?"
            params.append(str(symbol).upper())
        sql += " ORDER BY symbol ASC, candle_time ASC"
        return [self._pending_from_row(r) for r in self._query(sql, params)]

    def mark_pending(
        self,
        symbol: str,
        candle_time: str,
        state: str,
        *,
        detail: str = "",
        batch_id: str = "",
        timeframe: str = SYNC_TIMEFRAME,
        now_iso: str | None = None,
    ) -> None:
        self._execute(
            "UPDATE pending_candles SET state = ?, detail = ?, batch_id = ?, "
            "updated_at = ? WHERE symbol = ? AND timeframe = ? AND candle_time = ?",
            (
                str(state),
                str(detail),
                str(batch_id),
                now_iso or _now_iso(),
                str(symbol).upper(),
                timeframe,
                str(candle_time),
            ),
        )

    def delete_pending(
        self,
        symbol: str,
        candle_time: str,
        *,
        timeframe: str = SYNC_TIMEFRAME,
    ) -> None:
        self._execute(
            "DELETE FROM pending_candles WHERE symbol = ? AND timeframe = ? AND candle_time = ?",
            (str(symbol).upper(), timeframe, str(candle_time)),
        )

    @staticmethod
    def _batch_digest(items: Sequence[Mapping[str, Any]]) -> str:
        canonical: list[tuple[str, str, int]] = []
        for item in items:
            canonical.append(
                (
                    str(item.get("symbol") or "").upper(),
                    str(item.get("candle_time") or ""),
                    max(1, int(item.get("revision") or 1)),
                )
            )
        canonical.sort()
        raw = json.dumps(canonical, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    def create_outbox_batch(
        self,
        batch_id: str,
        items: Sequence[Mapping[str, Any]],
        *,
        now_iso: str | None = None,
    ) -> dict[str, Any]:
        stamp = now_iso or _now_iso()
        clean = [
            {
                "symbol": str(i.get("symbol") or "").upper(),
                "candle_time": str(i.get("candle_time") or ""),
                "revision": max(1, int(i.get("revision") or 1)),
                "event_id": int(i.get("event_id") or 0),
            }
            for i in items
        ]
        digest = self._batch_digest(clean)
        self._execute(
            "INSERT OR IGNORE INTO ack_outbox "
            "(batch_id, digest, items_json, state, response_json, created_at, updated_at) "
            "VALUES (?, ?, ?, 'PENDING', '', ?, ?)",
            (
                str(batch_id),
                digest,
                json.dumps(clean, separators=(",", ":")),
                stamp,
                stamp,
            ),
        )
        return self.get_outbox_batch(batch_id) or {}

    def get_outbox_batch(self, batch_id: str) -> dict[str, Any] | None:
        rows = self._query(
            "SELECT batch_id, digest, items_json, state, response_json, created_at, "
            "updated_at FROM ack_outbox WHERE batch_id = ?",
            (str(batch_id),),
        )
        if not rows:
            return None
        r = rows[0]
        try:
            items = json.loads(str(r[2] or "[]"))
        except ValueError:
            items = []
        try:
            response = json.loads(str(r[4] or "{}"))
        except ValueError:
            response = {}
        return {
            "batch_id": str(r[0]),
            "digest": str(r[1]),
            "items": items if isinstance(items, list) else [],
            "state": str(r[3]),
            "response": response if isinstance(response, dict) else {},
            "created_at": str(r[5]),
            "updated_at": str(r[6]),
        }

    def list_outbox_pending(self) -> list[dict[str, Any]]:
        rows = self._query(
            "SELECT batch_id FROM ack_outbox WHERE state = 'PENDING' ORDER BY created_at ASC"
        )
        out: list[dict[str, Any]] = []
        for (batch_id,) in rows:
            item = self.get_outbox_batch(str(batch_id))
            if item is not None:
                out.append(item)
        return out

    def finish_outbox_batch(
        self,
        batch_id: str,
        *,
        state: str,
        response: Mapping[str, Any] | None = None,
        now_iso: str | None = None,
    ) -> None:
        self._execute(
            "UPDATE ack_outbox SET state = ?, response_json = ?, updated_at = ? WHERE batch_id = ?",
            (
                str(state),
                json.dumps(dict(response or {}), default=str),
                now_iso or _now_iso(),
                str(batch_id),
            ),
        )

    def record_symbol_success(self, symbol: str, stamp: str, *, now_iso: str | None = None) -> None:
        self._execute(
            "INSERT INTO symbol_health "
            "(symbol, last_success_at, last_error, consecutive_failures, updated_at) "
            "VALUES (?, ?, '', 0, ?) "
            "ON CONFLICT(symbol) DO UPDATE SET last_success_at = excluded.last_success_at, "
            "last_error = '', consecutive_failures = 0, updated_at = excluded.updated_at",
            (
                str(symbol).upper(),
                max("", str(stamp or "")),
                now_iso or _now_iso(),
            ),
        )

    def record_symbol_error(self, symbol: str, error: str, *, now_iso: str | None = None) -> None:
        self._execute(
            "INSERT INTO symbol_health "
            "(symbol, last_success_at, last_error, consecutive_failures, updated_at) "
            "VALUES (?, '', ?, 1, ?) "
            "ON CONFLICT(symbol) DO UPDATE SET last_error = excluded.last_error, "
            "consecutive_failures = symbol_health.consecutive_failures + 1, "
            "updated_at = excluded.updated_at",
            (str(symbol).upper(), str(error)[:500], now_iso or _now_iso()),
        )

    def symbol_health(self, symbol: str) -> dict[str, Any]:
        rows = self._query(
            "SELECT symbol, last_success_at, last_error, consecutive_failures, updated_at "
            "FROM symbol_health WHERE symbol = ?",
            (str(symbol).upper(),),
        )
        if not rows:
            return {
                "symbol": str(symbol).upper(),
                "last_success_at": "",
                "last_error": "",
                "consecutive_failures": 0,
                "updated_at": "",
            }
        r = rows[0]
        return {
            "symbol": str(r[0]),
            "last_success_at": str(r[1] or ""),
            "last_error": str(r[2] or ""),
            "consecutive_failures": int(r[3] or 0),
            "updated_at": str(r[4] or ""),
        }

    def symbol_errors(self) -> dict[str, str]:
        rows = self._query(
            "SELECT symbol, last_error FROM symbol_health "
            "WHERE last_error != '' ORDER BY symbol ASC"
        )
        return {str(r[0]): str(r[1]) for r in rows}

    def snapshot(self) -> dict[str, Any]:
        pending_counts: dict[str, int] = {}
        for state, count in self._query(
            "SELECT state, COUNT(*) FROM pending_candles GROUP BY state"
        ):
            pending_counts[str(state)] = int(count or 0)
        outbox_pending = int(
            self._query("SELECT COUNT(*) FROM ack_outbox WHERE state = 'PENDING'")[0][0] or 0
        )
        invalid_identities = int(
            self._query("SELECT COUNT(*) FROM sync_checkpoints WHERE identity_valid = 0")[0][0] or 0
        )
        checkpoints = int(self._query("SELECT COUNT(*) FROM sync_checkpoints")[0][0] or 0)
        return {
            "state_db": str(self._path),
            "pending_by_state": pending_counts,
            "ack_outbox_pending": outbox_pending,
            "invalid_identity_checkpoints": invalid_identities,
            "checkpoint_count": checkpoints,
            "symbol_errors": self.symbol_errors(),
        }


__all__ = [
    "SYNC_TIMEFRAME",
    "SYNC_V2_ENV",
    "CandleSyncV2State",
    "SyncWorkerLock",
    "SyncWorkerLockBusy",
    "candle_sync_v2_enabled",
    "compute_db_identity",
    "db_stat_identity",
    "identity_json",
    "identity_stat_changed",
    "merge_identity_after_write",
    "merge_identity_stat",
    "sync_worker_lock",
    "sync_worker_lock_path",
    "try_acquire_sync_worker_lock",
    "v2_state_path",
    "v2_status_path",
]
