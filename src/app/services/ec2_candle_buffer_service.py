"""EC2 temporary 15m closed-candle buffer & subscription coordinator.

Runs on the broker-connected EC2 host when the user's PC is offline or closed:
* persists the user's selected NSE symbols + versioned subscription across restarts;
* collects ONLY validated, closed ``15m`` candles for subscribed symbols using
  shared ``data.candle_store`` / ``data.settings`` / ``data.candle_policy`` rules;
* stores rows temporarily in a bounded SQLite buffer until the local Windows PC
  commits, verifies, and explicitly ACKs each ``(symbol, candle_time)`` batch;
* NEVER deletes unacknowledged candles automatically; if storage pressure remains
  after pruning already-ACKed rows, transitions to ``STORAGE_BLOCKED`` with an
  explicit alert and FYERS 366-day recovery plan.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import shutil
import sqlite3
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from app.services.live_universe_authority import (
    NON_AUTHORITATIVE_CLIENT_SOURCES,
    STATE_AUTHORITATIVE,
    STATE_CORRUPT_CONFIG,
    STATE_OVER_CAPACITY,
    STATE_VALID_EMPTY,
    max_live_universe_capacity,
    resolve_live_universe,
)
from data.candle_policy import VENUE_TZ, is_excluded
from data.candle_store import (
    BASE_STORE_INTERVAL,
    BASE_STORE_SECONDS,
    allowed_closed_15m_slots_for_day,
    expected_closed_15m_slots_for_day,
    is_nse_trading_day,
    is_valid_15m_ohlcv_row,
    normalize_store_symbol,
    validate_base_write_interval,
)
from data.settings import special_session_status

logger = logging.getLogger(__name__)

# Measured empirically on SQLite buffer schema (candle_buffer + PK + unacked indexes):
# 22 stocks x 10d (5,500 rows) = 1,081,344 B (196.61 B/row, 105.60 KB/day).
# 700 stocks x 1d (17,500 rows) = 3,416,064 B (195.20 B/row, 3.26 MB/day).
MEASURED_BUFFER_BYTES_PER_ROW = 197
FYERS_15M_MAX_LOOKBACK_DAYS = 366
FYERS_15M_MAX_REQUEST_SPAN_DAYS = 99
SAFE_CHUNK_SPAN_DAYS = 60

DEFAULT_MIN_FREE_DISK_BYTES = 2 * 1024 * 1024 * 1024  # 2.0 GiB host/LIVE reserve
DEFAULT_SOFT_BUFFER_BYTES = 256 * 1024 * 1024  # 256 MiB warning & ACK-prune trigger
DEFAULT_HARD_BUFFER_BYTES = 512 * 1024 * 1024  # 512 MiB STORAGE_BLOCKED ceiling
DEFAULT_ACK_RETENTION_HOURS = 24
DEFAULT_SYNC_STALL_MINUTES = 120
DEFAULT_LOOKBACK_WARN_DAYS = 30
MAX_QUARANTINE_SAMPLES = 20

_BUFFER_SCHEMA = """
CREATE TABLE IF NOT EXISTS candle_buffer (
    symbol        TEXT NOT NULL,
    candle_time   TEXT NOT NULL,
    interval      TEXT NOT NULL DEFAULT '15m',
    open          REAL NOT NULL,
    high          REAL NOT NULL,
    low           REAL NOT NULL,
    close         REAL NOT NULL,
    volume        INTEGER NOT NULL,
    source        TEXT NOT NULL DEFAULT 'fyers',
    collected_at  TEXT NOT NULL,
    ack_at        TEXT,
    ack_token     TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (symbol, candle_time, interval)
);
CREATE INDEX IF NOT EXISTS idx_buf_unacked_v2
    ON candle_buffer (ack_at, symbol, candle_time, collected_at);
CREATE INDEX IF NOT EXISTS idx_buf_unacked_order
    ON candle_buffer (ack_at, candle_time, symbol);
DROP INDEX IF EXISTS idx_buf_unacked;
CREATE TABLE IF NOT EXISTS buffer_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

_DELTA_SCHEMA = """
CREATE TABLE IF NOT EXISTS candle_revisions (
    symbol      TEXT NOT NULL,
    candle_time TEXT NOT NULL,
    interval    TEXT NOT NULL DEFAULT '15m',
    revision    INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (symbol, candle_time, interval)
);
CREATE TABLE IF NOT EXISTS candle_delta_events (
    event_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol      TEXT NOT NULL,
    candle_time TEXT NOT NULL,
    interval    TEXT NOT NULL DEFAULT '15m',
    revision    INTEGER NOT NULL DEFAULT 1,
    kind        TEXT NOT NULL DEFAULT 'new',
    created_at  TEXT NOT NULL,
    UNIQUE (symbol, candle_time, interval, revision)
);
CREATE INDEX IF NOT EXISTS idx_delta_event_order
    ON candle_delta_events (event_id, symbol);
CREATE INDEX IF NOT EXISTS idx_delta_event_symbol
    ON candle_delta_events (symbol, event_id);
CREATE TABLE IF NOT EXISTS candle_conflict_marks (
    symbol      TEXT NOT NULL,
    candle_time TEXT NOT NULL,
    interval    TEXT NOT NULL DEFAULT '15m',
    revision    INTEGER NOT NULL DEFAULT 1,
    reason      TEXT NOT NULL DEFAULT '',
    marked_at   TEXT NOT NULL,
    PRIMARY KEY (symbol, candle_time, interval)
);
CREATE TABLE IF NOT EXISTS sync_ack_batches (
    batch_id      TEXT PRIMARY KEY,
    consumer_id   TEXT NOT NULL DEFAULT '',
    digest        TEXT NOT NULL,
    acked_count   INTEGER NOT NULL DEFAULT 0,
    response_json TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sync_workers (
    consumer_id TEXT PRIMARY KEY,
    mode        TEXT NOT NULL DEFAULT 'v2',
    lease_until TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
"""


@dataclass(frozen=True)
class Validated15mRow:
    """One verified closed 15m candle ready for buffer or local persistence."""

    candle_time: str
    open: float
    high: float
    low: float
    close: float
    volume: int


@dataclass(frozen=True)
class QuarantinedCandle:
    """One rejected broker/buffer candle recorded instead of written to DB."""

    symbol: str
    raw_stamp: str
    reason: str
    raw_payload: dict[str, Any]


@dataclass(frozen=True)
class Validated15mBatch:
    """Partitioned result of strict 15m candle validation."""

    valid_rows: tuple[Validated15mRow, ...]
    quarantined: tuple[QuarantinedCandle, ...]
    duplicates: int
    excluded: int
    calendar_uncertain_days: tuple[str, ...]
    deferred: tuple[QuarantinedCandle, ...] = ()


@dataclass(frozen=True)
class SubscriptionState:
    """Persisted symbol selection + monotonic version."""

    version: int
    symbols: tuple[str, ...]
    interval: str
    updated_at: str
    source: str


def atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    """Crash-safe atomic JSON replacement in the target directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, sort_keys=False)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            with contextlib.suppress(OSError):
                tmp_path.unlink()


def append_quarantine_records(path: Path, items: Sequence[QuarantinedCandle]) -> None:
    """Append quarantined invalid/rejected candle records (never writes DB rows)."""
    if not items:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    recorded_at = datetime.now(VENUE_TZ).isoformat()
    with open(path, "a", encoding="utf-8") as handle:
        for item in items:
            line = json.dumps(
                {
                    "recorded_at": recorded_at,
                    "symbol": item.symbol,
                    "raw_stamp": item.raw_stamp,
                    "reason": item.reason,
                    "payload": item.raw_payload,
                },
                default=str,
            )
            handle.write(line + "\n")


def _to_naive_ist_dt(now_ist: datetime | None) -> datetime:
    if now_ist is None:
        return datetime.now(VENUE_TZ).replace(tzinfo=None)
    if now_ist.tzinfo is not None:
        return now_ist.astimezone(VENUE_TZ).replace(tzinfo=None)
    return now_ist


def parse_candle_timestamp_ist(raw: Any) -> datetime | None:
    """Parse broker dict/tuple date/epoch/ISO value into naive IST wall clock."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        epoch = float(raw)
        if not (0.0 < epoch < 1e13):
            return None
        if epoch > 1e11:
            epoch /= 1000.0
        try:
            return datetime.fromtimestamp(epoch, VENUE_TZ).replace(tzinfo=None)
        except (OSError, OverflowError, ValueError):
            return None
    if isinstance(raw, datetime):
        if raw.tzinfo is not None:
            return raw.astimezone(VENUE_TZ).replace(tzinfo=None)
        return raw
    text = str(raw).strip()
    if not text:
        return None
    try:
        numeric = float(text)
        return parse_candle_timestamp_ist(numeric)
    except ValueError:
        pass
    try:
        dt = datetime.fromisoformat(text)
        return parse_candle_timestamp_ist(dt)
    except ValueError:
        return None


def _extract_candle_fields(raw_row: Any) -> tuple[Any, Any, Any, Any, Any, Any] | None:
    if isinstance(raw_row, Mapping):
        stamp = raw_row.get("candle_time")
        if stamp is None:
            stamp = raw_row.get("date")
        if stamp is None:
            stamp = raw_row.get("timestamp")
        return (
            stamp,
            raw_row.get("open"),
            raw_row.get("high"),
            raw_row.get("low"),
            raw_row.get("close"),
            raw_row.get("volume"),
        )
    if isinstance(raw_row, (list, tuple)) and len(raw_row) >= 6:
        return (raw_row[0], raw_row[1], raw_row[2], raw_row[3], raw_row[4], raw_row[5])
    return None


def validate_and_partition_15m_candles(
    symbol: str,
    raw_rows: Sequence[Any],
    *,
    now_ist: datetime | None = None,
    fetch_started_at: datetime | None = None,
    security_category: str | None = None,
    provider: str = "FYERS",
) -> Validated15mBatch:
    """Validate every candidate candle against 15m OHLCV, closed status, and NSE calendar.

    Never clamps, repairs, or fills gaps. Invalid / unclosed / off-calendar /
    clock-drifted / unverified-special-session candles are returned in ``quarantined``.
    Candles that close between ``fetch_started_at`` and ``now_ist`` lack finality
    proof and are returned in ``deferred`` instead of accepted or quarantined.
    """
    now_naive = _to_naive_ist_dt(now_ist)
    captured_naive = _to_naive_ist_dt(fetch_started_at) if fetch_started_at is not None else None
    step = timedelta(seconds=BASE_STORE_SECONDS)
    by_stamp: dict[str, Validated15mRow] = {}
    quarantined: list[QuarantinedCandle] = []
    deferred: list[QuarantinedCandle] = []
    uncertain_days: set[str] = set()
    duplicates = 0
    excluded = 0
    allowed_cache: dict[date, set[str]] = {}
    special_status_cache: dict[date, tuple[str, str]] = {}

    for raw in raw_rows:
        raw_dict = dict(raw) if isinstance(raw, Mapping) else {"row": repr(raw)}
        fields = _extract_candle_fields(raw)
        if fields is None:
            quarantined.append(QuarantinedCandle(symbol, "", "malformed_row", raw_dict))
            continue
        raw_ts, raw_o, raw_h, raw_l, raw_c, raw_v = fields
        dt = parse_candle_timestamp_ist(raw_ts)
        if dt is None:
            quarantined.append(
                QuarantinedCandle(symbol, str(raw_ts), "invalid_timestamp", raw_dict)
            )
            continue
        stamp = dt.strftime("%Y-%m-%d %H:%M:%S")
        if is_excluded(stamp):
            excluded += 1
            continue
        valid_dt = is_valid_15m_ohlcv_row(stamp, raw_o, raw_h, raw_l, raw_c, raw_v)
        if valid_dt is None:
            quarantined.append(QuarantinedCandle(symbol, stamp, "invalid_ohlcv_or_grid", raw_dict))
            continue
        if valid_dt + step > now_naive:
            quarantined.append(QuarantinedCandle(symbol, stamp, "unclosed_or_future_bar", raw_dict))
            continue
        bar_day = valid_dt.date()
        if bar_day not in special_status_cache:
            special_status_cache[bar_day] = special_session_status(bar_day)
        sp_status, _sp_reason = special_status_cache[bar_day]
        if sp_status == "UNVERIFIED":
            uncertain_days.add(bar_day.isoformat())
            quarantined.append(
                QuarantinedCandle(symbol, stamp, "unverified_special_session", raw_dict)
            )
            continue
        if bar_day not in allowed_cache:
            allowed_cache[bar_day] = set(
                allowed_closed_15m_slots_for_day(
                    bar_day,
                    now_ist=now_naive,
                    security_category=security_category,
                    provider=provider,
                )
            )
        if stamp not in allowed_cache[bar_day]:
            quarantined.append(
                QuarantinedCandle(symbol, stamp, "outside_session_or_holiday", raw_dict)
            )
            continue
        if captured_naive is not None and captured_naive < valid_dt + step:
            deferred.append(
                QuarantinedCandle(symbol, stamp, "pre_close_capture_unconfirmed", raw_dict)
            )
            continue
        if stamp in by_stamp:
            duplicates += 1
            continue
        by_stamp[stamp] = Validated15mRow(
            candle_time=stamp,
            open=float(raw_o),
            high=float(raw_h),
            low=float(raw_l),
            close=float(raw_c),
            volume=int(float(raw_v)),
        )

    ordered = tuple(by_stamp[k] for k in sorted(by_stamp))
    return Validated15mBatch(
        valid_rows=ordered,
        quarantined=tuple(quarantined),
        duplicates=duplicates,
        excluded=excluded,
        calendar_uncertain_days=tuple(sorted(uncertain_days)),
        deferred=tuple(deferred),
    )


def normalize_selected_symbols(symbols: Sequence[str]) -> tuple[str, ...]:
    """Normalize and deduplicate selected NSE symbols in deterministic order."""
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in symbols:
        sym = normalize_store_symbol(raw)
        if sym not in seen:
            seen.add(sym)
            cleaned.append(sym)
    return tuple(sorted(cleaned))


def _coalesce_missing_slots(missing_slots: Sequence[str]) -> list[tuple[datetime, datetime]]:
    """Merge sorted slot stamps into bounded <= SAFE_CHUNK_SPAN_DAYS ranges."""
    if not missing_slots:
        return []
    dts = sorted(datetime.fromisoformat(s) for s in missing_slots)
    ranges: list[tuple[datetime, datetime]] = []
    cur_start = dts[0]
    cur_end = dts[0] + timedelta(seconds=BASE_STORE_SECONDS - 1)
    for dt in dts[1:]:
        if (dt.date() - cur_start.date()).days >= SAFE_CHUNK_SPAN_DAYS:
            ranges.append((cur_start, cur_end))
            cur_start = dt
        cur_end = dt + timedelta(seconds=BASE_STORE_SECONDS - 1)
    ranges.append((cur_start, cur_end))
    return ranges


_INVALID_422_BACKOFF_TIERS_S = (900, 3600, 14400, 86400)


def _is_invalid_symbol_422(err_text: str) -> bool:
    """True when error specifically reflects an invalid/unprocessable symbol (HTTP 422)."""
    lowered = str(err_text or "").lower()
    if any(
        tok in lowered
        for tok in ("429", "rate limit", "too many requests", "budget shed", "circuit open")
    ):
        return False
    return (
        "422" in lowered
        or "invalid symbol" in lowered
        or "unprocessable" in lowered
        or "invalid input" in lowered
    )


class EC2CandleBufferService:
    """Temporary bounded closed-15m candle buffer and ACK tracker for EC2."""

    def __init__(
        self,
        buffer_dir: str | Path,
        *,
        history_fn: Callable[[str, str, datetime, datetime], Sequence[Any]] | None = None,
        broker_status_fn: Callable[[], tuple[bool, str]] | None = None,
        disk_usage_fn: Callable[[Path], tuple[int, int, int]] | None = None,
        soft_limit_bytes: int = DEFAULT_SOFT_BUFFER_BYTES,
        hard_limit_bytes: int = DEFAULT_HARD_BUFFER_BYTES,
        min_free_disk_bytes: int = DEFAULT_MIN_FREE_DISK_BYTES,
        ack_retention_hours: int = DEFAULT_ACK_RETENTION_HOURS,
        sync_stall_minutes: int = DEFAULT_SYNC_STALL_MINUTES,
        lookback_warn_days: int = DEFAULT_LOOKBACK_WARN_DAYS,
        security_category: str | None = None,
        retry_delay_s: float = 0.25,
        clock_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self._dir = Path(buffer_dir)
        self._dir.mkdir(parents=True, exist_ok=True)
        self._db_path = self._dir / "candle_buffer.db"
        self._sub_path = self._dir / "candle_buffer_subscription.json"
        self._status_path = self._dir / "candle_buffer_status.json"
        self._alerts_path = self._dir / "candle_buffer_alerts.json"
        self._quarantine_path = self._dir / "candle_buffer_quarantine.jsonl"
        self._invalid_422_path = self._dir / "invalid_symbols_422.json"
        self._collector_lock_path = self._dir / "collector.lock"
        self._collect_mutex = threading.Lock()
        self._delta_cond = threading.Condition()
        self._history_fn = history_fn
        self._broker_status_fn = broker_status_fn
        self._disk_usage_fn = disk_usage_fn
        self._clock_fn = clock_fn
        self._soft_limit = max(1024, int(soft_limit_bytes))
        self._hard_limit = max(self._soft_limit, int(hard_limit_bytes))
        self._min_free_disk = max(0, int(min_free_disk_bytes))
        self._ack_retention_hours = max(0, int(ack_retention_hours))
        self._sync_stall_minutes = max(1, int(sync_stall_minutes))
        self._lookback_warn_days = max(1, int(lookback_warn_days))
        self._security_category = security_category
        self._retry_delay_s = max(0.0, float(retry_delay_s))
        self._last_error = ""
        self._last_successful_collect_at = ""
        self._last_ws_tick_at = ""
        self._last_ws_bar_at = ""
        self._ws_status = "IDLE"
        self._ws_bars_inserted = 0
        self._ws_ticks_seen = 0
        self._ws_ingest_skipped_unverified = 0
        self._ws_ingest_quarantined = 0
        self._quarantined_total = 0
        self._quarantine_samples: list[dict[str, Any]] = []
        self._unacked_hint: int | None = None
        self._ensure_db()

    def _now_naive_ist(self, pinned_now: datetime | None = None) -> datetime:
        """Return naive IST wall time from pinned override, injected clock, or system clock."""
        if pinned_now is not None:
            return _to_naive_ist_dt(pinned_now)
        if self._clock_fn is not None:
            return _to_naive_ist_dt(self._clock_fn())
        return _to_naive_ist_dt(None)

    def _connect(self, *, readonly: bool = False) -> sqlite3.Connection:
        if readonly:
            return sqlite3.connect(f"file:{self._db_path}?mode=ro", uri=True, timeout=15.0)
        con = sqlite3.connect(str(self._db_path), timeout=15.0)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
        return con

    def _ensure_db(self) -> None:
        con = self._connect()
        try:
            con.executescript(_BUFFER_SCHEMA)
            con.executescript(_DELTA_SCHEMA)
            con.commit()
        finally:
            con.close()

    def _buffer_files_bytes(self) -> int:
        total = 0
        for suffix in ("", "-wal", "-shm", "-journal"):
            p = Path(f"{self._db_path}{suffix}")
            if p.is_file():
                with contextlib.suppress(OSError):
                    total += p.stat().st_size
        return total

    def _disk_stats(self) -> tuple[int, int, int]:
        if self._disk_usage_fn is not None:
            return self._disk_usage_fn(self._dir)
        usage = shutil.disk_usage(self._dir)
        return int(usage.total), int(usage.used), int(usage.free)

    def get_subscription(self) -> SubscriptionState:
        """Load persisted selected symbols + version across restarts."""
        if not self._sub_path.is_file():
            return SubscriptionState(
                version=0, symbols=(), interval=BASE_STORE_INTERVAL, updated_at="", source=""
            )
        try:
            raw = json.loads(self._sub_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return SubscriptionState(
                version=0, symbols=(), interval=BASE_STORE_INTERVAL, updated_at="", source=""
            )
        if not isinstance(raw, dict):
            return SubscriptionState(
                version=0, symbols=(), interval=BASE_STORE_INTERVAL, updated_at="", source=""
            )
        raw_syms = raw.get("symbols") or []
        valid_syms: list[str] = []
        seen_syms: set[str] = set()
        for s in raw_syms if isinstance(raw_syms, list) else []:
            with contextlib.suppress(ValueError):
                norm = normalize_store_symbol(s)
                if norm not in seen_syms:
                    seen_syms.add(norm)
                    valid_syms.append(norm)
        return SubscriptionState(
            version=max(0, int(raw.get("version") or 0)),
            symbols=tuple(sorted(valid_syms)),
            interval=BASE_STORE_INTERVAL,
            updated_at=str(raw.get("updated_at") or ""),
            source=str(raw.get("source") or ""),
        )

    def _record_universe_alert(
        self, code: str, message: str, *, now_ist: datetime | None = None
    ) -> None:
        """Persist a universe/capacity alert without breaking buffer status."""
        store = self._load_alert_store()
        recs = store.setdefault("records", {})
        key = f"{code}:LIVE_UNIVERSE"
        now_s = _to_naive_ist_dt(now_ist).isoformat()
        prev = recs.get(key) if isinstance(recs.get(key), dict) else {}
        recs[key] = {
            "key": key,
            "source": "EC2",
            "code": code,
            "severity": "CRITICAL",
            "symbol": "",
            "active": True,
            "first_seen_at": str(prev.get("first_seen_at") or now_s),
            "last_seen_at": now_s,
            "occurrences": int(prev.get("occurrences") or 0) + 1,
            "evidence": str(message),
            "next_action": "Fix LIVE strategy_universes.json and avoid silent broad lists.",
        }
        atomic_write_json(self._alerts_path, store)

    def set_subscription(
        self,
        symbols: Sequence[str],
        *,
        expected_version: int | None = None,
        source: str = "local-pc",
        now_ist: datetime | None = None,
        max_capacity: int | None = None,
    ) -> dict[str, Any]:
        """Persist subscribed symbols atomically with authority and capacity checks."""
        src_norm = str(source or "local-pc").strip().lower()
        current = self.get_subscription()
        if src_norm in NON_AUTHORITATIVE_CLIENT_SOURCES:
            return {
                "ok": False,
                "ack": False,
                "rejected": True,
                "error": (
                    f"non-authoritative client overwrite rejected (source={source}); "
                    "EC2 derives its LIVE universe from strategy_universes.json"
                ),
                "subscription_version": current.version,
                "symbols": list(current.symbols),
            }
        if expected_version is not None and int(expected_version) != current.version:
            return {
                "ok": False,
                "ack": False,
                "version_conflict": True,
                "error": (
                    f"Subscription version conflict: client expected {expected_version}, "
                    f"EC2 is at {current.version}"
                ),
                "subscription_version": current.version,
                "symbols": list(current.symbols),
            }
        try:
            normalized = normalize_selected_symbols(symbols)
        except ValueError as exc:
            return {
                "ok": False,
                "ack": False,
                "error": str(exc),
                "subscription_version": current.version,
                "symbols": list(current.symbols),
            }
        cap = max_live_universe_capacity(max_capacity)
        if len(normalized) > cap:
            self._record_universe_alert(
                "UNIVERSE_OVER_CAPACITY",
                f"refused subscription of {len(normalized)} symbols (limit={cap}, source={source})",
                now_ist=now_ist,
            )
            return {
                "ok": False,
                "ack": False,
                "over_capacity": True,
                "error": (
                    f"universe size ({len(normalized)}) exceeds safe capacity limit ({cap}); "
                    "refusing silent truncation"
                ),
                "subscription_version": current.version,
                "symbols": list(current.symbols),
            }
        if normalized == current.symbols and current.version > 0:
            return {
                "ok": True,
                "ack": True,
                "unchanged": True,
                "subscription_version": current.version,
                "symbols": list(current.symbols),
                "interval": BASE_STORE_INTERVAL,
                "updated_at": current.updated_at,
            }
        now_str = _to_naive_ist_dt(now_ist).isoformat()
        next_ver = current.version + 1
        payload = {
            "kind": "vayren.ec2_candle_buffer_subscription",
            "version": next_ver,
            "interval": BASE_STORE_INTERVAL,
            "symbols": list(normalized),
            "source": str(source or "ec2-live-authority"),
            "updated_at": now_str,
        }
        atomic_write_json(self._sub_path, payload)
        return {
            "ok": True,
            "ack": True,
            "unchanged": False,
            "subscription_version": next_ver,
            "symbols": list(normalized),
            "interval": BASE_STORE_INTERVAL,
            "updated_at": now_str,
        }

    def sync_authoritative_universe(
        self,
        data_dir: str | Path,
        *,
        max_capacity: int | None = None,
        now_ist: datetime | None = None,
    ) -> dict[str, Any]:
        """Synchronize subscription strictly from EC2's LIVE strategy universe union."""
        res = resolve_live_universe(data_dir, max_capacity=max_capacity)
        if res.state in (STATE_CORRUPT_CONFIG, STATE_OVER_CAPACITY):
            self._record_universe_alert("LIVE_UNIVERSE_BLOCKED", res.error, now_ist=now_ist)
            return {**res.to_dict(), "subscription_ok": False}
        if res.state in (STATE_AUTHORITATIVE, STATE_VALID_EMPTY):
            sub_ack = self.set_subscription(
                res.symbols,
                source="ec2-live-authority",
                now_ist=now_ist,
                max_capacity=max_capacity,
            )
            return {
                **res.to_dict(),
                "subscription_ok": bool(sub_ack.get("ok")),
                "subscription": sub_ack,
            }
        # MISSING_CONFIG: do not fabricate NSE-master universe; preserve empty/idle state.
        return {**res.to_dict(), "subscription_ok": False}

    def _recovery_plan(
        self,
        *,
        now_ist: datetime,
        oldest_unacked: str | None,
        legacy_unacked_rows: int = 0,
        oldest_legacy_unacked: str | None = None,
    ) -> dict[str, Any]:
        """Compute FYERS 366-day recoverability boundary vs unacked buffer age."""
        fyers_floor = (now_ist.date() - timedelta(days=FYERS_15M_MAX_LOOKBACK_DAYS)).isoformat()
        legacy_day = (oldest_legacy_unacked or "")[:10] or None
        legacy_note = ""
        if legacy_unacked_rows > 0:
            legacy_note = (
                f" Legacy non-LIVE rows present: {legacy_unacked_rows}"
                f" (oldest {oldest_legacy_unacked or 'n/a'}); NOT part of LIVE sync "
                "and NEVER auto-deleted — separate explicit authorization required."
            )
        if not oldest_unacked:
            return {
                "fyers_lookback_days": FYERS_15M_MAX_LOOKBACK_DAYS,
                "fyers_recoverable_from": fyers_floor,
                "unacked_beyond_fyers_lookback": False,
                "legacy_unacked_rows": legacy_unacked_rows,
                "oldest_legacy_unacked_day": legacy_day,
                "action": (
                    "Run local PC sync to drain & ACK buffered candles before "
                    "disk pressure escalates." + legacy_note
                ),
            }
        oldest_day = oldest_unacked[:10]
        irrecoverable_risk = oldest_day < fyers_floor
        if irrecoverable_risk:
            action = (
                "CRITICAL: Sync PC immediately (oldest unacked data exceeds 366-day "
                "FYERS lookback; newer sessions remain FYERS-recoverable in <=99d chunks "
                "once storage clears)."
            )
        else:
            action = (
                "PC sync will recover buffered candles + any newer missed sessions can "
                f"backfill from FYERS 15m API back to {fyers_floor} "
                f"(<= {FYERS_15M_MAX_REQUEST_SPAN_DAYS}d/req)."
            )
        return {
            "fyers_lookback_days": FYERS_15M_MAX_LOOKBACK_DAYS,
            "fyers_recoverable_from": fyers_floor,
            "oldest_unacked_day": oldest_day,
            "unacked_beyond_fyers_lookback": irrecoverable_risk,
            "legacy_unacked_rows": legacy_unacked_rows,
            "oldest_legacy_unacked_day": legacy_day,
            "action": action + legacy_note,
        }

    def _storage_guard_light(self, *, now_ist: datetime) -> dict[str, Any]:
        """Cheap storage-pressure check for per-symbol collect loops.

        Avoids full-table aggregates on the normal path; delegates to the full
        guard (which prunes ACKed rows under pressure) only when a limit is hit.
        """
        disk_total, disk_used, disk_free = self._disk_stats()
        buf_bytes = self._buffer_files_bytes()
        over_soft = buf_bytes >= self._soft_limit or disk_free < (
            self._min_free_disk + 64 * 1024 * 1024
        )
        storage_blocked = buf_bytes >= self._hard_limit or disk_free < self._min_free_disk
        if over_soft or storage_blocked:
            return self._enforce_storage_guard(now_ist=now_ist)
        return {
            "disk_total_bytes": disk_total,
            "disk_used_bytes": disk_used,
            "disk_free_bytes": disk_free,
            "buffer_bytes": buf_bytes,
            "soft_limit_bytes": self._soft_limit,
            "hard_limit_bytes": self._hard_limit,
            "min_free_disk_bytes": self._min_free_disk,
            "pruned_acked_rows": 0,
            "storage_blocked": False,
            "alert_level": "NONE",
            "alert_message": "",
        }

    def _enforce_storage_guard(
        self, *, now_ist: datetime, live_symbols: Sequence[str] | None = None
    ) -> dict[str, Any]:
        """Evaluate storage pressure in DRY-RUN only; NEVER delete any row.

        Aggregates use covering indexes instead of wide table scans. Unacked
        rows are split into LIVE (current subscription) vs legacy/non-LIVE so
        live health/alerts are never distorted by removed-symbol backlog.
        """
        disk_total, disk_used, disk_free = self._disk_stats()
        buf_bytes = self._buffer_files_bytes()
        retention_candidate_rows = 0

        over_soft = buf_bytes >= self._soft_limit or disk_free < (
            self._min_free_disk + 64 * 1024 * 1024
        )
        if over_soft:
            # Phase 4 hard safety: retention is DRY-RUN ONLY here. No ACKed or
            # unacked row is ever deleted by this path; deletion requires
            # separate explicit authorization. ACK alone is not deletion proof.
            cutoff = (now_ist - timedelta(hours=self._ack_retention_hours)).isoformat()
            con_ro_ret = self._connect(readonly=True)
            try:
                if self._ack_retention_hours <= 0:
                    retention_candidate_rows = int(
                        con_ro_ret.execute(
                            "SELECT COUNT(*) FROM candle_buffer WHERE ack_at IS NOT NULL"
                        ).fetchone()[0]
                        or 0
                    )
                else:
                    retention_candidate_rows = int(
                        con_ro_ret.execute(
                            "SELECT COUNT(*) FROM candle_buffer "
                            "WHERE ack_at IS NOT NULL AND ack_at < ?",
                            (cutoff,),
                        ).fetchone()[0]
                        or 0
                    )
            except sqlite3.Error:
                retention_candidate_rows = 0
            finally:
                con_ro_ret.close()

        live_set = (
            {normalize_store_symbol(s) for s in live_symbols}
            if live_symbols is not None
            else set(self.get_subscription().symbols)
        )
        unacked_by_symbol: list[tuple[str, int, str | None, str | None]] = []
        last_collected_by_symbol: dict[str, str] = {}
        con_ro = self._connect(readonly=True)
        try:
            total_rows = int(
                con_ro.execute("SELECT COUNT(*) FROM candle_buffer").fetchone()[0] or 0
            )
            for sym_r, cnt_r, min_ts, min_col in con_ro.execute(
                "SELECT symbol, COUNT(*), MIN(candle_time), MIN(collected_at) "
                "FROM candle_buffer WHERE ack_at IS NULL GROUP BY symbol"
            ).fetchall():
                unacked_by_symbol.append(
                    (
                        str(sym_r),
                        int(cnt_r or 0),
                        str(min_ts) if min_ts else None,
                        str(min_col) if min_col else None,
                    )
                )
            for sym_r, max_col in con_ro.execute(
                "SELECT symbol, MAX(candle_time) FROM candle_buffer GROUP BY symbol"
            ).fetchall():
                if max_col:
                    last_collected_by_symbol[str(sym_r)] = str(max_col)
        finally:
            con_ro.close()

        unacked_rows = 0
        live_unacked_rows = 0
        legacy_unacked_rows = 0
        live_unacked_symbols = 0
        legacy_unacked_symbols = 0
        oldest_unacked: str | None = None
        oldest_live_unacked: str | None = None
        oldest_legacy_unacked: str | None = None
        oldest_unacked_collected_at: str | None = None
        oldest_live_unacked_collected_at: str | None = None
        oldest_legacy_unacked_collected_at: str | None = None
        oldest_unacked_by_symbol: dict[str, str] = {}

        for sym, cnt, min_ts, min_col in unacked_by_symbol:
            if cnt <= 0:
                continue
            unacked_rows += cnt
            if min_ts:
                oldest_unacked_by_symbol[sym] = min_ts
                if oldest_unacked is None or min_ts < oldest_unacked:
                    oldest_unacked = min_ts
            if min_col and (
                oldest_unacked_collected_at is None or min_col < oldest_unacked_collected_at
            ):
                oldest_unacked_collected_at = min_col
            if sym in live_set:
                live_unacked_rows += cnt
                live_unacked_symbols += 1
                if min_ts and (oldest_live_unacked is None or min_ts < oldest_live_unacked):
                    oldest_live_unacked = min_ts
                if min_col and (
                    oldest_live_unacked_collected_at is None
                    or min_col < oldest_live_unacked_collected_at
                ):
                    oldest_live_unacked_collected_at = min_col
            else:
                legacy_unacked_rows += cnt
                legacy_unacked_symbols += 1
                if min_ts and (oldest_legacy_unacked is None or min_ts < oldest_legacy_unacked):
                    oldest_legacy_unacked = min_ts
                if min_col and (
                    oldest_legacy_unacked_collected_at is None
                    or min_col < oldest_legacy_unacked_collected_at
                ):
                    oldest_legacy_unacked_collected_at = min_col

        acked_rows = max(0, total_rows - unacked_rows)
        latest_buffered = (
            max(last_collected_by_symbol.values()) if last_collected_by_symbol else None
        )
        self._unacked_hint = unacked_rows

        storage_blocked = buf_bytes >= self._hard_limit or disk_free < self._min_free_disk
        alert_level = "NONE"
        alert_message = ""
        if storage_blocked:
            alert_level = "CRITICAL"
            alert_message = (
                f"STORAGE_BLOCKED: EC2 buffer ({buf_bytes:,} B / limit {self._hard_limit:,} B, "
                f"disk free {disk_free:,} B / reserve {self._min_free_disk:,} B) has "
                f"{unacked_rows} unacknowledged row(s) preserved safely "
                f"(LIVE={live_unacked_rows}, legacy={legacy_unacked_rows}); "
                "new writes paused."
            )
        elif buf_bytes >= self._soft_limit or disk_free < (self._min_free_disk + 256 * 1024 * 1024):
            alert_level = "WARNING"
            alert_message = (
                f"EC2 buffer nearing limit ({buf_bytes:,} B / {self._hard_limit:,} B, "
                f"disk free {disk_free:,} B); retention dry-run only "
                f"(deletion disabled, candidate ACKed rows={retention_candidate_rows})."
            )

        return {
            "disk_total_bytes": disk_total,
            "disk_used_bytes": disk_used,
            "disk_free_bytes": disk_free,
            "buffer_bytes": buf_bytes,
            "soft_limit_bytes": self._soft_limit,
            "hard_limit_bytes": self._hard_limit,
            "min_free_disk_bytes": self._min_free_disk,
            "pruned_acked_rows": 0,
            "retention_dry_run": True,
            "retention_deletion_enabled": False,
            "retention_candidate_rows": retention_candidate_rows,
            "total_rows": total_rows,
            "unacked_rows": unacked_rows,
            "acked_rows": acked_rows,
            "live_unacked_rows": live_unacked_rows,
            "legacy_unacked_rows": legacy_unacked_rows,
            "live_unacked_symbol_count": live_unacked_symbols,
            "legacy_unacked_symbol_count": legacy_unacked_symbols,
            "oldest_unacked": oldest_unacked,
            "oldest_live_unacked": oldest_live_unacked,
            "oldest_legacy_unacked": oldest_legacy_unacked,
            "oldest_unacked_collected_at": oldest_unacked_collected_at,
            "oldest_live_unacked_collected_at": oldest_live_unacked_collected_at,
            "oldest_legacy_unacked_collected_at": oldest_legacy_unacked_collected_at,
            "latest_buffered": latest_buffered,
            "last_collected_by_symbol": last_collected_by_symbol,
            "oldest_unacked_by_symbol": oldest_unacked_by_symbol,
            "storage_blocked": storage_blocked,
            "alert_level": alert_level,
            "alert_message": alert_message,
            "recovery_plan": self._recovery_plan(
                now_ist=now_ist,
                oldest_unacked=oldest_live_unacked,
                legacy_unacked_rows=legacy_unacked_rows,
                oldest_legacy_unacked=oldest_legacy_unacked,
            ),
        }

    def _load_invalid_422_map(self) -> dict[str, dict[str, Any]]:
        if not self._invalid_422_path.is_file():
            return {}
        try:
            raw = json.loads(self._invalid_422_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(raw, dict):
            return {}
        symbols = raw.get("symbols") if "symbols" in raw else raw
        if not isinstance(symbols, dict):
            return {}
        return {str(k).upper(): dict(v) for k, v in symbols.items() if isinstance(v, dict)}

    def _save_invalid_422_map(self, mapping: Mapping[str, Mapping[str, Any]]) -> None:
        atomic_write_json(
            self._invalid_422_path,
            {"kind": "vayren.ec2_invalid_symbols_422", "symbols": dict(mapping)},
        )

    @contextlib.contextmanager
    def _single_collector_guard(self) -> Any:
        """Process-wide single collector lock to prevent duplicate EC2 collectors."""
        with self._collect_mutex:
            self._dir.mkdir(parents=True, exist_ok=True)
            with open(self._collector_lock_path, "a+b") as fh:  # noqa: PTH123
                if os.name == "nt":
                    import msvcrt

                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh, fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    with contextlib.suppress(Exception):
                        if os.name == "nt":
                            import msvcrt

                            fh.seek(0)
                            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                        else:
                            import fcntl

                            fcntl.flock(fh, fcntl.LOCK_UN)

    def note_ws_tick(
        self,
        *,
        now_ist: datetime | None = None,
        status: str = "STREAMING",
        tick_count: int = 1,
    ) -> None:
        """Record WebSocket tick collector heartbeat without touching REST endpoints."""
        now_str = _to_naive_ist_dt(now_ist).isoformat()
        self._last_ws_tick_at = now_str
        self._ws_status = str(status or "STREAMING")
        self._ws_ticks_seen += max(0, int(tick_count))

    def _notify_delta_waiters(self) -> None:
        """Wake long-poll delta waiters after a durable buffer commit."""
        with self._delta_cond:
            self._delta_cond.notify_all()

    def ingest_closed_15m_bars(
        self,
        symbol: str,
        rows: Sequence[Any],
        *,
        now_ist: datetime | None = None,
        provisional: bool = False,
        volume_unverified: bool = False,
    ) -> dict[str, Any]:
        """Validate and buffer closed 15m WebSocket bars in EC2 ``candle_buffer.db``.

        Partial/provisional or volume-unverified stream bars are NEVER persisted
        as closed/verified buffer rows.
        """
        norm_sym = normalize_store_symbol(symbol)
        now_naive = _to_naive_ist_dt(now_ist)
        if provisional or volume_unverified:
            self._ws_ingest_skipped_unverified += len(rows)
            return {
                "ok": True,
                "symbol": norm_sym,
                "inserted": 0,
                "skipped_unverified": len(rows),
            }
        batch = validate_and_partition_15m_candles(
            norm_sym,
            rows,
            now_ist=now_naive,
            security_category=self._security_category,
            provider="FYERS_WS",
        )
        if batch.quarantined:
            append_quarantine_records(self._quarantine_path, batch.quarantined)
            self._quarantined_total += len(batch.quarantined)
            self._ws_ingest_quarantined += len(batch.quarantined)
        if not batch.valid_rows:
            return {
                "ok": True,
                "symbol": norm_sym,
                "inserted": 0,
                "quarantined": len(batch.quarantined),
            }
        collected_at = now_naive.isoformat()
        con_w = self._connect()
        inserted = 0
        revised = 0
        conflict_count = 0
        events_created = 0
        try:
            con_w.execute("BEGIN IMMEDIATE")
            for r in batch.valid_rows:
                cur = con_w.execute(
                    "SELECT open, high, low, close, volume, ack_at FROM candle_buffer "
                    "WHERE symbol = ? AND candle_time = ? AND interval = ?",
                    (norm_sym, r.candle_time, BASE_STORE_INTERVAL),
                ).fetchone()
                if cur is None:
                    con_w.execute(
                        "INSERT OR IGNORE INTO candle_buffer "
                        "(symbol, candle_time, interval, open, high, low, close, "
                        "volume, source, collected_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (
                            norm_sym,
                            r.candle_time,
                            BASE_STORE_INTERVAL,
                            r.open,
                            r.high,
                            r.low,
                            r.close,
                            r.volume,
                            "fyers_ws",
                            collected_at,
                        ),
                    )
                    inserted += 1
                    con_w.execute(
                        "INSERT OR IGNORE INTO candle_revisions "
                        "(symbol, candle_time, interval, revision) VALUES (?,?,?,1)",
                        (norm_sym, r.candle_time, BASE_STORE_INTERVAL),
                    )
                    con_w.execute(
                        "INSERT OR IGNORE INTO candle_delta_events "
                        "(symbol, candle_time, interval, revision, kind, created_at) "
                        "VALUES (?,?,?,1,'new',?)",
                        (norm_sym, r.candle_time, BASE_STORE_INTERVAL, collected_at),
                    )
                    events_created += 1
                    continue
                same = (
                    abs(float(cur[0]) - float(r.open)) <= 1e-6
                    and abs(float(cur[1]) - float(r.high)) <= 1e-6
                    and abs(float(cur[2]) - float(r.low)) <= 1e-6
                    and abs(float(cur[3]) - float(r.close)) <= 1e-6
                    and int(cur[4]) == int(r.volume)
                )
                if same:
                    con_w.execute(
                        "INSERT OR IGNORE INTO candle_revisions "
                        "(symbol, candle_time, interval, revision) VALUES (?,?,?,1)",
                        (norm_sym, r.candle_time, BASE_STORE_INTERVAL),
                    )
                    continue
                rev_row = con_w.execute(
                    "SELECT revision FROM candle_revisions "
                    "WHERE symbol = ? AND candle_time = ? AND interval = ?",
                    (norm_sym, r.candle_time, BASE_STORE_INTERVAL),
                ).fetchone()
                cur_rev = int(rev_row[0]) if rev_row else 1
                if cur[5] is not None:
                    # Verified/ACKed buffer candle must never be silently
                    # overwritten by a conflicting revision. Record conflict
                    # evidence; the unverified change is not emitted as an event.
                    conflict_count += 1
                    con_w.execute(
                        "INSERT INTO candle_conflict_marks "
                        "(symbol, candle_time, interval, revision, reason, marked_at) "
                        "VALUES (?,?,?,?,?,?) "
                        "ON CONFLICT(symbol, candle_time, interval) DO UPDATE SET "
                        "revision = excluded.revision, reason = excluded.reason, "
                        "marked_at = excluded.marked_at",
                        (
                            norm_sym,
                            r.candle_time,
                            BASE_STORE_INTERVAL,
                            cur_rev + 1,
                            "conflicting_revision_after_ack",
                            collected_at,
                        ),
                    )
                    continue
                new_rev = cur_rev + 1
                con_w.execute(
                    "UPDATE candle_buffer SET open = ?, high = ?, low = ?, close = ?, "
                    "volume = ?, source = 'fyers_ws', collected_at = ? "
                    "WHERE symbol = ? AND candle_time = ? AND interval = ? AND ack_at IS NULL",
                    (
                        r.open,
                        r.high,
                        r.low,
                        r.close,
                        r.volume,
                        collected_at,
                        norm_sym,
                        r.candle_time,
                        BASE_STORE_INTERVAL,
                    ),
                )
                con_w.execute(
                    "INSERT INTO candle_revisions "
                    "(symbol, candle_time, interval, revision) VALUES (?,?,?,?) "
                    "ON CONFLICT(symbol, candle_time, interval) DO UPDATE SET "
                    "revision = excluded.revision",
                    (norm_sym, r.candle_time, BASE_STORE_INTERVAL, new_rev),
                )
                con_w.execute(
                    "INSERT OR IGNORE INTO candle_delta_events "
                    "(symbol, candle_time, interval, revision, kind, created_at) "
                    "VALUES (?,?,?,?,'revised',?)",
                    (
                        norm_sym,
                        r.candle_time,
                        BASE_STORE_INTERVAL,
                        new_rev,
                        collected_at,
                    ),
                )
                revised += 1
                events_created += 1
            con_w.commit()
        except Exception:
            with contextlib.suppress(Exception):
                con_w.rollback()
            raise
        finally:
            con_w.close()
        if events_created > 0:
            self._notify_delta_waiters()
        if inserted > 0 or revised > 0:
            self._unacked_hint = None
            self._ws_bars_inserted += inserted
            self._last_ws_bar_at = max(r.candle_time for r in batch.valid_rows)
            self._last_successful_collect_at = collected_at
            self._ws_status = "STREAMING"
        return {
            "ok": True,
            "symbol": norm_sym,
            "inserted": inserted,
            "revised": revised,
            "conflicts": conflict_count,
            "events_created": events_created,
            "quarantined": len(batch.quarantined),
        }

    def status(
        self,
        *,
        now_ist: datetime | None = None,
        _guard: dict[str, Any] | None = None,
        _ack_happened: bool = False,
    ) -> dict[str, Any]:
        """Return live capacity, subscription, pending gaps, and collector health."""
        now_naive = _to_naive_ist_dt(now_ist)
        sub = self.get_subscription()
        guard = (
            self._enforce_storage_guard(now_ist=now_naive, live_symbols=sub.symbols)
            if _guard is None
            else _guard
        )
        broker_ok = False
        broker_msg = ""
        if self._broker_status_fn is not None:
            with contextlib.suppress(Exception):
                broker_ok, broker_msg = self._broker_status_fn()
        persisted_gaps: dict[str, Any] = {}
        persisted_last_ok = self._last_successful_collect_at
        if self._status_path.is_file():
            with contextlib.suppress(OSError, ValueError):
                loaded = json.loads(self._status_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    if isinstance(loaded.get("pending_gaps"), dict):
                        persisted_gaps = dict(loaded["pending_gaps"])
                    if not persisted_last_ok:
                        persisted_last_ok = str(loaded.get("last_successful_collect_at") or "")
        invalid_422_map = self._load_invalid_422_map()

        sym_count = max(1, len(sub.symbols))
        daily_bytes_est = sym_count * 25 * MEASURED_BUFFER_BYTES_PER_ROW
        headroom = max(
            0,
            min(
                self._hard_limit - guard["buffer_bytes"],
                guard["disk_free_bytes"] - self._min_free_disk,
            ),
        )
        est_days_headroom = round(headroom / daily_bytes_est, 1) if daily_bytes_est > 0 else 0.0

        if guard["storage_blocked"]:
            state = "STORAGE_BLOCKED"
        elif not sub.symbols:
            state = "IDLE"
        elif self._broker_status_fn is not None and not broker_ok:
            state = "OFFLINE"
        elif persisted_gaps:
            state = "DEGRADED"
        else:
            state = "HEALTHY"

        status_payload = {
            "ok": True,
            "state": state,
            "storage_blocked": guard["storage_blocked"],
            "alert_level": guard["alert_level"],
            "alert_message": guard["alert_message"],
            "subscription_version": sub.version,
            "subscribed_symbols": list(sub.symbols),
            "broker_available": broker_ok,
            "broker_status": broker_msg,
            "last_collected_candle": guard["latest_buffered"] or "",
            "last_successful_collect_at": persisted_last_ok,
            "fyers_chunk_span_days": SAFE_CHUNK_SPAN_DAYS,
            "complete": (
                not guard["storage_blocked"]
                and bool(sub.symbols)
                and not persisted_gaps
                and (broker_ok if self._broker_status_fn is not None else True)
            ),
            "pending_gaps": persisted_gaps,
            "quarantined_count": self._quarantined_total,
            "quarantined_samples": list(self._quarantine_samples[-MAX_QUARANTINE_SAMPLES:]),
            "last_error": self._last_error,
            "estimated_days_remaining": est_days_headroom,
            "invalid_symbols_422": invalid_422_map,
            "invalid_symbols_422_count": len(invalid_422_map),
            "ws_status": self._ws_status,
            "last_tick_at": self._last_ws_tick_at,
            "last_ws_bar_at": self._last_ws_bar_at,
            "ws_bars_inserted": self._ws_bars_inserted,
            "ws_ticks_seen": self._ws_ticks_seen,
            "ws_ingest_skipped_unverified": self._ws_ingest_skipped_unverified,
            "ws_ingest_quarantined": self._ws_ingest_quarantined,
            "single_collector_owner": True,
            "server_sha": os.environ.get("VAYREN_SERVER_SHA", ""),
            **guard,
        }
        alerts, sync_lag_s, last_ack_at = self._evaluate_durable_alerts(
            now_ist=now_naive,
            guard=guard,
            broker_ok=(broker_ok if self._broker_status_fn is not None else True),
            broker_msg=broker_msg,
            pending_gaps=persisted_gaps,
            quarantined_this_cycle=0,
            ack_happened=_ack_happened,
        )
        status_payload["alerts"] = alerts
        status_payload["sync_lag_seconds"] = sync_lag_s
        status_payload["legacy_sync_lag_seconds"] = self._lag_seconds(
            now_naive, guard.get("oldest_legacy_unacked_collected_at")
        )
        status_payload["last_ack_at"] = last_ack_at
        return status_payload

    @staticmethod
    def _lag_seconds(now_ist: datetime, ref_iso: Any) -> int | None:
        ref = str(ref_iso or "")
        if not ref:
            return None
        with contextlib.suppress(ValueError):
            ref_dt = datetime.fromisoformat(ref[:19])
            if ref_dt.tzinfo is not None:
                ref_dt = ref_dt.replace(tzinfo=None)
            return max(0, int((now_ist - ref_dt).total_seconds()))
        return None

    def _load_alert_store(self) -> dict[str, Any]:
        if self._alerts_path.is_file():
            with contextlib.suppress(OSError, ValueError):
                raw = json.loads(self._alerts_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    return raw
        return {
            "kind": "vayren.ec2_buffer_alerts",
            "version": 1,
            "last_ack_at": "",
            "records": {},
        }

    def _evaluate_durable_alerts(
        self,
        *,
        now_ist: datetime,
        guard: Mapping[str, Any],
        broker_ok: bool,
        broker_msg: str,
        pending_gaps: Mapping[str, Any],
        quarantined_this_cycle: int = 0,
        ack_happened: bool = False,
    ) -> tuple[list[dict[str, Any]], int | None, str]:
        """Persist deduplicated EC2 alerts across restarts even while UI/PC are closed."""
        store = self._load_alert_store()
        now_iso = now_ist.isoformat()
        if ack_happened:
            store["last_ack_at"] = now_iso
        last_ack_at = str(store.get("last_ack_at") or "")
        records: dict[str, dict[str, Any]] = (
            dict(store.get("records") or {}) if isinstance(store.get("records"), dict) else {}
        )

        oldest_unacked = str(guard.get("oldest_unacked") or "")
        unacked_rows = int(guard.get("unacked_rows") or 0)
        live_unacked_rows = int(guard.get("live_unacked_rows", unacked_rows) or 0)
        legacy_unacked_rows = int(guard.get("legacy_unacked_rows") or 0)
        oldest_live_unacked = str(guard.get("oldest_live_unacked") or "")
        if "oldest_live_unacked" not in guard and live_unacked_rows > 0:
            oldest_live_unacked = oldest_unacked
        oldest_legacy_unacked = str(guard.get("oldest_legacy_unacked") or "")
        live_ref_iso = str(
            guard.get("oldest_live_unacked_collected_at")
            or guard.get("oldest_unacked_collected_at")
            or ""
        )
        sync_lag_s: int | None = 0 if live_unacked_rows == 0 else None
        if live_unacked_rows > 0:
            lag_val = self._lag_seconds(now_ist, live_ref_iso or oldest_live_unacked)
            if lag_val is not None:
                sync_lag_s = lag_val

        desired: dict[str, dict[str, str]] = {}
        buf_b = int(guard.get("buffer_bytes") or 0)
        hard_b = int(guard.get("hard_limit_bytes") or self._hard_limit)
        soft_b = int(guard.get("soft_limit_bytes") or self._soft_limit)
        free_b = int(guard.get("disk_free_bytes") or 0)
        min_free_b = int(guard.get("min_free_disk_bytes") or self._min_free_disk)

        if bool(guard.get("storage_blocked", False)):
            desired["EC2_STORAGE_HARD:GLOBAL"] = {
                "code": "EC2_STORAGE_HARD",
                "severity": "CRITICAL",
                "symbol": "",
                "evidence": (
                    f"Buffer {buf_b:,}/{hard_b:,} B, disk free {free_b:,}/{min_free_b:,} B, "
                    f"unacked={unacked_rows}"
                ),
                "next_action": "Run PC sync/recovery immediately to drain & ACK buffered candles.",
            }
        elif buf_b >= soft_b or free_b < (min_free_b + 256 * 1024 * 1024):
            desired["EC2_STORAGE_SOFT:GLOBAL"] = {
                "code": "EC2_STORAGE_SOFT",
                "severity": "WARNING",
                "symbol": "",
                "evidence": f"Buffer {buf_b:,}/{hard_b:,} B (soft {soft_b:,} B), free {free_b:,} B",
                "next_action": "Schedule PC sync soon so EC2 can safely prune ACKed rows.",
            }

        if (
            live_unacked_rows > 0
            and sync_lag_s is not None
            and sync_lag_s >= self._sync_stall_minutes * 60
        ):
            sev = "CRITICAL" if sync_lag_s >= 24 * 3600 else "WARNING"
            lag_h = round(sync_lag_s / 3600.0, 1)
            desired["EC2_SYNC_STALLED:GLOBAL"] = {
                "code": "EC2_SYNC_STALLED",
                "severity": sev,
                "symbol": "",
                "evidence": (
                    f"{live_unacked_rows} LIVE unacked rows waiting ~{lag_h}h "
                    f"(oldest {oldest_live_unacked or oldest_unacked})"
                ),
                "next_action": "Open VAYREN on PC or run candle collector sync to pull & ACK.",
            }

        if legacy_unacked_rows > 0:
            legacy_syms = int(guard.get("legacy_unacked_symbol_count") or 0)
            legacy_lag = self._lag_seconds(now_ist, guard.get("oldest_legacy_unacked_collected_at"))
            legacy_wait = (
                f", waiting ~{round(legacy_lag / 3600.0, 1)}h" if legacy_lag is not None else ""
            )
            desired["EC2_LEGACY_BACKLOG:GLOBAL"] = {
                "code": "EC2_LEGACY_BACKLOG",
                "severity": "WARNING",
                "symbol": "",
                "evidence": (
                    f"{legacy_unacked_rows} non-LIVE unacked rows across {legacy_syms} "
                    f"symbol(s) (oldest candle {oldest_legacy_unacked or 'n/a'}{legacy_wait}); "
                    "excluded from active LIVE sync"
                ),
                "next_action": (
                    "Review audit_backlog; legacy rows are NEVER auto-deleted — separate "
                    "explicit authorization required before any cleanup."
                ),
            }

        if oldest_live_unacked:
            with contextlib.suppress(ValueError):
                oldest_d = date.fromisoformat(oldest_live_unacked[:10])
                age_days = (now_ist.date() - oldest_d).days
                rem_days = FYERS_15M_MAX_LOOKBACK_DAYS - age_days
                if rem_days <= self._lookback_warn_days:
                    desired["EC2_LOOKBACK_NEAR:GLOBAL"] = {
                        "code": "EC2_LOOKBACK_NEAR",
                        "severity": "CRITICAL",
                        "symbol": "",
                        "evidence": (
                            f"Oldest LIVE unacked {oldest_live_unacked} ({age_days}d old; "
                            f"{max(0, rem_days)}d left in FYERS 366d limit)"
                        ),
                        "next_action": (
                            "Sync & backup local DB immediately before 366d window expires."
                        ),
                    }

        if self._broker_status_fn is not None and not broker_ok:
            desired["EC2_BROKER_OFFLINE:GLOBAL"] = {
                "code": "EC2_BROKER_OFFLINE",
                "severity": "CRITICAL",
                "symbol": "",
                "evidence": broker_msg or "Broker feed/history unavailable on EC2",
                "next_action": "Verify FYERS session on SYSTEM tab and reconnect.",
            }

        for sym_k, g_info in sorted(pending_gaps.items()):
            unc_days = list((g_info or {}).get("unverified_special_days") or [])
            if unc_days:
                desired[f"EC2_CALENDAR_UNVERIFIED:{sym_k}"] = {
                    "code": "EC2_CALENDAR_UNVERIFIED",
                    "severity": "WARNING",
                    "symbol": str(sym_k),
                    "evidence": f"Unverified special session(s): {', '.join(unc_days[:3])}",
                    "next_action": (
                        "Verify official NSE circular in settings before marking complete."
                    ),
                }

        if quarantined_this_cycle >= 3 or self._quarantined_total >= 5:
            desired["EC2_REPEATED_REJECTS:GLOBAL"] = {
                "code": "EC2_REPEATED_REJECTS",
                "severity": "WARNING",
                "symbol": "",
                "evidence": (
                    f"Quarantined total={self._quarantined_total} "
                    f"(last cycle={quarantined_this_cycle})"
                ),
                "next_action": f"Inspect {self._quarantine_path.name} for malformed broker bars.",
            }

        for key, item in desired.items():
            existing = records.get(key)
            if existing and bool(existing.get("active", False)):
                existing["severity"] = item["severity"]
                existing["evidence"] = item["evidence"]
                existing["next_action"] = item["next_action"]
                existing["last_seen_at"] = now_iso
                existing["occurrences"] = int(existing.get("occurrences") or 1) + 1
            else:
                records[key] = {
                    "key": key,
                    "source": "EC2",
                    "code": item["code"],
                    "severity": item["severity"],
                    "symbol": item["symbol"],
                    "first_seen_at": now_iso,
                    "last_seen_at": now_iso,
                    "occurrences": 1,
                    "evidence": item["evidence"],
                    "next_action": item["next_action"],
                    "active": True,
                    "resolved_at": "",
                }
        for key, existing in list(records.items()):
            if key not in desired and bool(existing.get("active", False)):
                existing["active"] = False
                existing["resolved_at"] = now_iso

        active_list = [r for r in records.values() if bool(r.get("active", False))]
        inactive_list = sorted(
            [r for r in records.values() if not bool(r.get("active", False))],
            key=lambda r: str(r.get("resolved_at") or ""),
            reverse=True,
        )[:40]
        records = {r["key"]: r for r in [*active_list, *inactive_list]}
        store["records"] = records
        store["updated_at"] = now_iso
        atomic_write_json(self._alerts_path, store)
        active_sorted = sorted(
            active_list,
            key=lambda r: (
                0 if r.get("severity") == "CRITICAL" else 1,
                str(r.get("first_seen_at")),
            ),
        )
        return active_sorted, sync_lag_s, last_ack_at

    def _fetch_range_bounded(
        self,
        symbol: str,
        req_start: datetime,
        req_end: datetime,
        *,
        max_retries: int,
        retry_delay_s: float,
        now_fn: Callable[[], datetime] | None = None,
    ) -> tuple[list[Any], int, str, datetime, datetime]:
        """Bounded retry wrapper returning the winning attempt's start/finish IST clocks."""
        assert self._history_fn is not None
        last_err = ""
        attempts = 0
        budget = max(1, int(max_retries))
        read_now = now_fn if now_fn is not None else self._now_naive_ist
        attempt_started = _to_naive_ist_dt(read_now())
        attempt_finished = attempt_started
        for attempt in range(1, budget + 1):
            attempts = attempt
            attempt_started = _to_naive_ist_dt(read_now())
            try:
                raw = list(self._history_fn(symbol, BASE_STORE_INTERVAL, req_start, req_end))
                attempt_finished = _to_naive_ist_dt(read_now())
                if raw:
                    return raw, attempts, "", attempt_started, attempt_finished
                last_err = (
                    f"Empty response for {symbol} "
                    f"({req_start:%Y-%m-%d %H:%M}..{req_end:%Y-%m-%d %H:%M})"
                )
            except Exception as exc:  # noqa: BLE001
                attempt_finished = _to_naive_ist_dt(read_now())
                last_err = str(exc)
                lowered = last_err.lower()
                if any(
                    tok in lowered
                    for tok in (
                        "401",
                        "403",
                        "422",
                        "auth",
                        "token",
                        "invalid",
                        "unsupported",
                        # Venue rate limiting / budget shedding must stop the
                        # cycle at once: retrying every symbol would only
                        # re-breach the FYERS minute window (15 Dec failure).
                        "429",
                        "rate limit",
                        "circuit open",
                        "too many requests",
                        "budget shed",
                    )
                ):
                    return [], attempts, last_err, attempt_started, attempt_finished
            if attempt < budget and retry_delay_s > 0.0:
                time.sleep(retry_delay_s * attempt)
        return [], attempts, last_err, attempt_started, attempt_finished

    def collect_once(
        self,
        *,
        now_ist: datetime | None = None,
        lookback_days: int = 7,
        max_retries: int = 3,
        retry_delay_s: float | None = None,
        verify_ws: bool = False,
    ) -> dict[str, Any]:
        """Run one guarded EC2 closed-15m collection cycle for subscribed symbols."""
        with self._single_collector_guard():
            return self._collect_once_locked(
                now_ist=now_ist,
                lookback_days=lookback_days,
                max_retries=max_retries,
                retry_delay_s=retry_delay_s,
                verify_ws=verify_ws,
            )

    def _collect_once_locked(
        self,
        *,
        now_ist: datetime | None = None,
        lookback_days: int = 7,
        max_retries: int = 3,
        retry_delay_s: float | None = None,
        verify_ws: bool = False,
    ) -> dict[str, Any]:
        pinned_now = _to_naive_ist_dt(now_ist) if now_ist is not None else None

        def _current_now() -> datetime:
            return self._now_naive_ist(pinned_now)

        now_naive = _current_now()
        delay_s = self._retry_delay_s if retry_delay_s is None else max(0.0, float(retry_delay_s))
        sub = self.get_subscription()
        guard = self._enforce_storage_guard(now_ist=now_naive, live_symbols=sub.symbols)

        if not sub.symbols:
            st = self.status(now_ist=now_naive, _guard=guard)
            atomic_write_json(self._status_path, st)
            return st

        if guard["storage_blocked"]:
            self._last_error = guard["alert_message"]
            st = self.status(now_ist=now_naive, _guard=guard)
            st["ok"] = False
            st["complete"] = False
            st["blocked_reason"] = "STORAGE_BLOCKED"
            st["state"] = "STORAGE_BLOCKED"
            st["last_error"] = self._last_error
            atomic_write_json(self._status_path, st)
            return st

        broker_ok = True
        broker_msg = "fyers"
        if self._broker_status_fn is not None:
            try:
                broker_ok, broker_msg = self._broker_status_fn()
            except Exception as exc:  # noqa: BLE001
                broker_ok, broker_msg = False, str(exc)

        if not broker_ok or self._history_fn is None:
            self._last_error = broker_msg or "Broker feed unavailable on EC2"
            st = self.status(now_ist=now_naive, _guard=guard)
            st["state"] = "OFFLINE"
            st["complete"] = False
            st["broker_available"] = False
            st["last_error"] = self._last_error
            atomic_write_json(self._status_path, st)
            return st

        scan_from_day = now_naive.date() - timedelta(days=max(0, int(lookback_days)))
        fyers_floor_day = now_naive.date() - timedelta(days=FYERS_15M_MAX_LOOKBACK_DAYS - 1)
        scan_to_day = now_naive.date()
        pending_gaps: dict[str, Any] = {}
        inserted_total = 0
        deferred_total = 0
        delta_events_added = False
        had_fetch_error = False
        total_retry_attempts = 0
        quarantined_this_cycle: list[QuarantinedCandle] = []
        invalid_422_map = self._load_invalid_422_map()
        invalid_422_dirty = False

        for sym in sub.symbols:
            sym_now = _current_now()
            sym_scan_to_day = max(scan_to_day, sym_now.date())
            con_ro = self._connect(readonly=True)
            try:
                stored_sources = {
                    str(r[0]): str(r[1] or "fyers")
                    for r in con_ro.execute(
                        "SELECT candle_time, source FROM candle_buffer "
                        "WHERE symbol = ? AND candle_time >= ?",
                        (sym, f"{scan_from_day.isoformat()} 00:00:00"),
                    ).fetchall()
                }
            finally:
                con_ro.close()

            missing_slots: list[str] = []
            recoverable_slots: list[str] = []
            unrecoverable_slots: list[str] = []
            uncertain_days: list[str] = []
            cur_day = scan_from_day
            while cur_day <= sym_scan_to_day:
                sp_status, _ = special_session_status(cur_day)
                if sp_status == "UNVERIFIED":
                    uncertain_days.append(cur_day.isoformat())
                    cur_day += timedelta(days=1)
                    continue
                if is_nse_trading_day(cur_day):
                    slots, _is_sp = expected_closed_15m_slots_for_day(
                        cur_day,
                        now_ist=sym_now,
                        security_category=self._security_category,
                    )
                    for slot in slots:
                        existing_src = stored_sources.get(slot)
                        needs_verify = verify_ws and existing_src == "fyers_ws"
                        if existing_src is None or needs_verify:
                            if existing_src is None:
                                missing_slots.append(slot)
                            if cur_day >= fyers_floor_day:
                                recoverable_slots.append(slot)
                            elif existing_src is None:
                                unrecoverable_slots.append(slot)
                cur_day += timedelta(days=1)

            if uncertain_days:
                pending_gaps[sym] = {
                    "missing_count": len(missing_slots),
                    "unverified_special_days": uncertain_days,
                }

            # Per-symbol HTTP 422 quarantine check: skip until backoff expires so
            # invalid symbols do not burn shared daily budget or stall valid symbols.
            sym_422 = invalid_422_map.get(sym)
            if recoverable_slots and isinstance(sym_422, dict):
                next_retry_str = str(sym_422.get("next_retry_at") or "")
                if next_retry_str and next_retry_str > sym_now.isoformat():
                    pending_gaps[sym] = {
                        "missing_count": len(missing_slots),
                        "recoverable_count": len(recoverable_slots),
                        "potentially_unrecoverable_count": len(unrecoverable_slots),
                        "first_missing": missing_slots[0] if missing_slots else "",
                        "last_missing": missing_slots[-1] if missing_slots else "",
                        "unverified_special_days": uncertain_days,
                        "invalid_symbol_422_backoff": True,
                        "next_retry_at": next_retry_str,
                        "error": str(sym_422.get("error") or "invalid symbol (422 backoff)"),
                    }
                    continue

            # Coalesce consecutive gaps cleanly into <= SAFE_CHUNK_SPAN_DAYS chunks,
            # then order newest-first so current session intervals execute before backlog.
            fetch_ranges = _coalesce_missing_slots(recoverable_slots)
            fetch_ranges.sort(key=lambda pair: pair[1], reverse=True)
            sym_err = ""
            conflict_count = 0
            conflict_marks_pending: list[tuple[str, str]] = []
            fetched_any_valid = False
            for req_start, req_end in fetch_ranges:
                raw, attempts, fetch_err, fetch_started, fetch_finished = self._fetch_range_bounded(
                    sym,
                    req_start,
                    req_end,
                    max_retries=max_retries,
                    retry_delay_s=delay_s,
                    now_fn=_current_now,
                )
                total_retry_attempts += attempts
                if fetch_err and not raw:
                    sym_err = fetch_err
                    if _is_invalid_symbol_422(sym_err):
                        prev_count = int((invalid_422_map.get(sym) or {}).get("count") or 0)
                        tier_idx = min(len(_INVALID_422_BACKOFF_TIERS_S) - 1, prev_count)
                        backoff_s = _INVALID_422_BACKOFF_TIERS_S[tier_idx]
                        invalid_422_map[sym] = {
                            "count": prev_count + 1,
                            "backoff_s": backoff_s,
                            "error": sym_err[:240],
                            "last_seen_at": fetch_finished.isoformat(),
                            "next_retry_at": (
                                fetch_finished + timedelta(seconds=backoff_s)
                            ).isoformat(),
                        }
                        invalid_422_dirty = True
                        break
                    had_fetch_error = True
                    self._last_error = f"{sym}: {sym_err}"
                    break
                fetched_any_valid = True
                batch = validate_and_partition_15m_candles(
                    sym,
                    raw,
                    now_ist=fetch_finished,
                    fetch_started_at=fetch_started,
                    security_category=self._security_category,
                    provider="FYERS",
                )
                if batch.quarantined:
                    quarantined_this_cycle.extend(batch.quarantined)
                if batch.deferred:
                    deferred_total += len(batch.deferred)
                if batch.valid_rows:
                    collected_at = fetch_finished.isoformat()
                    guard_now = self._storage_guard_light(now_ist=fetch_finished)
                    if guard_now["storage_blocked"]:
                        self._last_error = guard_now["alert_message"]
                        break
                    con_w = self._connect()
                    try:
                        stamps_check = [r.candle_time for r in batch.valid_rows]
                        existing_ohlcv: dict[str, tuple[float, float, float, float, int, str]] = {}
                        for idx_s in range(0, len(stamps_check), 300):
                            chunk_st = stamps_check[idx_s : idx_s + 300]
                            ph = ",".join("?" for _ in chunk_st)
                            for ex_ts, ex_o, ex_h, ex_l, ex_c, ex_v, ex_src in con_w.execute(
                                f"SELECT candle_time, open, high, low, close, volume, source "
                                f"FROM candle_buffer WHERE symbol = ? AND candle_time IN ({ph})",
                                [sym, *chunk_st],
                            ).fetchall():
                                existing_ohlcv[str(ex_ts)] = (
                                    float(ex_o),
                                    float(ex_h),
                                    float(ex_l),
                                    float(ex_c),
                                    int(ex_v),
                                    str(ex_src or "fyers"),
                                )
                        clean_to_insert: list[Validated15mRow] = []
                        upgrade_ws_rows: list[tuple[str, str]] = []
                        for row in batch.valid_rows:
                            prev = existing_ohlcv.get(row.candle_time)
                            if prev is None:
                                clean_to_insert.append(row)
                                continue
                            if (
                                abs(prev[0] - row.open) <= 1e-6
                                and abs(prev[1] - row.high) <= 1e-6
                                and abs(prev[2] - row.low) <= 1e-6
                                and abs(prev[3] - row.close) <= 1e-6
                                and prev[4] == row.volume
                            ):
                                if prev[5] == "fyers_ws":
                                    upgrade_ws_rows.append((sym, row.candle_time))
                                continue
                            conflict_count += 1
                            conflict_marks_pending.append((sym, row.candle_time))
                            quarantined_this_cycle.append(
                                QuarantinedCandle(
                                    symbol=sym,
                                    raw_stamp=row.candle_time,
                                    reason=(
                                        "EC2 buffer OHLCV conflict kept existing: "
                                        f"buf={prev[3]}/{prev[4]} "
                                        f"vs broker={row.close}/{row.volume}"
                                    ),
                                    raw_payload={
                                        "existing": {
                                            "o": prev[0],
                                            "h": prev[1],
                                            "l": prev[2],
                                            "c": prev[3],
                                            "v": prev[4],
                                        },
                                        "incoming": {
                                            "o": row.open,
                                            "h": row.high,
                                            "l": row.low,
                                            "c": row.close,
                                            "v": row.volume,
                                        },
                                    },
                                )
                            )
                        if clean_to_insert or upgrade_ws_rows or conflict_marks_pending:
                            with con_w:
                                if clean_to_insert:
                                    before = con_w.total_changes
                                    con_w.executemany(
                                        "INSERT OR IGNORE INTO candle_buffer "
                                        "(symbol, candle_time, interval, open, high, low, close, "
                                        "volume, source, collected_at) "
                                        "VALUES (?,?,?,?,?,?,?,?,?,?)",
                                        [
                                            (
                                                sym,
                                                row.candle_time,
                                                BASE_STORE_INTERVAL,
                                                row.open,
                                                row.high,
                                                row.low,
                                                row.close,
                                                row.volume,
                                                "fyers",
                                                collected_at,
                                            )
                                            for row in clean_to_insert
                                        ],
                                    )
                                    new_count = con_w.total_changes - before
                                    inserted_total += new_count
                                    con_w.executemany(
                                        "INSERT OR IGNORE INTO candle_revisions "
                                        "(symbol, candle_time, interval, revision) "
                                        "VALUES (?,?,?,1)",
                                        [
                                            (sym, row.candle_time, BASE_STORE_INTERVAL)
                                            for row in clean_to_insert
                                        ],
                                    )
                                    con_w.executemany(
                                        "INSERT OR IGNORE INTO candle_delta_events "
                                        "(symbol, candle_time, interval, revision, kind, "
                                        "created_at) VALUES (?,?,?,1,'new',?)",
                                        [
                                            (
                                                sym,
                                                row.candle_time,
                                                BASE_STORE_INTERVAL,
                                                collected_at,
                                            )
                                            for row in clean_to_insert
                                        ],
                                    )
                                    if new_count > 0:
                                        self._unacked_hint = None
                                        delta_events_added = True
                                if upgrade_ws_rows:
                                    con_w.executemany(
                                        "UPDATE candle_buffer SET source = 'fyers' "
                                        "WHERE symbol = ? AND candle_time = ? "
                                        "AND source = 'fyers_ws'",
                                        upgrade_ws_rows,
                                    )
                                if conflict_marks_pending:
                                    con_w.executemany(
                                        "INSERT INTO candle_conflict_marks "
                                        "(symbol, candle_time, interval, revision, reason, "
                                        "marked_at) VALUES "
                                        "(?,?,?,1,'buffer_conflict_kept_existing',?) "
                                        "ON CONFLICT(symbol, candle_time, interval) DO UPDATE SET "
                                        "reason = excluded.reason, marked_at = excluded.marked_at",
                                        [
                                            (s, ts, BASE_STORE_INTERVAL, collected_at)
                                            for s, ts in conflict_marks_pending
                                        ],
                                    )
                    finally:
                        con_w.close()

            if fetched_any_valid and sym in invalid_422_map:
                invalid_422_map.pop(sym, None)
                invalid_422_dirty = True

            # Truthful post-write gap check (never hide partial broker responses or conflicts)
            con_ro2 = self._connect(readonly=True)
            try:
                stored_after = {
                    str(r[0])
                    for r in con_ro2.execute(
                        "SELECT candle_time FROM candle_buffer "
                        "WHERE symbol = ? AND candle_time >= ?",
                        (sym, f"{scan_from_day.isoformat()} 00:00:00"),
                    ).fetchall()
                }
            finally:
                con_ro2.close()
            still_missing = [s for s in missing_slots if s not in stored_after]
            still_recoverable = [s for s in recoverable_slots if s not in stored_after]
            still_unrecoverable = [s for s in unrecoverable_slots if s not in stored_after]
            if still_missing or sym_err or conflict_count > 0:
                pending_gaps[sym] = {
                    "missing_count": len(still_missing),
                    "recoverable_count": len(still_recoverable),
                    "potentially_unrecoverable_count": len(still_unrecoverable),
                    "first_missing": still_missing[0] if still_missing else "",
                    "last_missing": still_missing[-1] if still_missing else "",
                    "unverified_special_days": uncertain_days,
                    "conflict_count": conflict_count,
                    "error": sym_err,
                }
            # Venue rate limiting stops this cycle immediately: continuing to
            # the next symbol would only re-hit the same 429/circuit wall.
            # Per-symbol 422 errors stay isolated and do NOT break the cycle.
            if sym_err and any(
                tok in sym_err.lower()
                for tok in ("429", "rate limit", "circuit open", "too many requests", "budget shed")
            ):
                break

        if invalid_422_dirty:
            self._save_invalid_422_map(invalid_422_map)

        if delta_events_added:
            self._notify_delta_waiters()

        if quarantined_this_cycle:
            append_quarantine_records(self._quarantine_path, quarantined_this_cycle)
            self._quarantined_total += len(quarantined_this_cycle)
            for q in quarantined_this_cycle[-MAX_QUARANTINE_SAMPLES:]:
                self._quarantine_samples.append(
                    {"symbol": q.symbol, "stamp": q.raw_stamp, "reason": q.reason}
                )
            self._quarantine_samples = self._quarantine_samples[-MAX_QUARANTINE_SAMPLES:]

        cycle_end_now = _current_now()
        guard_after = self._enforce_storage_guard(now_ist=cycle_end_now, live_symbols=sub.symbols)
        if not had_fetch_error and not guard_after["storage_blocked"]:
            self._last_error = ""
        if not guard_after["storage_blocked"] and not had_fetch_error:
            self._last_successful_collect_at = cycle_end_now.isoformat()

        state = "HEALTHY"
        if guard_after["storage_blocked"]:
            state = "STORAGE_BLOCKED"
        elif pending_gaps or had_fetch_error:
            state = "DEGRADED"

        is_complete = (
            not guard_after["storage_blocked"] and not pending_gaps and not had_fetch_error
        )
        result = {
            "ok": not guard_after["storage_blocked"],
            "complete": is_complete,
            "state": state,
            "inserted_this_cycle": inserted_total,
            "deferred_this_cycle": deferred_total,
            "retry_attempts": total_retry_attempts,
            "subscription_version": sub.version,
            "subscribed_symbols": list(sub.symbols),
            "broker_available": True,
            "broker_status": broker_msg,
            "last_collected_candle": guard_after["latest_buffered"] or "",
            "last_successful_collect_at": self._last_successful_collect_at,
            "fyers_chunk_span_days": SAFE_CHUNK_SPAN_DAYS,
            "pending_gaps": pending_gaps,
            "invalid_symbols_422": invalid_422_map,
            "invalid_symbols_422_count": len(invalid_422_map),
            "ws_status": self._ws_status,
            "last_tick_at": self._last_ws_tick_at,
            "last_ws_bar_at": self._last_ws_bar_at,
            "ws_bars_inserted": self._ws_bars_inserted,
            "ws_ticks_seen": self._ws_ticks_seen,
            "single_collector_owner": True,
            "server_sha": os.environ.get("VAYREN_SERVER_SHA", ""),
            "quarantined_count": self._quarantined_total,
            "quarantined_samples": list(self._quarantine_samples),
            "last_error": self._last_error or guard_after["alert_message"],
            **guard_after,
        }
        alerts, sync_lag_s, last_ack_at = self._evaluate_durable_alerts(
            now_ist=cycle_end_now,
            guard=guard_after,
            broker_ok=True,
            broker_msg=broker_msg,
            pending_gaps=pending_gaps,
            quarantined_this_cycle=len(quarantined_this_cycle),
        )
        result["alerts"] = alerts
        result["sync_lag_seconds"] = sync_lag_s
        result["last_ack_at"] = last_ack_at
        atomic_write_json(self._status_path, result)
        return result

    def _symbol_gap_snapshot(
        self, sym: str, *, now_naive: datetime, lookback_days: int
    ) -> dict[str, Any]:
        """Calendar/buffer gap math for one symbol. Pure reads — no fetches."""
        scan_from_day = now_naive.date() - timedelta(days=max(0, int(lookback_days)))
        fyers_floor_day = now_naive.date() - timedelta(days=FYERS_15M_MAX_LOOKBACK_DAYS - 1)
        scan_to_day = now_naive.date()
        con_ro = self._connect(readonly=True)
        try:
            stored = {
                str(r[0])
                for r in con_ro.execute(
                    "SELECT candle_time FROM candle_buffer WHERE symbol = ? AND candle_time >= ?",
                    (sym, f"{scan_from_day.isoformat()} 00:00:00"),
                ).fetchall()
            }
        finally:
            con_ro.close()
        missing: list[str] = []
        recoverable: list[str] = []
        unrecoverable: list[str] = []
        uncertain: list[str] = []
        cur_day = scan_from_day
        while cur_day <= scan_to_day:
            sp_status, _ = special_session_status(cur_day)
            if sp_status == "UNVERIFIED":
                uncertain.append(cur_day.isoformat())
                cur_day += timedelta(days=1)
                continue
            if is_nse_trading_day(cur_day):
                slots, _is_sp = expected_closed_15m_slots_for_day(
                    cur_day,
                    now_ist=now_naive,
                    security_category=self._security_category,
                )
                for slot in slots:
                    if slot not in stored:
                        missing.append(slot)
                        if cur_day >= fyers_floor_day:
                            recoverable.append(slot)
                        else:
                            unrecoverable.append(slot)
            cur_day += timedelta(days=1)
        return {
            "missing": missing,
            "recoverable": recoverable,
            "unrecoverable": unrecoverable,
            "uncertain_days": uncertain,
        }

    def audit_backlog(self, *, now_ist: datetime | None = None) -> dict[str, Any]:
        """Read-only LIVE vs non-LIVE backlog audit. Never ACKs/deletes.

        Splits unacked buffer rows by whether the symbol belongs to the
        current authoritative LIVE subscription, so legacy non-LIVE bulk
        (e.g. the Dec-8 1753-symbol era) is visible separately from real
        LIVE pending data. No broker calls are made.
        """
        now_naive = _to_naive_ist_dt(now_ist)
        live_syms = tuple(self.get_subscription().symbols or ())
        live_set = {normalize_store_symbol(s) for s in live_syms}
        con_ro = self._connect(readonly=True)
        try:
            day_rows = con_ro.execute(
                "SELECT substr(candle_time,1,10) AS d, COUNT(*), "
                "SUM(CASE WHEN ack_at IS NULL THEN 1 ELSE 0 END) "
                "FROM candle_buffer GROUP BY d"
            ).fetchall()
            live_day_rows: dict[str, tuple[int, int]] = {}
            if live_set:
                placeholders = ",".join("?" for _ in live_set)
                for day_r, total_r, unacked_r in con_ro.execute(
                    f"SELECT substr(candle_time,1,10) AS d, COUNT(*), "
                    f"SUM(CASE WHEN ack_at IS NULL THEN 1 ELSE 0 END) "
                    f"FROM candle_buffer WHERE symbol IN ({placeholders}) GROUP BY d",
                    sorted(live_set),
                ).fetchall():
                    live_day_rows[str(day_r)] = (int(total_r or 0), int(unacked_r or 0))
            distinct_syms = con_ro.execute(
                "SELECT COUNT(DISTINCT symbol) FROM candle_buffer"
            ).fetchone()[0]
            max_candle = con_ro.execute("SELECT MAX(candle_time) FROM candle_buffer").fetchone()[0]
        finally:
            con_ro.close()
        live_unacked = 0
        nonlive_unacked = 0
        live_acked = 0
        nonlive_acked = 0
        per_day: dict[str, dict[str, int]] = {}
        oldest_live = ""
        oldest_nonlive = ""
        for day_r, total_r, unacked_r in day_rows:
            day_s = str(day_r)
            tot = int(total_r or 0)
            una = int(unacked_r or 0)
            live_tot, live_una = live_day_rows.get(day_s, (0, 0))
            nonlive_tot = tot - live_tot
            nonlive_una = una - live_una
            per_day[day_s] = {"total": tot, "unacked": una, "acked": tot - una}
            live_unacked += live_una
            live_acked += live_tot - live_una
            nonlive_unacked += nonlive_una
            nonlive_acked += nonlive_tot - nonlive_una
            if live_una > 0 and (not oldest_live or day_s < oldest_live):
                oldest_live = day_s
            if nonlive_una > 0 and (not oldest_nonlive or day_s < oldest_nonlive):
                oldest_nonlive = day_s
        return {
            "generated_at": now_naive.isoformat(),
            "live_symbols": list(live_syms),
            "live_symbol_count": len(live_syms),
            "distinct_symbols_in_buffer": int(distinct_syms or 0),
            "latest_buffered_candle": str(max_candle or ""),
            "live_unacked_rows": live_unacked,
            "live_acked_rows": live_acked,
            "nonlive_unacked_rows": nonlive_unacked,
            "nonlive_acked_rows": nonlive_acked,
            "oldest_live_unacked_day": oldest_live,
            "oldest_nonlive_unacked_day": oldest_nonlive,
            "per_day": {k: per_day[k] for k in sorted(per_day)},
            "note": "audit only — no ACK, delete or prune performed",
        }

    def build_recovery_plan(
        self, *, now_ist: datetime | None = None, lookback_days: int = 7
    ) -> dict[str, Any]:
        """Dry-run recovery plan for subscribed symbols. Fetches nothing.

        Computes exactly which closed-15m slots are missing per LIVE symbol
        and which fetch ranges a real recovery cycle would request, so an
        operator can verify scope before any broker call is spent.
        """
        now_naive = _to_naive_ist_dt(now_ist)
        sub = self.get_subscription()
        symbols_out: dict[str, Any] = {}
        total_missing = 0
        total_recoverable = 0
        for sym in sub.symbols:
            gap = self._symbol_gap_snapshot(sym, now_naive=now_naive, lookback_days=lookback_days)
            ranges = _coalesce_missing_slots(gap["recoverable"])
            total_missing += len(gap["missing"])
            total_recoverable += len(gap["recoverable"])
            symbols_out[sym] = {
                "missing_count": len(gap["missing"]),
                "recoverable_count": len(gap["recoverable"]),
                "potentially_unrecoverable_count": len(gap["unrecoverable"]),
                "first_missing": gap["missing"][0] if gap["missing"] else "",
                "last_missing": gap["missing"][-1] if gap["missing"] else "",
                "uncertain_days": gap["uncertain_days"],
                "fetch_ranges": [{"start": str(a), "end": str(b)} for a, b in ranges],
            }
        return {
            "generated_at": now_naive.isoformat(),
            "lookback_days": int(lookback_days),
            "symbol_count": len(sub.symbols),
            "total_missing": total_missing,
            "total_recoverable": total_recoverable,
            "symbols": symbols_out,
            "note": "dry-run only — no broker fetch performed",
        }

    def pull_candles(
        self,
        *,
        symbols: Sequence[str] | None = None,
        since_by_symbol: Mapping[str, str] | None = None,
        limit: int = 1500,
        include_status: bool = True,
    ) -> dict[str, Any]:
        """Fetch unacknowledged buffered closed 15m candles in ascending order.

        ``include_status=False`` skips the expensive full status/guard snapshot
        for high-frequency drain loops; callers refresh status once per cycle.
        """
        sub = self.get_subscription()
        target_syms = (
            list(normalize_selected_symbols(symbols)) if symbols is not None else list(sub.symbols)
        )
        if not target_syms:
            empty_payload: dict[str, Any] = {
                "ok": True,
                "subscription_version": sub.version,
                "symbols": [],
                "candles": [],
                "has_more": False,
            }
            if include_status:
                empty_payload["status"] = self.status()
            return empty_payload
        max_rows = max(1, min(2000, int(limit)))
        since_map = {str(k).upper(): str(v) for k, v in (since_by_symbol or {}).items()}
        rows_out: list[dict[str, Any]] = []
        con = self._connect(readonly=True)
        try:
            query = (
                "SELECT symbol, candle_time, interval, open, high, low, close, volume, source "
                "FROM candle_buffer WHERE ack_at IS NULL "
            )
            params: list[Any] = []
            if target_syms:
                placeholders = ",".join("?" for _ in target_syms)
                query += f"AND symbol IN ({placeholders}) "
                params.extend(target_syms)
            query += "ORDER BY candle_time ASC, symbol ASC LIMIT ?"
            params.append(max_rows + 1)
            fetched = con.execute(query, params).fetchall()
        finally:
            con.close()

        has_more = len(fetched) > max_rows
        for sym, ts, iv, o, h, low, c, v, src in fetched[:max_rows]:
            floor = since_map.get(str(sym).upper(), "")
            if floor and str(ts) <= floor:
                continue
            rows_out.append(
                {
                    "symbol": sym,
                    "candle_time": ts,
                    "interval": iv,
                    "open": float(o),
                    "high": float(h),
                    "low": float(low),
                    "close": float(c),
                    "volume": int(v),
                    "source": str(src),
                }
            )
        payload: dict[str, Any] = {
            "ok": True,
            "subscription_version": sub.version,
            "symbols": target_syms,
            "candles": rows_out,
            "has_more": has_more,
        }
        if include_status:
            payload["status"] = self.status()
        return payload

    def _count_unacked_rows(self) -> int:
        con_ro = self._connect(readonly=True)
        try:
            row = con_ro.execute(
                "SELECT COUNT(*) FROM candle_buffer WHERE ack_at IS NULL"
            ).fetchone()
            return int(row[0] or 0) if row else 0
        finally:
            con_ro.close()

    def _record_ack_timestamp(self, now_ist: datetime) -> None:
        store = self._load_alert_store()
        now_iso = now_ist.isoformat()
        store["last_ack_at"] = now_iso
        store["updated_at"] = now_iso
        atomic_write_json(self._alerts_path, store)

    def ack_candles(
        self,
        items: Sequence[tuple[str, str] | Sequence[str]],
        *,
        ack_token: str = "",
        now_ist: datetime | None = None,
        include_status: bool = True,
    ) -> dict[str, Any]:
        """Explicitly acknowledge locally committed+verified candles.

        Never deletes unacknowledged rows; only stamps matching ``ack_at IS NULL`` pairs.
        ``include_status=False`` batches the ACK without a full guard/status scan.
        """
        validate_base_write_interval(BASE_STORE_INTERVAL)
        now_naive = _to_naive_ist_dt(now_ist)
        now_str = now_naive.isoformat()
        token_str = str(ack_token or "")
        pairs: list[tuple[str, str]] = []
        for entry in items:
            if not isinstance(entry, (list, tuple)) or len(entry) < 2:
                continue
            with contextlib.suppress(ValueError):
                pairs.append((normalize_store_symbol(entry[0]), str(entry[1]).strip()))

        acked_count = 0
        if pairs:
            con = self._connect()
            try:
                with con:
                    before = con.total_changes
                    con.executemany(
                        "UPDATE candle_buffer SET ack_at = ?, ack_token = ? "
                        "WHERE symbol = ? AND candle_time = ? "
                        "AND interval = ? AND ack_at IS NULL",
                        [(now_str, token_str, sym, ts, BASE_STORE_INTERVAL) for sym, ts in pairs],
                    )
                    acked_count = con.total_changes - before
            finally:
                con.close()

        if include_status:
            st = self.status(now_ist=now_naive, _ack_happened=bool(pairs and acked_count > 0))
            return {
                "ok": True,
                "acked_count": acked_count,
                "remaining_unacked": st["unacked_rows"],
                "status": st,
            }
        if pairs and acked_count > 0:
            self._record_ack_timestamp(now_naive)
            if self._unacked_hint is not None:
                self._unacked_hint = max(0, self._unacked_hint - acked_count)
            else:
                self._unacked_hint = self._count_unacked_rows()
        elif self._unacked_hint is None:
            self._unacked_hint = self._count_unacked_rows()
        return {
            "ok": True,
            "acked_count": acked_count,
            "remaining_unacked": self._unacked_hint,
        }

    def pull_delta(
        self,
        *,
        symbols: Sequence[str] | None = None,
        cursors: Mapping[str, int] | None = None,
        limit: int = 1500,
        include_pending: bool = True,
        include_status: bool = True,
    ) -> dict[str, Any]:
        """Fetch new/pending/revised candles for target symbols using durable cursors.

        Only symbols explicitly requested (or the current EC2 subscription) are
        returned; unrelated legacy backlog symbols are never auto-imported.
        Superseded revisions are collapsed to the newest event per candle while
        still advancing cursors past every fetched event.
        """
        sub = self.get_subscription()
        target_syms = (
            list(normalize_selected_symbols(symbols)) if symbols is not None else list(sub.symbols)
        )
        if not target_syms:
            empty: dict[str, Any] = {
                "ok": True,
                "subscription_version": sub.version,
                "symbols": [],
                "candles": [],
                "has_more": False,
                "max_event_id_by_symbol": {},
            }
            if include_status:
                empty["status"] = self.status()
            return empty
        max_rows = max(1, min(5000, int(limit)))
        cursor_map = {str(k).upper(): max(0, int(v or 0)) for k, v in (cursors or {}).items()}
        # Global lower bound: no event at or below the smallest per-symbol cursor
        # can match any requested symbol, so the ordered scan can start there.
        min_cursor = min((cursor_map.get(sym, 0) for sym in target_syms), default=0)
        fetched_events: list[tuple[Any, ...]] = []
        pending_all: list[tuple[Any, ...]] = []
        has_more = False
        con = self._connect(readonly=True)
        try:
            for start in range(0, len(target_syms), 400):
                chunk = target_syms[start : start + 400]
                values = ",".join("(?,?)" for _ in chunk)
                params: list[Any] = []
                for sym in chunk:
                    params.extend([sym, cursor_map.get(sym, 0)])
                params.extend([min_cursor, max_rows + 1])
                rows = con.execute(
                    f"WITH c(symbol, cursor) AS (VALUES {values}) "
                    "SELECT e.event_id, e.symbol, e.candle_time, e.interval, e.revision, e.kind, "
                    "b.open, b.high, b.low, b.close, b.volume, b.source, b.collected_at, b.ack_at "
                    "FROM c JOIN candle_delta_events e "
                    "ON e.symbol = c.symbol AND e.event_id > c.cursor "
                    "AND e.event_id > ? "
                    "LEFT JOIN candle_buffer b ON b.symbol = e.symbol "
                    "AND b.candle_time = e.candle_time AND b.interval = e.interval "
                    "ORDER BY e.event_id ASC LIMIT ?",
                    params,
                ).fetchall()
                if len(rows) > max_rows:
                    has_more = True
                fetched_events.extend(rows)
            if include_pending:
                for start in range(0, len(target_syms), 400):
                    chunk = target_syms[start : start + 400]
                    ph = ",".join("?" for _ in chunk)
                    rows = con.execute(
                        "SELECT b.symbol, b.candle_time, b.interval, b.open, b.high, b.low, "
                        "b.close, b.volume, b.source, b.collected_at, "
                        "COALESCE(r.revision, 1), COALESCE(e.event_id, 0), "
                        "COALESCE(e.kind, 'pending') "
                        "FROM candle_buffer b "
                        "LEFT JOIN candle_revisions r ON r.symbol = b.symbol "
                        "AND r.candle_time = b.candle_time AND r.interval = b.interval "
                        "LEFT JOIN candle_delta_events e ON e.symbol = b.symbol "
                        "AND e.candle_time = b.candle_time AND e.interval = b.interval "
                        "AND e.revision = COALESCE(r.revision, 1) "
                        f"WHERE b.ack_at IS NULL AND b.symbol IN ({ph}) "
                        "ORDER BY b.candle_time ASC, b.symbol ASC LIMIT ?",
                        [*chunk, max_rows + 1],
                    ).fetchall()
                    if len(rows) > max_rows:
                        has_more = True
                    pending_all.extend(rows)
        finally:
            con.close()
        # Order events globally by durable event_id, then apply the batch cap.
        # Cursors only advance over fetched events, so no event can be skipped.
        fetched_events.sort(key=lambda r: int(r[0] or 0))
        if len(fetched_events) > max_rows:
            has_more = True
            fetched_events = fetched_events[:max_rows]
        events_by_key: dict[tuple[str, str], dict[str, Any]] = {}
        max_event_by_symbol: dict[str, int] = {}
        for (
            event_id,
            sym,
            ts,
            iv,
            rev,
            kind,
            o,
            h,
            low,
            c,
            v,
            src,
            col,
            ack,
        ) in fetched_events:
            sym_s = str(sym).upper()
            eid = int(event_id or 0)
            if eid > max_event_by_symbol.get(sym_s, 0):
                max_event_by_symbol[sym_s] = eid
            if o is None:
                continue
            key = (sym_s, str(ts))
            prev = events_by_key.get(key)
            if prev is None or eid >= int(prev["event_id"]):
                events_by_key[key] = {
                    "event_id": eid,
                    "symbol": sym_s,
                    "candle_time": str(ts),
                    "interval": str(iv or BASE_STORE_INTERVAL),
                    "open": float(o),
                    "high": float(h),
                    "low": float(low),
                    "close": float(c),
                    "volume": int(v),
                    "source": str(src or ""),
                    "revision": max(1, int(rev or 1)),
                    "kind": str(kind or "new"),
                    "acked": ack is not None,
                    "collected_at": str(col or ""),
                }
        pending_all.sort(key=lambda r: (str(r[1]), str(r[0])))
        if len(pending_all) > max_rows:
            has_more = True
            pending_all = pending_all[:max_rows]
        pending_rows: list[dict[str, Any]] = []
        for (
            sym,
            ts,
            iv,
            o,
            h,
            low,
            c,
            v,
            src,
            col,
            rev,
            eid,
            kind,
        ) in pending_all:
            sym_s = str(sym).upper()
            pending_rows.append(
                {
                    "event_id": int(eid or 0),
                    "symbol": sym_s,
                    "candle_time": str(ts),
                    "interval": str(iv or BASE_STORE_INTERVAL),
                    "open": float(o),
                    "high": float(h),
                    "low": float(low),
                    "close": float(c),
                    "volume": int(v),
                    "source": str(src or ""),
                    "revision": max(1, int(rev or 1)),
                    "kind": str(kind or "pending"),
                    "acked": False,
                    "collected_at": str(col or ""),
                }
            )
        combined: dict[tuple[str, str], dict[str, Any]] = dict(events_by_key)
        for item in pending_rows:
            key = (item["symbol"], item["candle_time"])
            if key not in combined:
                combined[key] = item
        candles = sorted(combined.values(), key=lambda x: (str(x["candle_time"]), str(x["symbol"])))
        payload: dict[str, Any] = {
            "ok": True,
            "subscription_version": sub.version,
            "symbols": target_syms,
            "candles": candles,
            "has_more": has_more,
            "max_event_id_by_symbol": max_event_by_symbol,
        }
        if include_status:
            payload["status"] = self.status()
        return payload

    def reconcile_delta(
        self,
        *,
        symbols: Sequence[str] | None = None,
        limit: int = 1500,
        include_status: bool = True,
    ) -> dict[str, Any]:
        """Low-frequency fallback reconciliation snapshot (read-only)."""
        sub = self.get_subscription()
        target_syms = (
            list(normalize_selected_symbols(symbols)) if symbols is not None else list(sub.symbols)
        )
        max_rows = max(1, min(5000, int(limit)))
        max_map: dict[str, int] = {}
        unacked: list[dict[str, Any]] = []
        conflicts: list[dict[str, Any]] = []
        has_more = False
        if target_syms:
            con = self._connect(readonly=True)
            try:
                for start in range(0, len(target_syms), 400):
                    chunk = target_syms[start : start + 400]
                    ph = ",".join("?" for _ in chunk)
                    for sym, mx in con.execute(
                        f"SELECT symbol, MAX(event_id) FROM candle_delta_events "
                        f"WHERE symbol IN ({ph}) GROUP BY symbol",
                        chunk,
                    ).fetchall():
                        max_map[str(sym).upper()] = int(mx or 0)
                    rows = con.execute(
                        "SELECT b.symbol, b.candle_time, b.interval, b.open, b.high, b.low, "
                        "b.close, b.volume, b.source, b.collected_at, "
                        "COALESCE(r.revision, 1), COALESCE(e.event_id, 0) "
                        "FROM candle_buffer b "
                        "LEFT JOIN candle_revisions r ON r.symbol = b.symbol "
                        "AND r.candle_time = b.candle_time AND r.interval = b.interval "
                        "LEFT JOIN candle_delta_events e ON e.symbol = b.symbol "
                        "AND e.candle_time = b.candle_time AND e.interval = b.interval "
                        "AND e.revision = COALESCE(r.revision, 1) "
                        f"WHERE b.ack_at IS NULL AND b.symbol IN ({ph}) "
                        "ORDER BY b.candle_time ASC, b.symbol ASC LIMIT ?",
                        [*chunk, max_rows + 1],
                    ).fetchall()
                    if len(rows) > max_rows:
                        has_more = True
                        rows = rows[:max_rows]
                    for sym, ts, iv, o, h, low, c, v, src, col, rev, eid in rows:
                        unacked.append(
                            {
                                "event_id": int(eid or 0),
                                "symbol": str(sym).upper(),
                                "candle_time": str(ts),
                                "interval": str(iv or BASE_STORE_INTERVAL),
                                "open": float(o),
                                "high": float(h),
                                "low": float(low),
                                "close": float(c),
                                "volume": int(v),
                                "source": str(src or ""),
                                "revision": max(1, int(rev or 1)),
                                "kind": "pending",
                                "acked": False,
                                "collected_at": str(col or ""),
                            }
                        )
                    conflict_rows = con.execute(
                        f"SELECT symbol, candle_time, interval, revision, reason, marked_at "
                        f"FROM candle_conflict_marks WHERE symbol IN ({ph}) "
                        "ORDER BY marked_at ASC LIMIT 100",
                        chunk,
                    ).fetchall()
                    for sym, ts, iv, rev, reason, marked_at in conflict_rows:
                        conflicts.append(
                            {
                                "symbol": str(sym).upper(),
                                "candle_time": str(ts),
                                "interval": str(iv or BASE_STORE_INTERVAL),
                                "revision": int(rev or 1),
                                "reason": str(reason or ""),
                                "marked_at": str(marked_at or ""),
                            }
                        )
            finally:
                con.close()
        payload: dict[str, Any] = {
            "ok": True,
            "subscription_version": sub.version,
            "symbols": target_syms,
            "unacked": unacked,
            "max_event_id_by_symbol": max_map,
            "conflicts": conflicts,
            "has_more": has_more,
        }
        if include_status:
            payload["status"] = self.status()
        return payload

    @staticmethod
    def _delta_batch_digest(items: Sequence[Mapping[str, Any]]) -> str:
        canonical = sorted(
            (
                str(i.get("symbol") or "").upper(),
                str(i.get("candle_time") or ""),
                max(1, int(i.get("revision") or 1)),
            )
            for i in items
        )
        raw = json.dumps(canonical, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    def ack_delta(
        self,
        *,
        batch_id: str,
        items: Sequence[Any],
        digest: str = "",
        consumer_id: str = "",
        ack_token: str = "",
        now_ist: datetime | None = None,
        include_status: bool = False,
    ) -> dict[str, Any]:
        """Revision-aware, batch-idempotent ACK for sync v2.

        Never deletes rows; never ACKs stale/conflicting/unknown revisions.
        Replaying the same ``batch_id`` + payload returns the stored response.
        """
        batch = str(batch_id or "").strip()
        if not batch:
            return {
                "ok": False,
                "rejected": True,
                "error": "batch_id_required",
                "acked_count": 0,
                "rejected_count": len(items),
            }
        clean: list[dict[str, Any]] = []
        for entry in items:
            if isinstance(entry, Mapping):
                sym_raw = entry.get("symbol")
                ts_raw = entry.get("candle_time")
                rev_raw = entry.get("revision", 1)
                eid_raw = entry.get("event_id", 0)
            elif isinstance(entry, (list, tuple)) and len(entry) >= 2:
                sym_raw = entry[0]
                ts_raw = entry[1]
                rev_raw = entry[2] if len(entry) >= 3 else 1
                eid_raw = entry[3] if len(entry) >= 4 else 0
            else:
                continue
            with contextlib.suppress(ValueError):
                clean.append(
                    {
                        "symbol": normalize_store_symbol(str(sym_raw)),
                        "candle_time": str(ts_raw or "").strip(),
                        "revision": int(rev_raw if rev_raw is not None else 1),
                        "event_id": max(0, int(eid_raw or 0)),
                    }
                )
        computed_digest = self._delta_batch_digest(clean)
        now_naive = _to_naive_ist_dt(now_ist)
        now_str = now_naive.isoformat()
        token = str(ack_token or f"delta-{batch}")[:120]
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            existing = con.execute(
                "SELECT digest, response_json FROM sync_ack_batches WHERE batch_id = ?",
                (batch,),
            ).fetchone()
            if existing is not None:
                stored_digest = str(existing[0] or "")
                con.rollback()
                if stored_digest != computed_digest or (digest and str(digest) != stored_digest):
                    return {
                        "ok": False,
                        "rejected": True,
                        "error": "batch_id_conflict_digest_mismatch",
                        "batch_id": batch,
                        "acked_count": 0,
                        "rejected_count": len(clean),
                    }
                with contextlib.suppress(ValueError):
                    stored = json.loads(str(existing[1] or "{}"))
                    if isinstance(stored, dict):
                        stored["idempotent_replay"] = True
                        return stored
                return {
                    "ok": True,
                    "batch_id": batch,
                    "digest": stored_digest,
                    "acked_count": 0,
                    "rejected_count": 0,
                    "idempotent_replay": True,
                }
            if digest and str(digest) != computed_digest:
                con.rollback()
                return {
                    "ok": False,
                    "rejected": True,
                    "error": "digest_mismatch",
                    "batch_id": batch,
                    "acked_count": 0,
                    "rejected_count": len(clean),
                }
            acked_count = 0
            already_acked_count = 0
            rejected: list[dict[str, Any]] = []
            for item in clean:
                sym = str(item["symbol"])
                ts = str(item["candle_time"])
                rev = int(item["revision"])
                eid = int(item["event_id"])
                row = con.execute(
                    "SELECT ack_at FROM candle_buffer "
                    "WHERE symbol = ? AND candle_time = ? AND interval = ?",
                    (sym, ts, BASE_STORE_INTERVAL),
                ).fetchone()
                if row is None:
                    rejected.append(
                        {
                            "symbol": sym,
                            "candle_time": ts,
                            "revision": rev,
                            "reason": "not_found",
                        }
                    )
                    continue
                rev_row = con.execute(
                    "SELECT revision FROM candle_revisions "
                    "WHERE symbol = ? AND candle_time = ? AND interval = ?",
                    (sym, ts, BASE_STORE_INTERVAL),
                ).fetchone()
                cur_rev = int(rev_row[0]) if rev_row else 1
                if rev < cur_rev:
                    rejected.append(
                        {
                            "symbol": sym,
                            "candle_time": ts,
                            "revision": rev,
                            "reason": "stale_revision",
                        }
                    )
                    continue
                if rev > cur_rev:
                    rejected.append(
                        {
                            "symbol": sym,
                            "candle_time": ts,
                            "revision": rev,
                            "reason": "conflicting_revision",
                        }
                    )
                    continue
                if eid > 0:
                    ev = con.execute(
                        "SELECT event_id FROM candle_delta_events "
                        "WHERE symbol = ? AND candle_time = ? AND interval = ? AND revision = ?",
                        (sym, ts, BASE_STORE_INTERVAL, rev),
                    ).fetchone()
                    if ev is None or int(ev[0] or 0) != eid:
                        rejected.append(
                            {
                                "symbol": sym,
                                "candle_time": ts,
                                "revision": rev,
                                "reason": "stale_or_unknown_event_id",
                            }
                        )
                        continue
                if row[0] is not None:
                    already_acked_count += 1
                    continue
                cur = con.execute(
                    "UPDATE candle_buffer SET ack_at = ?, ack_token = ? "
                    "WHERE symbol = ? AND candle_time = ? AND interval = ? "
                    "AND ack_at IS NULL",
                    (now_str, token, sym, ts, BASE_STORE_INTERVAL),
                )
                if cur.rowcount:
                    acked_count += 1
                else:
                    already_acked_count += 1
            remaining = int(
                con.execute("SELECT COUNT(*) FROM candle_buffer WHERE ack_at IS NULL").fetchone()[0]
                or 0
            )
            response: dict[str, Any] = {
                "ok": True,
                "batch_id": batch,
                "digest": computed_digest,
                "acked_count": acked_count,
                "already_acked_count": already_acked_count,
                "rejected_count": len(rejected),
                "rejected": rejected,
                "remaining_unacked": remaining,
            }
            con.execute(
                "INSERT INTO sync_ack_batches "
                "(batch_id, consumer_id, digest, acked_count, response_json, created_at) "
                "VALUES (?,?,?,?,?,?)",
                (
                    batch,
                    str(consumer_id or ""),
                    computed_digest,
                    acked_count,
                    json.dumps(response, separators=(",", ":")),
                    now_str,
                ),
            )
            con.commit()
        except Exception:
            with contextlib.suppress(Exception):
                con.rollback()
            raise
        finally:
            con.close()
        if acked_count > 0:
            self._unacked_hint = remaining
            self._record_ack_timestamp(now_naive)
        if include_status:
            response["status"] = self.status(now_ist=now_naive, _ack_happened=acked_count > 0)
        return response

    def _has_delta_events(self, symbols: Sequence[str], cursors: Mapping[str, int]) -> bool:
        con = self._connect(readonly=True)
        try:
            for start in range(0, len(symbols), 400):
                chunk = symbols[start : start + 400]
                ph = ",".join("?" for _ in chunk)
                rows = con.execute(
                    f"SELECT symbol, MAX(event_id) FROM candle_delta_events "
                    f"WHERE symbol IN ({ph}) GROUP BY symbol",
                    chunk,
                ).fetchall()
                for sym, mx in rows:
                    if int(mx or 0) > int(cursors.get(str(sym).upper(), 0)):
                        return True
            return False
        except sqlite3.Error:
            return False
        finally:
            con.close()

    def wait_for_delta(
        self,
        *,
        symbols: Sequence[str] | None = None,
        cursors: Mapping[str, int] | None = None,
        timeout_s: float = 10.0,
    ) -> dict[str, Any]:
        """Event-driven long-poll: wake when a durable delta event exceeds cursor."""
        sub = self.get_subscription()
        target_syms = (
            list(normalize_selected_symbols(symbols)) if symbols is not None else list(sub.symbols)
        )
        if not target_syms:
            return {"ok": True, "woke": False, "reason": "no_symbols"}
        timeout = max(0.0, min(15.0, float(timeout_s)))
        cursor_map = {str(k).upper(): max(0, int(v or 0)) for k, v in (cursors or {}).items()}
        deadline = time.monotonic() + timeout
        while True:
            if self._has_delta_events(target_syms, cursor_map):
                return {"ok": True, "woke": True}
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {"ok": True, "woke": False, "timeout": True}
            with self._delta_cond:
                if self._has_delta_events(target_syms, cursor_map):
                    return {"ok": True, "woke": True}
                self._delta_cond.wait(timeout=remaining)

    def acquire_worker_lease(
        self,
        *,
        consumer_id: str,
        mode: str = "v2",
        lease_seconds: int = 90,
        now_ist: datetime | None = None,
    ) -> dict[str, Any]:
        """Single active sync-worker lease across consumers/modes."""
        cid = str(consumer_id or "").strip()
        if not cid:
            return {"ok": False, "acquired": False, "error": "consumer_id_required"}
        now_naive = _to_naive_ist_dt(now_ist)
        now_str = now_naive.isoformat()
        lease_s = max(5, min(3600, int(lease_seconds)))
        until = (now_naive + timedelta(seconds=lease_s)).isoformat()
        mode_s = str(mode or "v2")
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            rows = con.execute(
                "SELECT consumer_id, mode, lease_until FROM sync_workers WHERE lease_until > ?",
                (now_str,),
            ).fetchall()
            holder: dict[str, Any] | None = None
            for r in rows:
                if str(r[0]) != cid:
                    holder = {
                        "consumer_id": str(r[0]),
                        "mode": str(r[1]),
                        "lease_until": str(r[2]),
                    }
                    break
            if holder is not None:
                con.rollback()
                return {
                    "ok": False,
                    "acquired": False,
                    "busy": True,
                    "holder": holder,
                    "now": now_str,
                }
            con.execute(
                "INSERT INTO sync_workers (consumer_id, mode, lease_until, updated_at) "
                "VALUES (?,?,?,?) ON CONFLICT(consumer_id) DO UPDATE SET "
                "mode = excluded.mode, lease_until = excluded.lease_until, "
                "updated_at = excluded.updated_at",
                (cid, mode_s, until, now_str),
            )
            con.execute("DELETE FROM sync_workers WHERE lease_until <= ?", (now_str,))
            con.commit()
        except Exception:
            with contextlib.suppress(Exception):
                con.rollback()
            raise
        finally:
            con.close()
        return {
            "ok": True,
            "acquired": True,
            "consumer_id": cid,
            "mode": mode_s,
            "lease_until": until,
        }

    def release_worker_lease(self, *, consumer_id: str) -> dict[str, Any]:
        cid = str(consumer_id or "").strip()
        if not cid:
            return {"ok": False, "error": "consumer_id_required"}
        con = self._connect()
        try:
            with con:
                cur = con.execute("DELETE FROM sync_workers WHERE consumer_id = ?", (cid,))
                released = int(cur.rowcount or 0)
        finally:
            con.close()
        return {"ok": True, "released": released > 0, "consumer_id": cid}

    def delta_status(self, *, now_ist: datetime | None = None) -> dict[str, Any]:
        now_str = _to_naive_ist_dt(now_ist).isoformat()
        con = self._connect(readonly=True)
        try:
            event_count = int(
                con.execute("SELECT COUNT(*) FROM candle_delta_events").fetchone()[0] or 0
            )
            latest_event_id = int(
                con.execute(
                    "SELECT COALESCE(MAX(event_id), 0) FROM candle_delta_events"
                ).fetchone()[0]
                or 0
            )
            revision_count = int(
                con.execute("SELECT COUNT(*) FROM candle_revisions").fetchone()[0] or 0
            )
            revised_count = int(
                con.execute("SELECT COUNT(*) FROM candle_revisions WHERE revision > 1").fetchone()[
                    0
                ]
                or 0
            )
            conflict_count = int(
                con.execute("SELECT COUNT(*) FROM candle_conflict_marks").fetchone()[0] or 0
            )
            conflicts = [
                {
                    "symbol": str(r[0]),
                    "candle_time": str(r[1]),
                    "revision": int(r[2] or 1),
                    "reason": str(r[3] or ""),
                    "marked_at": str(r[4] or ""),
                }
                for r in con.execute(
                    "SELECT symbol, candle_time, revision, reason, marked_at "
                    "FROM candle_conflict_marks ORDER BY marked_at DESC LIMIT 20"
                ).fetchall()
            ]
            ack_batch_count = int(
                con.execute("SELECT COUNT(*) FROM sync_ack_batches").fetchone()[0] or 0
            )
            unacked_rows = int(
                con.execute("SELECT COUNT(*) FROM candle_buffer WHERE ack_at IS NULL").fetchone()[0]
                or 0
            )
            leases = [
                {
                    "consumer_id": str(r[0]),
                    "mode": str(r[1]),
                    "lease_until": str(r[2]),
                    "updated_at": str(r[3]),
                }
                for r in con.execute(
                    "SELECT consumer_id, mode, lease_until, updated_at FROM sync_workers "
                    "WHERE lease_until > ?",
                    (now_str,),
                ).fetchall()
            ]
        finally:
            con.close()
        return {
            "ok": True,
            "event_count": event_count,
            "latest_event_id": latest_event_id,
            "revision_count": revision_count,
            "revised_count": revised_count,
            "conflict_count": conflict_count,
            "conflict_samples": conflicts,
            "ack_batch_count": ack_batch_count,
            "unacked_rows": unacked_rows,
            "active_worker_leases": leases,
            "checked_at": now_str,
        }

    def retention_dry_run(
        self,
        *,
        now_ist: datetime | None = None,
        warmup_days: int = 30,
        retention_days: int = 7,
    ) -> dict[str, Any]:
        """Read-only retention classification; deletion is disabled."""
        from app.services.candle_sync_retention import evaluate_retention_dry_run

        sub = self.get_subscription()
        return evaluate_retention_dry_run(
            self._db_path,
            live_symbols=sub.symbols,
            now_ist=now_ist,
            warmup_days=warmup_days,
            retention_days=retention_days,
        )


__all__ = [
    "DEFAULT_ACK_RETENTION_HOURS",
    "DEFAULT_HARD_BUFFER_BYTES",
    "DEFAULT_LOOKBACK_WARN_DAYS",
    "DEFAULT_MIN_FREE_DISK_BYTES",
    "DEFAULT_SOFT_BUFFER_BYTES",
    "DEFAULT_SYNC_STALL_MINUTES",
    "FYERS_15M_MAX_LOOKBACK_DAYS",
    "FYERS_15M_MAX_REQUEST_SPAN_DAYS",
    "MEASURED_BUFFER_BYTES_PER_ROW",
    "SAFE_CHUNK_SPAN_DAYS",
    "EC2CandleBufferService",
    "QuarantinedCandle",
    "SubscriptionState",
    "Validated15mBatch",
    "Validated15mRow",
    "append_quarantine_records",
    "atomic_write_json",
    "normalize_selected_symbols",
    "parse_candle_timestamp_ist",
    "validate_and_partition_15m_candles",
]
