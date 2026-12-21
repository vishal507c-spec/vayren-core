"""Local PC persistent selected-stock manager & EC2-to-local 15m sync service.

Drains buffered closed ``15m`` candles from EC2 into ``D:\\ZerodhaTradingData``
when the PC boots or reconnects, using VAYREN's existing Phase 1 store guards
(``store_write_lock``, ``detect_symbol_ambiguity``, ``inspect_store_interval``,
``CandleDB.commit_chunk`` with ``INSERT OR IGNORE``).

Strict safety invariants:
* EC2 candles are acknowledged ONLY AFTER local SQLite commit succeeds AND
  read-back verification confirms valid closed OHLCV rows exist in SQLite;
* yields gracefully whenever desktop Historical Downloader holds the write lock;
* never hides gaps or UNVERIFIED special sessions as "complete";
* never touches LIVE trading/orders, strategy state, or unrelated symbols.
"""

from __future__ import annotations

import contextlib
import inspect
import json
import logging
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from app.services.candle_reconciliation_service import (
    ConflictResolutionPolicy,
    append_mismatch_event,
    guarded_replace_15m_candle,
    ohlcv_equal,
    reconcile_pending_symbol_conflicts,
    summarize_unresolved_mismatches,
    verify_broker_15m_candle,
)
from app.services.ec2_candle_buffer_service import (
    DEFAULT_HARD_BUFFER_BYTES,
    DEFAULT_MIN_FREE_DISK_BYTES,
    FYERS_15M_MAX_LOOKBACK_DAYS,
    SAFE_CHUNK_SPAN_DAYS,
    QuarantinedCandle,
    append_quarantine_records,
    atomic_write_json,
    normalize_selected_symbols,
    validate_and_partition_15m_candles,
)
from app.services.live_universe_authority import (
    STATE_CORRUPT_CONFIG,
    STATE_MISSING_CONFIG,
    STATE_OVER_CAPACITY,
    LiveUniverseResolution,
    resolve_live_universe,
)
from data.candle_policy import VENUE_TZ
from data.candle_store import (
    BASE_STORE_INTERVAL,
    StoreWriteLockBusyError,
    current_store_writer,
    detect_symbol_ambiguity,
    inspect_range_coverage,
    inspect_store_interval,
    latest_candle,
    store_path,
    store_write_lock,
    validate_base_write_interval,
)
from data.download_schema_compat import ensure_history_boundaries
from data.historical_download_engine import CandleDB, _filter_closed_eligible_candles
from data.settings import special_session_status

logger = logging.getLogger(__name__)

MAX_LOCAL_QUARANTINE_SAMPLES = 20


@dataclass(frozen=True)
class PersistedCollectorSelection:
    """Saved selected-stock configuration surviving desktop & PC restarts."""

    symbols: tuple[str, ...]
    interval: str
    local_version: int
    synced_version_on_ec2: int
    updated_at: str
    source: str


def collector_selection_path(data_dir: str | Path) -> Path:
    return Path(data_dir) / "live" / "candle_collector_selection.json"


def download_selection_path(data_dir: str | Path) -> Path:
    """Historical Download Engine's OWN selection state (isolated from the
    automatic collector). Downloading 530 symbols must never rewrite the
    collector subscription — the 15 Dec failure started exactly there."""
    return Path(data_dir) / "live" / "download_selection.json"


def collector_status_path(data_dir: str | Path) -> Path:
    return Path(data_dir) / "live" / "candle_collector_status.json"


def collector_quarantine_path(data_dir: str | Path) -> Path:
    return Path(data_dir) / "live" / "candle_collector_quarantine.jsonl"


def recovery_state_path(data_dir: str | Path) -> Path:
    return Path(data_dir) / "live" / "candle_recovery_state.json"


def sync_mismatch_dir(data_dir: str | Path) -> Path:
    return Path(data_dir) / "live" / "sync_ohlcv_mismatches"


def api_usage_path(data_dir: str | Path) -> Path:
    return Path(data_dir) / "live" / "api_usage.json"


def load_api_usage_summary(data_dir: str | Path) -> dict[str, Any]:
    """Persisted FYERS Data-API budget consumption (empty when untracked)."""
    path = api_usage_path(data_dir)
    if not path.is_file():
        return {}
    with contextlib.suppress(OSError, ValueError):
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {
                "day": str(raw.get("day") or ""),
                "day_used": int(raw.get("day_count") or 0),
                "per_day": int(raw.get("per_day") or 0),
                "per_min": int(raw.get("per_min") or 0),
                "per_sec": float(raw.get("per_sec") or 0),
            }
    return {}


def load_recovery_state(data_dir: str | Path) -> dict[str, Any]:
    """Load persisted multi-stage recovery checkpoints or an honest empty skeleton."""
    path = recovery_state_path(data_dir)
    if path.is_file():
        with contextlib.suppress(OSError, ValueError):
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return raw
    return {
        "kind": "vayren.candle_recovery_state",
        "version": 1,
        "last_successful_sync_at": "",
        "per_symbol": {},
    }


def record_tick_checkpoint(
    data_dir: str | Path,
    symbol: str,
    *,
    last_received_tick: str = "",
    last_locally_verified_candle: str = "",
    last_error: str = "",
) -> None:
    """Persist live-tick / verified-bar watermarks without overwriting sync history."""
    with contextlib.suppress(OSError, ValueError):
        sym = normalize_selected_symbols([symbol])[0]
        state = load_recovery_state(data_dir)
        per_sym = state.setdefault("per_symbol", {})
        if not isinstance(per_sym, dict):
            per_sym = {}
            state["per_symbol"] = per_sym
        cur = dict(per_sym.get(sym) or {})
        if last_received_tick and last_received_tick > str(cur.get("last_received_tick") or ""):
            cur["last_received_tick"] = last_received_tick
        if last_locally_verified_candle and last_locally_verified_candle > str(
            cur.get("last_locally_verified_candle") or ""
        ):
            cur["last_locally_verified_candle"] = last_locally_verified_candle
        if last_error:
            cur["last_error"] = last_error
        cur["updated_at"] = datetime.now(VENUE_TZ).isoformat()
        per_sym[sym] = cur
        atomic_write_json(recovery_state_path(data_dir), state)


@dataclass(frozen=True)
class _CommitOutcome:
    inserted: int
    verified_stamps: tuple[str, ...]
    conflict_stamps: tuple[str, ...]
    mismatch_records: tuple[dict[str, Any], ...]
    error: str = ""


def _load_selection_file(path: Path) -> PersistedCollectorSelection | None:
    """Return the selection persisted in ``path`` if it exists, else None."""
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    raw_syms = raw.get("symbols") or []
    cleaned: list[str] = []
    for item in raw_syms if isinstance(raw_syms, list) else []:
        with contextlib.suppress(ValueError):
            norm = normalize_selected_symbols([str(item)])
            if norm and norm[0] not in cleaned:
                cleaned.append(norm[0])
    return PersistedCollectorSelection(
        symbols=tuple(sorted(cleaned)),
        interval=BASE_STORE_INTERVAL,
        local_version=max(1, int(raw.get("local_version") or 1)),
        synced_version_on_ec2=max(0, int(raw.get("synced_version_on_ec2") or 0)),
        updated_at=str(raw.get("updated_at") or ""),
        source=str(raw.get("source") or ""),
    )


def load_collector_selection(data_dir: str | Path) -> PersistedCollectorSelection | None:
    """Return saved collector selection if the file exists, else None."""
    return _load_selection_file(collector_selection_path(data_dir))


def load_download_selection(data_dir: str | Path) -> PersistedCollectorSelection | None:
    """Return the Historical Download Engine's own persisted selection."""
    return _load_selection_file(download_selection_path(data_dir))


def _extract_universe_tokens(items: Sequence[Any]) -> list[str]:
    out: list[str] = []
    for raw in items:
        tok = str(raw or "").strip().split(":")[-1].strip()
        if not tok:
            continue
        with contextlib.suppress(ValueError):
            norm = normalize_selected_symbols([tok])
            if norm:
                out.append(norm[0])
    return out


def load_live_universe_resolution(
    data_dir: str | Path,
    *,
    max_capacity: int | None = None,
) -> LiveUniverseResolution:
    """Resolve validated unique union across all configured LIVE strategies."""
    return resolve_live_universe(data_dir, max_capacity=max_capacity)


def load_preview_strategy_symbols(data_dir: str | Path) -> tuple[str, ...]:
    """Read authoritative union of configured LIVE strategy symbols read-only."""
    return resolve_live_universe(data_dir).symbols


def _save_selection_to(
    path: Path,
    symbols: Sequence[str],
    *,
    source: str = "operator",
    synced_version_on_ec2: int | None = None,
) -> PersistedCollectorSelection:
    validate_base_write_interval(BASE_STORE_INTERVAL)
    normalized = normalize_selected_symbols(symbols)
    existing = _load_selection_file(path)
    next_local_ver = 1 if existing is None else existing.local_version
    if existing is not None and existing.symbols != normalized:
        next_local_ver = existing.local_version + 1
    synced_ver = (
        int(synced_version_on_ec2)
        if synced_version_on_ec2 is not None
        else (
            existing.synced_version_on_ec2
            if existing is not None and existing.symbols == normalized
            else 0
        )
    )
    now_str = datetime.now(VENUE_TZ).isoformat()
    payload = {
        "kind": "vayren.candle_collector_selection",
        "version": 1,
        "interval": BASE_STORE_INTERVAL,
        "symbols": list(normalized),
        "local_version": next_local_ver,
        "synced_version_on_ec2": synced_ver,
        "source": str(source or "operator"),
        "updated_at": now_str,
    }
    atomic_write_json(path, payload)
    return PersistedCollectorSelection(
        symbols=normalized,
        interval=BASE_STORE_INTERVAL,
        local_version=next_local_ver,
        synced_version_on_ec2=synced_ver,
        updated_at=now_str,
        source=str(source or "operator"),
    )


def save_collector_selection(
    data_dir: str | Path,
    symbols: Sequence[str],
    *,
    source: str = "operator",
    synced_version_on_ec2: int | None = None,
) -> PersistedCollectorSelection:
    """Normalize and atomically persist the collector subscription list."""
    return _save_selection_to(
        collector_selection_path(data_dir),
        symbols,
        source=source,
        synced_version_on_ec2=synced_version_on_ec2,
    )


def save_download_selection(
    data_dir: str | Path,
    symbols: Sequence[str],
    *,
    source: str = "download-ui",
) -> PersistedCollectorSelection:
    """Persist ONLY the Historical Download Engine's own selection.

    This file is fully isolated from the automatic collector: changing the
    download selection (e.g. All Symbols = 530) can never rewrite the
    collector subscription that EC2 collects against.
    """
    return _save_selection_to(
        download_selection_path(data_dir), symbols, source=source, synced_version_on_ec2=0
    )


def _mark_subscription_acked(
    data_dir: str | Path,
    symbols: Sequence[str],
    ec2_version: int,
    *,
    source: str,
) -> None:
    existing = load_collector_selection(data_dir)
    local_ver = existing.local_version if existing is not None else 1
    payload = {
        "kind": "vayren.candle_collector_selection",
        "version": 1,
        "interval": BASE_STORE_INTERVAL,
        "symbols": list(symbols),
        "local_version": local_ver,
        "synced_version_on_ec2": max(0, int(ec2_version)),
        "source": source,
        "updated_at": datetime.now(VENUE_TZ).isoformat(),
    }
    atomic_write_json(collector_selection_path(data_dir), payload)


def _to_naive_ist(now_ist: datetime | None) -> datetime:
    if now_ist is None:
        return datetime.now(VENUE_TZ).replace(tzinfo=None)
    if now_ist.tzinfo is not None:
        return now_ist.astimezone(VENUE_TZ).replace(tzinfo=None)
    return now_ist


def _supports_include_status(fn: Any) -> bool:
    """Return True when a buffer client supports lightweight ``include_status``."""
    try:
        return "include_status" in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


def _verify_committed_rows_readback(
    db_path: Path,
    rows: Sequence[Any],
) -> list[tuple[str, str, float, float, float, float, int]]:
    """Re-open SQLite read-only and return only rows verified present with matching OHLCV."""
    if not db_path.is_file() or not rows:
        return []
    wanted = {r.candle_time: r for r in rows}
    stamps = sorted(wanted)
    verified: list[tuple[str, str, float, float, float, float, int]] = []
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=15.0)
    try:
        for idx in range(0, len(stamps), 500):
            batch = stamps[idx : idx + 500]
            placeholders = ",".join("?" for _ in batch)
            found = con.execute(
                f"SELECT candle_time, open, high, low, close, volume FROM ohlcv "
                f"WHERE candle_time IN ({placeholders})",
                batch,
            ).fetchall()
            for ts, o, h, low, c, v in found:
                exp = wanted.get(str(ts))
                if exp is None:
                    continue
                if (
                    abs(float(o) - exp.open) <= 1e-6
                    and abs(float(h) - exp.high) <= 1e-6
                    and abs(float(low) - exp.low) <= 1e-6
                    and abs(float(c) - exp.close) <= 1e-6
                    and int(v) == exp.volume
                ):
                    verified.append((ts, ts, float(o), float(h), float(low), float(c), int(v)))
    finally:
        con.close()
    return verified


class CandleCollectorSyncService:
    """Local PC sync + gap recovery coordinator backed by EC2 temporary buffer."""

    def __init__(
        self,
        data_dir: str | Path,
        *,
        buffer_client: Any = None,
        direct_history_fn: Callable[[str, str, datetime, datetime], Sequence[Any]] | None = None,
        security_category: str | None = None,
        backfill_lookback_days: int = 30,
        max_retries: int = 3,
        retry_delay_s: float = 0.25,
        conflict_policy: ConflictResolutionPolicy | None = None,
    ) -> None:
        self._dir = Path(data_dir)
        self._dir.mkdir(parents=True, exist_ok=True)
        self._buffer_client = buffer_client
        self._direct_history_fn = direct_history_fn
        self._security_category = security_category
        self._backfill_lookback_days = max(
            1, min(FYERS_15M_MAX_LOOKBACK_DAYS, int(backfill_lookback_days))
        )
        self._max_retries = max(1, int(max_retries))
        self._retry_delay_s = max(0.0, float(retry_delay_s))
        self._conflict_policy = conflict_policy or ConflictResolutionPolicy()
        self._quarantine_path = collector_quarantine_path(self._dir)
        self._status_path = collector_status_path(self._dir)
        self._mismatch_dir = sync_mismatch_dir(self._dir)
        self._quarantined_total = 0
        self._quarantine_samples: list[dict[str, Any]] = []
        self._last_error = ""
        self._bg_lock = threading.Lock()
        self._bg_stop = threading.Event()
        self._bg_thread: threading.Thread | None = None

    def start_background_sync(self, *, interval_s: float = 30.0) -> None:
        """Start app-owned incremental EC2->local sync ONLY while the desktop app runs."""
        with self._bg_lock:
            if self._bg_thread is not None and self._bg_thread.is_alive():
                return
            self._bg_stop.clear()
            poll_s = max(5.0, float(interval_s))

            def _loop() -> None:
                # Non-blocking startup: short yield so UI initial viewport settles first.
                if self._bg_stop.wait(timeout=1.0):
                    return
                while not self._bg_stop.is_set():
                    try:
                        self.sync_once()
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("App background candle sync transient failure: %s", exc)
                    if self._bg_stop.wait(timeout=poll_s):
                        break

            thread = threading.Thread(
                target=_loop,
                name="vayren-app-candle-sync",
                daemon=True,
            )
            self._bg_thread = thread
            thread.start()

    def stop_background_sync(self, *, timeout_s: float = 3.0) -> None:
        """Stop the app-owned incremental sync loop cleanly on desktop app shutdown."""
        self._bg_stop.set()
        with self._bg_lock:
            thread = self._bg_thread
            self._bg_thread = None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout_s)
        close_fn = getattr(self._buffer_client, "close", None)
        if callable(close_fn):
            with contextlib.suppress(Exception):
                close_fn()

    def read_status(self) -> dict[str, Any]:
        """Load persisted status snapshot or return honest idle state."""
        if self._status_path.is_file():
            with contextlib.suppress(OSError, ValueError):
                raw = json.loads(self._status_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    return raw
        sel = load_collector_selection(self._dir)
        return {
            "kind": "vayren.candle_collector_status",
            "version": 1,
            "data_dir": str(self._dir),
            "collector_health": "IDLE",
            "selected_symbols": list(sel.symbols) if sel is not None else [],
            "subscription_version": sel.synced_version_on_ec2 if sel is not None else 0,
            "broker_available": False,
            "last_successful_candle": "",
            "pending_gaps": {},
            "quarantined_count": self._quarantined_total,
            "last_error": self._last_error,
        }

    def _append_mismatch_audit(self, symbol: str, records: Sequence[Mapping[str, Any]]) -> None:
        for rec in records:
            append_mismatch_event(self._dir, symbol, rec, deduplicate=True)

    def _commit_validated_rows(
        self,
        symbol: str,
        valid_rows: Sequence[Any],
        *,
        source_label: str = "ec2_buffer",
        now_naive: datetime | None = None,
    ) -> _CommitOutcome:
        """Write closed 15m rows via guarded CandleDB, audit conflicts, & read-back verify."""
        ambig = detect_symbol_ambiguity(self._dir, symbol)
        if ambig is not None:
            return _CommitOutcome(0, (), (), (), ambig.reason)
        db_path = store_path(self._dir, symbol)
        if db_path.is_file():
            rep = inspect_store_interval(db_path)
            if not rep.writable:
                return _CommitOutcome(0, (), (), (), rep.reason)

        if not valid_rows:
            return _CommitOutcome(0, (), (), ())

        existing: dict[str, tuple[float, float, float, float, int]] = {}
        if db_path.is_file():
            con_ro = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=15.0)
            try:
                stamps = [r.candle_time for r in valid_rows]
                for i in range(0, len(stamps), 400):
                    batch_st = stamps[i : i + 400]
                    ph = ",".join("?" for _ in batch_st)
                    for ts, o, h, low, c, v in con_ro.execute(
                        f"SELECT candle_time, open, high, low, close, volume "
                        f"FROM ohlcv WHERE candle_time IN ({ph})",
                        batch_st,
                    ).fetchall():
                        existing[str(ts)] = (float(o), float(h), float(low), float(c), int(v))
            finally:
                con_ro.close()

        to_insert_rows: list[Any] = []
        identical_rows: list[Any] = []
        conflict_candidates: list[
            tuple[
                Any, tuple[float, float, float, float, int], tuple[float, float, float, float, int]
            ]
        ] = []
        repaired_rows: list[Any] = []
        conflict_stamps: list[str] = []
        mismatches: list[dict[str, Any]] = []
        eff_now = _to_naive_ist(now_naive)
        detected_at = eff_now.isoformat()

        _, _, active_existing = summarize_unresolved_mismatches(self._mismatch_dir, symbol)
        active_stamps = {str(r.get("candle_time") or "").strip() for r in active_existing}

        for row in valid_rows:
            cur = existing.get(row.candle_time)
            incoming_tuple = (
                float(row.open),
                float(row.high),
                float(row.low),
                float(row.close),
                int(row.volume),
            )
            if cur is None:
                to_insert_rows.append(row)
                continue
            if ohlcv_equal(cur, incoming_tuple):
                identical_rows.append(row)
                if row.candle_time in active_stamps:
                    c_dt = datetime.fromisoformat(row.candle_time) + timedelta(minutes=15)
                    age_s = max(0.0, (eff_now - c_dt).total_seconds())
                    append_mismatch_event(
                        self._dir,
                        symbol,
                        {
                            "detected_at": detected_at,
                            "symbol": symbol,
                            "candle_time": row.candle_time,
                            "interval": BASE_STORE_INTERVAL,
                            "source": source_label,
                            "action": "CONFLICT_RESOLVED_TO_FYERS_15M",
                            "resolved": True,
                            "age_seconds": round(age_s, 1),
                            "local": {
                                "o": cur[0],
                                "h": cur[1],
                                "l": cur[2],
                                "c": cur[3],
                                "v": cur[4],
                            },
                            "broker": {
                                "o": row.open,
                                "h": row.high,
                                "l": row.low,
                                "c": row.close,
                                "v": row.volume,
                            },
                            "reason": "Local DB already matches verified closed 15m candle",
                        },
                    )
                continue
            conflict_candidates.append((row, cur, incoming_tuple))

        inserted = 0
        if to_insert_rows:
            batch_dicts = [
                {
                    "date": datetime.fromisoformat(row.candle_time),
                    "open": row.open,
                    "high": row.high,
                    "low": row.low,
                    "close": row.close,
                    "volume": row.volume,
                }
                for row in to_insert_rows
            ]
            if db_path.is_file():
                ensure_history_boundaries(db_path)
            cdb = CandleDB(str(db_path))
            cdb.connect()
            try:
                inserted = cdb.commit_chunk(batch_dicts)
            finally:
                cdb.close()

        day_hist_cache: dict[Any, list[Any]] = {}

        def _cached_hist(
            sym_arg: str, iv_arg: str, lo_arg: datetime, hi_arg: datetime
        ) -> Sequence[Any]:
            assert self._direct_history_fn is not None
            if lo_arg.date() == hi_arg.date() and lo_arg.date() in day_hist_cache:
                return day_hist_cache[lo_arg.date()]
            rows_raw = list(self._direct_history_fn(sym_arg, iv_arg, lo_arg, hi_arg))
            if lo_arg.date() == hi_arg.date():
                day_hist_cache[lo_arg.date()] = rows_raw
            return rows_raw

        for row, cur, incoming_tuple in conflict_candidates:
            c_dt = datetime.fromisoformat(row.candle_time) + timedelta(minutes=15)
            age_s = max(0.0, (eff_now - c_dt).total_seconds())
            can_attempt_repair = False
            broker_verified = incoming_tuple
            keep_reason = "Awaiting FYERS historical confirmation"

            if source_label == "fyers_historical_downloader":
                can_attempt_repair = True
            elif self._direct_history_fn is not None:
                verified_bar, v_err = verify_broker_15m_candle(
                    symbol,
                    row.candle_time,
                    _cached_hist,
                    now_ist=eff_now,
                    security_category=self._security_category,
                )
                if verified_bar is None:
                    keep_reason = v_err or "FYERS historical confirmation unavailable"
                else:
                    vb_tuple = (
                        verified_bar[1],
                        verified_bar[2],
                        verified_bar[3],
                        verified_bar[4],
                        verified_bar[5],
                    )
                    if not ohlcv_equal(vb_tuple, incoming_tuple):
                        keep_reason = "EC2 buffer disagrees with FYERS historical 15m bar"
                    else:
                        can_attempt_repair = True
                        broker_verified = vb_tuple

            if can_attempt_repair:
                rep_res = guarded_replace_15m_candle(
                    self._dir,
                    symbol,
                    row.candle_time,
                    broker_verified,
                    source_label=source_label,
                    now_ist=eff_now,
                    security_category=self._security_category,
                    policy=self._conflict_policy,
                    explicit_operator_repair=False,
                    check_external_blocker=False,
                    create_rollback_copy=False,
                )
                if rep_res.get("ok"):
                    repaired_rows.append(row)
                    continue
                if rep_res.get("action") != "MANUAL_REVIEW_REQUIRED":
                    return _CommitOutcome(
                        inserted,
                        (),
                        tuple(conflict_stamps),
                        tuple(mismatches),
                        str(rep_res.get("error") or "Conflict repair verification failed"),
                    )
                keep_reason = str(rep_res.get("error") or keep_reason)

            rec = {
                "detected_at": detected_at,
                "symbol": symbol,
                "candle_time": row.candle_time,
                "interval": BASE_STORE_INTERVAL,
                "source": source_label,
                "action": "CONFLICT_KEPT_LOCAL",
                "resolved": False,
                "manual_review_required": can_attempt_repair,
                "age_seconds": round(age_s, 1),
                "local": {"o": cur[0], "h": cur[1], "l": cur[2], "c": cur[3], "v": cur[4]},
                "incoming": {
                    "o": row.open,
                    "h": row.high,
                    "l": row.low,
                    "c": row.close,
                    "v": row.volume,
                },
                "reason": keep_reason,
            }
            conflict_stamps.append(row.candle_time)
            mismatches.append(rec)
            append_mismatch_event(self._dir, symbol, rec, deduplicate=True)

        verified = _verify_committed_rows_readback(
            db_path, [*to_insert_rows, *identical_rows, *repaired_rows]
        )
        verified_stamps = tuple(item[0] for item in verified)
        return _CommitOutcome(
            inserted=inserted,
            verified_stamps=verified_stamps,
            conflict_stamps=tuple(conflict_stamps),
            mismatch_records=tuple(mismatches),
            error="",
        )

    def _quarantine(self, items: Sequence[QuarantinedCandle]) -> None:
        if not items:
            return
        append_quarantine_records(self._quarantine_path, items)
        self._quarantined_total += len(items)
        for q in items[-MAX_LOCAL_QUARANTINE_SAMPLES:]:
            self._quarantine_samples.append(
                {"symbol": q.symbol, "stamp": q.raw_stamp, "reason": q.reason}
            )
        self._quarantine_samples = self._quarantine_samples[-MAX_LOCAL_QUARANTINE_SAMPLES:]

    def _scan_horizon_start(
        self, sym: str, db_path: Path, now_naive: datetime, rec_state: Mapping[str, Any]
    ) -> datetime:
        """Determine scan start from checkpoint + verified DB candle + backfill horizon."""
        floor_dt = datetime.combine(
            now_naive.date() - timedelta(days=self._backfill_lookback_days),
            datetime.min.time(),
        )
        per_sym = (
            rec_state.get("per_symbol", {}).get(sym, {})
            if isinstance(rec_state.get("per_symbol"), dict)
            else {}
        )
        earliest_pending = (
            str(per_sym.get("first_missing") or "") if isinstance(per_sym, dict) else ""
        )
        pending_dt: datetime | None = None
        if earliest_pending:
            with contextlib.suppress(ValueError):
                pending_dt = datetime.combine(
                    datetime.fromisoformat(earliest_pending[:10]).date(), datetime.min.time()
                )

        if not db_path.is_file():
            return min(floor_dt, pending_dt) if pending_dt is not None else floor_dt

        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10.0)
        try:
            mx = con.execute("SELECT MAX(candle_time) FROM ohlcv").fetchone()
            last_str = str(mx[0] or "") if mx else ""
        finally:
            con.close()

        candidate = floor_dt
        if last_str:
            with contextlib.suppress(ValueError):
                last_dt = datetime.fromisoformat(last_str)
                back = datetime.combine(last_dt.date() - timedelta(days=2), datetime.min.time())
                # Multi-day outages must reach back to the last locally verified candle even if
                # it sits beyond backfill_lookback_days so recoverable + unrecoverable stay split.
                candidate = min(floor_dt, back) if back < floor_dt else max(floor_dt, back)
        if pending_dt is not None and pending_dt < candidate:
            candidate = pending_dt
        return candidate

    def _fetch_downloader_chunk_bounded(
        self, sym: str, chunk_lo: datetime, chunk_hi: datetime
    ) -> tuple[list[Any], int, str]:
        """Bounded retry wrapper reusing historical downloader chunk sizing."""
        assert self._direct_history_fn is not None
        last_err = ""
        attempts = 0
        for attempt in range(1, self._max_retries + 1):
            attempts = attempt
            try:
                raw = list(self._direct_history_fn(sym, BASE_STORE_INTERVAL, chunk_lo, chunk_hi))
                if raw:
                    return raw, attempts, ""
                last_err = (
                    f"Empty FYERS history response for {sym} "
                    f"({chunk_lo:%Y-%m-%d %H:%M}..{chunk_hi:%Y-%m-%d %H:%M})"
                )
            except Exception as exc:  # noqa: BLE001
                last_err = str(exc)
                lowered = last_err.lower()
                if any(
                    tok in lowered
                    for tok in ("401", "403", "422", "auth", "token", "invalid", "unsupported")
                ):
                    return [], attempts, last_err
            if attempt < self._max_retries and self._retry_delay_s > 0.0:
                time.sleep(self._retry_delay_s * attempt)
        return [], attempts, last_err

    def _backfill_direct_gaps(
        self,
        sym: str,
        missing_ranges: Sequence[tuple[datetime, datetime]],
        *,
        now_naive: datetime,
    ) -> tuple[int, list[dict[str, Any]], int, str]:
        """Fill missing slots <= 366d via existing downloader bounds, chunking, and CandleDB."""
        if self._direct_history_fn is None or not missing_ranges:
            return 0, [], 0, ""
        inserted_total = 0
        mismatches_all: list[dict[str, Any]] = []
        retry_count = 0
        fyers_floor = datetime.combine(
            now_naive.date() - timedelta(days=FYERS_15M_MAX_LOOKBACK_DAYS - 1),
            datetime.min.time(),
        )
        for lo, hi in missing_ranges:
            req_lo = max(lo, fyers_floor)
            if req_lo > hi:
                continue
            cur = req_lo
            while cur <= hi:
                chunk_hi = min(
                    hi, cur + timedelta(days=SAFE_CHUNK_SPAN_DAYS) - timedelta(seconds=1)
                )
                raw, attempts, fetch_err = self._fetch_downloader_chunk_bounded(sym, cur, chunk_hi)
                retry_count += max(0, attempts - 1)
                if fetch_err and not raw:
                    return inserted_total, mismatches_all, retry_count, fetch_err
                # Apply historical downloader's canonical closed/excluded slot filter.
                eligible = _filter_closed_eligible_candles(
                    [{"date": r.get("date"), **r} if isinstance(r, Mapping) else r for r in raw],
                    allowed_start=cur,
                    allowed_end=chunk_hi,
                    now_ist=now_naive,
                    security_category=self._security_category,
                    provider="FYERS",
                )
                batch = validate_and_partition_15m_candles(
                    sym,
                    eligible if eligible else raw,
                    now_ist=now_naive,
                    security_category=self._security_category,
                    provider="FYERS",
                )
                self._quarantine(batch.quarantined)
                if batch.valid_rows:
                    outcome = self._commit_validated_rows(
                        sym,
                        batch.valid_rows,
                        source_label="fyers_historical_downloader",
                        now_naive=now_naive,
                    )
                    mismatches_all.extend(outcome.mismatch_records)
                    if outcome.error:
                        return inserted_total, mismatches_all, retry_count, outcome.error
                    inserted_total += outcome.inserted
                cur = chunk_hi + timedelta(seconds=1)
        return inserted_total, mismatches_all, retry_count, ""

    def sync_once(self, *, now_ist: datetime | None = None) -> dict[str, Any]:
        """Run one legacy sync cycle under the shared old/v2 worker lock."""
        from app.services.candle_sync_v2_state import try_acquire_sync_worker_lock

        lock = try_acquire_sync_worker_lock(self._dir, owner="candle-collector-sync")
        if lock is None:
            return {
                "kind": "vayren.candle_collector_status",
                "version": 1,
                "ok": False,
                "complete": False,
                "data_dir": str(self._dir),
                "collector_health": "YIELDED",
                "error": "Another candle sync worker is active",
                "last_error": "Another candle sync worker is active",
            }
        try:
            return self._sync_once_unlocked(now_ist=now_ist)
        finally:
            lock.release()

    def _sync_once_unlocked(self, *, now_ist: datetime | None = None) -> dict[str, Any]:
        """Synchronize local SQLite from EC2 buffer using authoritative LIVE universe.

        EC2 owns its authoritative subscription directly from its LIVE
        ``strategy_universes.json`` union. The desktop client NEVER falls back to
        ``collector_selection.json``, downloader selections, watchlists, or
        all-NSE master lists, and NEVER pushes ``local-pc-collector`` overwrites
        onto EC2.
        """
        res = resolve_live_universe(self._dir)
        if res.state in (STATE_CORRUPT_CONFIG, STATE_OVER_CAPACITY):
            return self._run_sync_for_symbols(
                (),
                selection=None,
                sync_subscription=False,
                write_status_file=True,
                now_ist=now_ist,
                universe_resolution=res,
            )
        selected = res.symbols
        # On a fresh laptop without local strategy_universes.json, discover EC2's
        # authoritative LIVE symbols from buffer status (never overwrite EC2).
        if not selected and res.state == STATE_MISSING_CONFIG and self._buffer_client is not None:
            with contextlib.suppress(Exception):
                raw_st = self._buffer_client.status()
                if isinstance(raw_st, dict):
                    raw_inner = raw_st.get("status")
                    st_inner = raw_inner if isinstance(raw_inner, dict) else raw_st
                    remote_syms = (
                        st_inner.get("subscribed_symbols") if isinstance(st_inner, dict) else ()
                    ) or ()
                    if isinstance(remote_syms, list) and remote_syms:
                        selected = normalize_selected_symbols([str(s) for s in remote_syms])
        return self._run_sync_for_symbols(
            selected,
            selection=None,
            sync_subscription=False,
            write_status_file=True,
            now_ist=now_ist,
            universe_resolution=res,
        )

    def recover_symbols(
        self, symbols: Sequence[str], *, now_ist: datetime | None = None
    ) -> dict[str, Any]:
        """Recover explicit symbols on-demand WITHOUT altering/creating collector selection."""
        target = normalize_selected_symbols(symbols) if symbols else ()
        return self._run_sync_for_symbols(
            target,
            selection=load_collector_selection(self._dir),
            sync_subscription=False,
            write_status_file=False,
            now_ist=now_ist,
        )

    def _run_sync_for_symbols(
        self,
        selected: tuple[str, ...],
        *,
        selection: PersistedCollectorSelection | None,
        sync_subscription: bool,
        write_status_file: bool,
        now_ist: datetime | None,
        universe_resolution: LiveUniverseResolution | None = None,
    ) -> dict[str, Any]:
        now_naive = _to_naive_ist(now_ist)
        sel = selection
        rec_state = load_recovery_state(self._dir)
        if not selected:
            blocked_state = (
                universe_resolution.state
                if universe_resolution is not None
                and universe_resolution.state in (STATE_CORRUPT_CONFIG, STATE_OVER_CAPACITY)
                else "IDLE"
            )
            blocked_err = universe_resolution.error if universe_resolution is not None else ""
            snap = {
                "kind": "vayren.candle_collector_status",
                "version": 1,
                "ok": not bool(blocked_err),
                "complete": False,
                "data_dir": str(self._dir),
                "collector_health": blocked_state,
                "universe_state": universe_resolution.state if universe_resolution else "EMPTY",
                "selected_symbols": [],
                "subscription_version": 0,
                "broker_available": False,
                "ec2_buffer_health": {},
                "last_successful_candle": "",
                "last_successful_sync_at": str(rec_state.get("last_successful_sync_at") or ""),
                "pending_gaps": {},
                "inserted_from_buffer": 0,
                "inserted_from_backfill": 0,
                "acked_to_ec2": 0,
                "ohlcv_mismatch_count": 0,
                "quarantined_count": self._quarantined_total,
                "quarantined_samples": list(self._quarantine_samples),
                "last_error": blocked_err,
                "last_cycle_at": now_naive.isoformat(),
            }
            if write_status_file:
                atomic_write_json(self._status_path, snap)
            return snap

        # 1. Single-writer lock guard: yield cleanly if desktop downloader owns data_dir.
        try:
            lock_ctx = store_write_lock(self._dir, owner="local-candle-collector", timeout_s=0.0)
            lock_ctx.__enter__()
        except StoreWriteLockBusyError as exc:
            holder = current_store_writer(self._dir) or {"owner": str(exc)}
            prev_status = self.read_status()
            snap = {
                "kind": "vayren.candle_collector_status",
                "version": 1,
                "ok": False,
                "complete": False,
                "yielded_to_writer": True,
                "data_dir": str(self._dir),
                "collector_health": "YIELDED",
                "writer_owner": holder.get("owner", ""),
                "selected_symbols": list(selected),
                "subscription_version": sel.synced_version_on_ec2 if sel else 0,
                "broker_available": True,
                "written_local": 0,
                "acked_to_ec2": 0,
                "last_successful_candle": prev_status.get("last_successful_candle", ""),
                "last_successful_sync_at": prev_status.get("last_successful_sync_at", ""),
                "pending_gaps": prev_status.get("pending_gaps", {}),
                "quarantined_count": self._quarantined_total,
                "last_error": f"Yielded to active writer: {holder.get('owner', exc)}",
                "last_cycle_at": now_naive.isoformat(),
            }
            if write_status_file:
                atomic_write_json(self._status_path, snap)
            return snap

        ec2_status: dict[str, Any] = {}
        ec2_reachable = False
        sub_version = sel.synced_version_on_ec2 if sel else 0
        inserted_buffer = 0
        inserted_backfill = 0
        acked_total = 0
        retry_total = 0
        mismatch_total = 0
        unresolved_total = 0
        sync_error = ""
        symbol_errors: dict[str, str] = {}
        mismatches_by_sym: dict[str, list[dict[str, Any]]] = {}

        try:
            # 2. Check EC2 buffer status & optional subscription version ACK.
            # Status is retried briefly (wake/network-restore races at daemon
            # start), and a status failure must NOT skip the buffer drain:
            # pull_candles does not need the status payload, and skipping it
            # for a whole cycle is how a transient blip starves the PC for a
            # full day (15 Dec 14:33 failure). Subscription push still needs
            # a successful status read.
            if self._buffer_client is not None:
                raw_st: dict[str, Any] = {}
                status_ok = False
                for attempt in range(3):
                    try:
                        raw_st = dict(self._buffer_client.status() or {})
                        status_ok = True
                        break
                    except Exception as exc:  # noqa: BLE001 - retry then drain anyway
                        sync_error = f"EC2 status check failed: {exc}"
                        if attempt < 2:
                            time.sleep(float(attempt + 1))
                if status_ok:
                    ec2_status = (
                        dict(raw_st["status"]) if isinstance(raw_st.get("status"), dict) else raw_st
                    )
                    ec2_reachable = bool(raw_st.get("ok", True))
                    remote_syms = tuple(ec2_status.get("subscribed_symbols") or ())
                    remote_ver = int(ec2_status.get("subscription_version") or 0)
                    if sync_subscription and (remote_syms != selected or sub_version != remote_ver):
                        try:
                            ack = self._buffer_client.set_subscription(
                                list(selected),
                                expected_version=remote_ver if remote_ver > 0 else None,
                                source="local-pc-collector",
                            )
                            if ack.get("ok") and ack.get("ack"):
                                sub_version = int(ack.get("subscription_version") or remote_ver)
                                _mark_subscription_acked(
                                    self._dir, selected, sub_version, source="ec2-ack"
                                )
                            else:
                                sync_error = str(ack.get("error") or "Subscription sync failed")
                        except Exception as exc:  # noqa: BLE001
                            sync_error = f"Subscription sync failed: {exc}"

            # 3. Drain buffered candles from EC2 -> local DB commit -> verify -> ACK.
            # Runs even when the status read failed: pull is independent of
            # status, and one transient status failure must never starve the
            # PC for a whole cycle (15 Dec 14:33 failure).
            if self._buffer_client is not None:
                pull_include_status = _supports_include_status(self._buffer_client.pull_candles)
                ack_include_status = _supports_include_status(self._buffer_client.ack_candles)
                drain_batches = 0
                drain_changed = False
                while True:
                    drain_batches += 1
                    batch_quarantined = 0
                    inserted_before_batch = inserted_buffer
                    pull_kwargs: dict[str, Any] = {"symbols": list(selected), "limit": 1500}
                    if pull_include_status:
                        pull_kwargs["include_status"] = False
                    try:
                        pulled = self._buffer_client.pull_candles(**pull_kwargs)
                    except Exception as exc:  # noqa: BLE001
                        sync_error = f"Buffer pull failed: {exc}"
                        ec2_reachable = False
                        break
                    if isinstance(pulled.get("status"), dict):
                        ec2_status = dict(pulled["status"])
                    rows = list(pulled.get("candles") or [])
                    if not rows:
                        break
                    drain_changed = True
                    grouped: dict[str, list[dict[str, Any]]] = {}
                    for r in rows:
                        if isinstance(r, Mapping):
                            grouped.setdefault(str(r.get("symbol") or "").upper(), []).append(
                                dict(r)
                            )

                    verified_ack_pairs: list[tuple[str, str]] = []
                    conflict_ack_pairs: list[tuple[str, str]] = []
                    for sym, sym_rows in sorted(grouped.items()):
                        batch = validate_and_partition_15m_candles(
                            sym,
                            sym_rows,
                            now_ist=now_naive,
                            security_category=self._security_category,
                            provider="FYERS",
                        )
                        batch_quarantined += len(batch.quarantined)
                        self._quarantine(batch.quarantined)
                        if batch.valid_rows:
                            outcome = self._commit_validated_rows(
                                sym,
                                batch.valid_rows,
                                source_label="ec2_buffer",
                                now_naive=now_naive,
                            )
                            inserted_buffer += outcome.inserted
                            if outcome.mismatch_records:
                                mismatch_total += len(outcome.mismatch_records)
                                mismatches_by_sym.setdefault(sym, []).extend(
                                    outcome.mismatch_records
                                )
                            if outcome.error:
                                symbol_errors[sym] = outcome.error
                                continue
                            for ts in outcome.verified_stamps:
                                verified_ack_pairs.append((sym, ts))
                            for ts in outcome.conflict_stamps:
                                conflict_ack_pairs.append((sym, ts))

                    total_pairs = len(verified_ack_pairs) + len(conflict_ack_pairs)
                    if verified_ack_pairs:
                        try:
                            ack_kwargs: dict[str, Any] = {
                                "ack_token": f"pc-{uuid.uuid4().hex[:10]}"
                            }
                            if ack_include_status:
                                ack_kwargs["include_status"] = False
                            ack_res = self._buffer_client.ack_candles(
                                verified_ack_pairs, **ack_kwargs
                            )
                            acked_total += int(ack_res.get("acked_count") or 0)
                            if isinstance(ack_res.get("status"), dict):
                                ec2_status = dict(ack_res["status"])
                        except Exception as exc:  # noqa: BLE001
                            sync_error = f"EC2 ACK failed (candles kept safely on EC2): {exc}"
                            break
                    if conflict_ack_pairs:
                        try:
                            ack_kwargs = {
                                "ack_token": f"pc-conflict-audited-{uuid.uuid4().hex[:8]}"
                            }
                            if ack_include_status:
                                ack_kwargs["include_status"] = False
                            ack_res = self._buffer_client.ack_candles(
                                conflict_ack_pairs, **ack_kwargs
                            )
                            acked_total += int(ack_res.get("acked_count") or 0)
                            if isinstance(ack_res.get("status"), dict):
                                ec2_status = dict(ack_res["status"])
                        except Exception as exc:  # noqa: BLE001
                            sync_error = f"EC2 conflict-ACK failed: {exc}"
                            break
                    if not pulled.get("has_more"):
                        break
                    # One bad batch must never wedge the queue behind it:
                    # keep draining (bounded per cycle) while batches make
                    # any progress — verified/conflict ACKs, inserts, or
                    # quarantines that consume backlog rows. Only a batch
                    # with zero progress of every kind stops the drain.
                    made_progress = (
                        total_pairs > 0
                        or batch_quarantined > 0
                        or inserted_buffer > inserted_before_batch
                    )
                    if not made_progress or drain_batches >= 100:
                        break

                if drain_changed and (pull_include_status or ack_include_status):
                    # Lightweight pull/ACK responses omit the full status payload;
                    # refresh once per cycle so local health/snapshot stay truthful.
                    try:
                        raw_st_final = dict(self._buffer_client.status() or {})
                        if isinstance(raw_st_final.get("status"), dict):
                            ec2_status = dict(raw_st_final["status"])
                        elif raw_st_final:
                            ec2_status = raw_st_final
                        ec2_reachable = bool(raw_st_final.get("ok", ec2_reachable))
                    except Exception as exc:  # noqa: BLE001
                        if not sync_error:
                            sync_error = f"EC2 status refresh failed: {exc}"

            # 4. Per-symbol gap detection + existing FYERS downloader backfill (<= 366d).
            pending_gaps: dict[str, Any] = {}
            per_symbol_latest: dict[str, str] = {}
            fyers_floor = datetime.combine(
                now_naive.date() - timedelta(days=FYERS_15M_MAX_LOOKBACK_DAYS - 1),
                datetime.min.time(),
            )
            fyers_floor_stamp = fyers_floor.strftime("%Y-%m-%d %H:%M:%S")
            per_sym_rec = rec_state.setdefault("per_symbol", {})
            if not isinstance(per_sym_rec, dict):
                per_sym_rec = {}
                rec_state["per_symbol"] = per_sym_rec

            for sym in selected:
                ambig = detect_symbol_ambiguity(self._dir, sym)
                if ambig is not None:
                    symbol_errors[sym] = ambig.reason
                    pending_gaps[sym] = {"blocked": True, "reason": ambig.reason}
                    continue
                db_path = store_path(self._dir, sym)
                if db_path.is_file():
                    rep = inspect_store_interval(db_path)
                    if not rep.writable:
                        symbol_errors[sym] = rep.reason
                        pending_gaps[sym] = {"blocked": True, "reason": rep.reason}
                        continue
                    if self._direct_history_fn is not None:
                        reconcile_pending_symbol_conflicts(
                            self._dir,
                            sym,
                            history_fn=self._direct_history_fn,
                            now_ist=now_naive,
                            security_category=self._security_category,
                            policy=self._conflict_policy,
                            check_external_blocker=False,
                        )

                scan_from = self._scan_horizon_start(sym, db_path, now_naive, rec_state)
                cov = inspect_range_coverage(
                    db_path,
                    scan_from,
                    now_naive,
                    now_ist=now_naive,
                    security_category=self._security_category,
                )
                recoverable_ranges = [
                    (max(lo, fyers_floor), hi) for lo, hi in cov.missing_ranges if hi >= fyers_floor
                ]
                if recoverable_ranges and self._direct_history_fn is not None:
                    ins_bf, bf_mismatches, r_cnt, bf_err = self._backfill_direct_gaps(
                        sym, recoverable_ranges, now_naive=now_naive
                    )
                    inserted_backfill += ins_bf
                    retry_total += r_cnt
                    if bf_mismatches:
                        mismatch_total += len(bf_mismatches)
                        mismatches_by_sym.setdefault(sym, []).extend(bf_mismatches)
                    if bf_err:
                        symbol_errors[sym] = bf_err
                    cov = inspect_range_coverage(
                        db_path,
                        scan_from,
                        now_naive,
                        now_ist=now_naive,
                        security_category=self._security_category,
                    )

                sp_today, _ = special_session_status(now_naive.date())
                extra_uncertain = list(cov.special_session_uncertain)
                if sp_today == "UNVERIFIED" and now_naive.date().isoformat() not in extra_uncertain:
                    extra_uncertain.append(now_naive.date().isoformat())

                recoverable_slots = [s for s in cov.missing_slots if s >= fyers_floor_stamp]
                unrecoverable_slots = [s for s in cov.missing_slots if s < fyers_floor_stamp]
                rem_unresolved_cnt, _, _ = summarize_unresolved_mismatches(self._mismatch_dir, sym)
                if rem_unresolved_cnt > 0:
                    unresolved_total += rem_unresolved_cnt

                latest = latest_candle(self._dir, sym)
                if latest is not None:
                    per_symbol_latest[sym] = str(latest["candle_time"])

                ec2_last_map = ec2_status.get("last_collected_by_symbol") or {}
                ec2_unacked_map = ec2_status.get("oldest_unacked_by_symbol") or {}
                existing_sym_rec = dict(per_sym_rec.get(sym) or {})

                if (
                    cov.missing_slots
                    or extra_uncertain
                    or cov.invalid_rows
                    or sym in symbol_errors
                    or rem_unresolved_cnt > 0
                ):
                    pending_gaps[sym] = {
                        "missing_count": len(cov.missing_slots),
                        "recoverable_count": len(recoverable_slots),
                        "potentially_unrecoverable_count": len(unrecoverable_slots),
                        "first_missing": cov.missing_slots[0] if cov.missing_slots else "",
                        "last_missing": cov.missing_slots[-1] if cov.missing_slots else "",
                        "first_unrecoverable": (
                            unrecoverable_slots[0] if unrecoverable_slots else ""
                        ),
                        "last_unrecoverable": (
                            unrecoverable_slots[-1] if unrecoverable_slots else ""
                        ),
                        "unrecoverable_range": (
                            f"{unrecoverable_slots[0][:10]}..{unrecoverable_slots[-1][:10]}"
                            if unrecoverable_slots
                            else ""
                        ),
                        "invalid_rows": cov.invalid_rows,
                        "uncertain_special_sessions": tuple(extra_uncertain),
                        "mismatch_count": rem_unresolved_cnt,
                        "error": symbol_errors.get(sym, ""),
                    }

                per_sym_rec[sym] = {
                    **existing_sym_rec,
                    "last_buffered_candle": str(
                        ec2_last_map.get(sym) or existing_sym_rec.get("last_buffered_candle") or ""
                    ),
                    "oldest_unacked_candle": str(ec2_unacked_map.get(sym) or ""),
                    "last_locally_verified_candle": per_symbol_latest.get(sym, ""),
                    "missing_count": len(cov.missing_slots),
                    "recoverable_missing_count": len(recoverable_slots),
                    "potentially_unrecoverable_count": len(unrecoverable_slots),
                    "first_missing": cov.missing_slots[0] if cov.missing_slots else "",
                    "last_missing": cov.missing_slots[-1] if cov.missing_slots else "",
                    "unrecoverable_range": (
                        f"{unrecoverable_slots[0][:10]}..{unrecoverable_slots[-1][:10]}"
                        if unrecoverable_slots
                        else ""
                    ),
                    "recoverable_range": (
                        f"{recoverable_slots[0][:10]}..{recoverable_slots[-1][:10]}"
                        if recoverable_slots
                        else ""
                    ),
                    "unverified_special_sessions": list(extra_uncertain),
                    "mismatch_count": rem_unresolved_cnt,
                    "last_error": symbol_errors.get(sym, ""),
                    "updated_at": now_naive.isoformat(),
                }

            mismatch_total = max(mismatch_total, unresolved_total)
            latest_overall = max(per_symbol_latest.values()) if per_symbol_latest else ""
            broker_avail = bool(ec2_status.get("broker_available", False)) if ec2_status else False
            ec2_state = str(ec2_status.get("state") or "")
            storage_blocked = bool(ec2_status.get("storage_blocked", False))

            if storage_blocked or ec2_state == "STORAGE_BLOCKED":
                health = "STORAGE_BLOCKED"
            elif symbol_errors or mismatch_total > 0:
                health = "DEGRADED"
            elif not ec2_reachable and self._buffer_client is not None and pending_gaps:
                health = "OFFLINE"
            elif pending_gaps:
                health = "DEGRADED"
            elif not broker_avail and not ec2_reachable and self._direct_history_fn is None:
                health = "OFFLINE"
            else:
                health = "HEALTHY"

            if not sync_error and not symbol_errors and not storage_blocked:
                rec_state["last_successful_sync_at"] = now_naive.isoformat()
            atomic_write_json(recovery_state_path(self._dir), rec_state)

            last_err = sync_error or (
                str(ec2_status.get("alert_message") or "")
                if storage_blocked
                else next(iter(symbol_errors.values()), str(ec2_status.get("last_error") or ""))
            )
            self._last_error = last_err
            is_complete = (
                health == "HEALTHY"
                and not sync_error
                and not symbol_errors
                and not pending_gaps
                and mismatch_total == 0
                and not storage_blocked
            )

            snap = {
                "kind": "vayren.candle_collector_status",
                "version": 1,
                "ok": not sync_error and not symbol_errors and health != "STORAGE_BLOCKED",
                "complete": is_complete,
                "yielded_to_writer": False,
                "data_dir": str(self._dir),
                "collector_health": health,
                "selected_symbols": list(selected),
                "subscription_version": sub_version,
                "broker_available": broker_avail or self._direct_history_fn is not None,
                "ec2_reachable": ec2_reachable,
                "ec2_buffer_health": ec2_status,
                "ec2_collector_last_successful_collect_at": str(
                    ec2_status.get("last_successful_collect_at") or ""
                ),
                "api_usage": (
                    dict(ec2_status.get("api_usage") or {})
                    if isinstance(ec2_status.get("api_usage"), dict)
                    else {}
                )
                or load_api_usage_summary(self._dir),
                "last_successful_candle": latest_overall,
                "last_successful_sync_at": str(rec_state.get("last_successful_sync_at") or ""),
                "last_candle_by_symbol": per_symbol_latest,
                "pending_gaps": pending_gaps,
                "inserted_from_buffer": inserted_buffer,
                "inserted_from_backfill": inserted_backfill,
                "written_local": inserted_buffer + inserted_backfill,
                "acked_to_ec2": acked_total,
                "retry_attempts": retry_total,
                "ohlcv_mismatch_count": mismatch_total,
                "quarantined_count": self._quarantined_total,
                "quarantined_samples": list(self._quarantine_samples),
                "last_error": last_err,
                "last_cycle_at": now_naive.isoformat(),
            }
            if write_status_file:
                atomic_write_json(self._status_path, snap)
            return snap
        finally:
            lock_ctx.__exit__(None, None, None)


def _fmt_bytes_short(raw: int) -> str:
    if raw >= 1024 * 1024 * 1024:
        return f"{raw / (1024**3):.2f} GiB"
    if raw >= 1024 * 1024:
        return f"{raw / (1024**2):.1f} MiB"
    if raw >= 1024:
        return f"{raw / 1024:.1f} KiB"
    return f"{raw} B"


def build_recovery_health_snapshot(
    data_dir: str | Path,
    *,
    symbol: str = "",
    live_delta: Mapping[str, Any] | None = None,
    ec2_status: Mapping[str, Any] | None = None,
    collector_status: Mapping[str, Any] | None = None,
    fast: bool = False,
) -> dict[str, Any]:
    """Build consolidated Phase 5 read-only failure map, watermarks, capacity & recovery view."""
    root = Path(data_dir)
    sel = load_collector_selection(root)
    rec = load_recovery_state(root)
    status_file_data: dict[str, Any] = {}
    st_path = collector_status_path(root)
    if collector_status is None and st_path.is_file():
        with contextlib.suppress(OSError, ValueError):
            raw = json.loads(st_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                status_file_data = raw
    c_stat = dict(collector_status) if collector_status is not None else status_file_data
    ec2 = (
        dict(ec2_status) if ec2_status is not None else dict(c_stat.get("ec2_buffer_health") or {})
    )

    universe_syms = load_preview_strategy_symbols(root)
    sym = (
        str(
            symbol
            or (
                universe_syms[0]
                if universe_syms
                else (sel.symbols[0] if sel and sel.symbols else "")
            )
        )
        .strip()
        .upper()
    )
    if ":" in sym:
        sym = sym.rsplit(":", 1)[-1].strip()
    if sym.endswith("-EQ"):
        sym = sym[:-3]

    per_sym = rec.get("per_symbol", {}) if isinstance(rec.get("per_symbol"), dict) else {}
    sym_rec = dict(per_sym.get(sym) or {}) if sym else {}

    last_tick = str(
        (live_delta or {}).get("last_tick_at") or sym_rec.get("last_received_tick") or ""
    )
    last_buffered = str(
        (ec2.get("last_collected_by_symbol") or {}).get(sym)
        or ec2.get("last_collected_candle")
        or sym_rec.get("last_buffered_candle")
        or ""
    )
    local_latest_db = ""
    db_writable = True
    db_err = ""
    if sym:
        ambig = detect_symbol_ambiguity(root, sym)
        if ambig is not None:
            db_writable = False
            db_err = ambig.reason
        else:
            db_path = store_path(root, sym)
            if db_path.is_file():
                if not fast:
                    rep = inspect_store_interval(db_path)
                    db_writable = rep.writable
                    if not rep.writable:
                        db_err = rep.reason
                lt = latest_candle(root, sym)
                if lt is not None:
                    local_latest_db = str(lt["candle_time"])

    last_verified = str(
        local_latest_db
        or (live_delta or {}).get("last_closed_stamp")
        or sym_rec.get("last_locally_verified_candle")
        or c_stat.get("last_successful_candle")
        or ""
    )
    last_sync_at = str(
        c_stat.get("last_successful_sync_at") or rec.get("last_successful_sync_at") or ""
    )
    oldest_unacked = str(
        (
            ec2.get("oldest_live_unacked")
            if "oldest_live_unacked" in ec2
            else ec2.get("oldest_unacked")
        )
        or ""
    )
    live_unacked_raw = ec2.get("live_unacked_rows")
    ec2_live_unacked = (
        int(live_unacked_raw) if live_unacked_raw is not None else int(ec2.get("unacked_rows") or 0)
    )
    ec2_legacy_unacked = int(ec2.get("legacy_unacked_rows") or 0)

    pending_map = c_stat.get("pending_gaps") or {}
    sym_gap = dict(pending_map.get(sym) or {}) if isinstance(pending_map, dict) and sym else {}
    live_missing = int((live_delta or {}).get("missing_count") or 0)
    rec_cnt = int(sym_gap.get("recoverable_count") or sym_rec.get("recoverable_missing_count") or 0)
    unrec_cnt = int(
        sym_gap.get("potentially_unrecoverable_count")
        or sym_rec.get("potentially_unrecoverable_count")
        or 0
    )
    miss_total = max(
        live_missing, int(sym_gap.get("missing_count") or sym_rec.get("missing_count") or 0)
    )
    mismatch_cnt = int(
        c_stat.get("ohlcv_mismatch_count")
        or sym_gap.get("mismatch_count")
        or sym_rec.get("mismatch_count")
        or 0
    )

    storage_blocked = bool(ec2.get("storage_blocked", False)) or (
        str(ec2.get("state") or c_stat.get("collector_health") or "") == "STORAGE_BLOCKED"
    )
    buf_bytes = int(ec2.get("buffer_bytes") or 0)
    hard_lim = int(ec2.get("hard_limit_bytes") or DEFAULT_HARD_BUFFER_BYTES)
    disk_free = int(ec2.get("disk_free_bytes") or 0)
    disk_res = int(ec2.get("min_free_disk_bytes") or DEFAULT_MIN_FREE_DISK_BYTES)

    ec2_buffer_usage = (
        f"{_fmt_bytes_short(buf_bytes)} / {_fmt_bytes_short(hard_lim)} "
        f"(unacked: {ec2_live_unacked}"
        + (f", legacy: {ec2_legacy_unacked}" if ec2_legacy_unacked else "")
        + ")"
        if ec2
        else "EC2 buffer not deployed / inactive"
    )
    ec2_disk_reserve = (
        f"Free {_fmt_bytes_short(disk_free)} (reserve {_fmt_bytes_short(disk_res)})"
        if ec2
        else "EC2 disk metrics unavailable"
    )
    rec_plan = ec2.get("recovery_plan") or {}
    floor_date = str(
        rec_plan.get("fyers_recoverable_from")
        or (datetime.now(VENUE_TZ).date() - timedelta(days=FYERS_15M_MAX_LOOKBACK_DAYS)).isoformat()
    )
    fyers_lookback_label = (
        f"{FYERS_15M_MAX_LOOKBACK_DAYS}d (>= {floor_date}, "
        f"chunk <= {SAFE_CHUNK_SPAN_DAYS}d / 99d max)"
    )

    rec_range = sym_rec.get("recoverable_range") or "recoverable"
    recoverable_text = (
        f"{rec_cnt} missing 15m slot(s) within 366d ({rec_range})"
        if rec_cnt > 0
        else ("Unacked buffer queued on EC2" if ec2_live_unacked > 0 else "None")
    )
    unrec_range = sym_rec.get("unrecoverable_range") or ""
    unrecoverable_text = (
        f"POTENTIALLY UNRECOVERABLE (>366d): {unrec_cnt} slot(s) ({unrec_range})"
        if unrec_cnt > 0
        else (
            "WARNING: Unacked EC2 age >366d"
            if rec_plan.get("unacked_beyond_fyers_lookback")
            else "None"
        )
    )

    conn_state = str((live_delta or {}).get("connection_state") or "DISCONNECTED")
    market_open = bool((live_delta or {}).get("market_open", False))
    tick_tone = 1 if conn_state == "LIVE" else (0 if not market_open else 2)
    ec2_state = str(ec2.get("state") or ("NOT_DEPLOYED" if not ec2 else "HEALTHY"))
    ec2_tone = (
        3 if storage_blocked else (2 if ec2_state in ("OFFLINE", "DEGRADED", "NOT_DEPLOYED") else 1)
    )
    sync_health = str(c_stat.get("collector_health") or "IDLE")
    sync_tone = (
        3
        if sync_health == "STORAGE_BLOCKED"
        else (
            2
            if sync_health in ("DEGRADED", "OFFLINE", "YIELDED")
            else (1 if sync_health == "HEALTHY" else 0)
        )
    )
    db_tone = 3 if not db_writable else (2 if mismatch_cnt > 0 else (1 if local_latest_db else 0))
    chart_gap = str((live_delta or {}).get("gap_status") or "")
    chart_tone = 2 if (miss_total > 0 or chart_gap or mismatch_cnt > 0) else 1

    if storage_blocked:
        overall_state, overall_tone = "STORAGE_BLOCKED", 3
    elif (
        not db_writable
        or c_stat.get("last_error")
        or miss_total > 0
        or mismatch_cnt > 0
        or unrec_cnt > 0
    ):
        overall_state, overall_tone = "DEGRADED", 2
    elif conn_state in ("RECONNECTING", "STALE"):
        overall_state, overall_tone = conn_state, 2
    elif sync_health == "HEALTHY" or (local_latest_db and miss_total == 0):
        overall_state, overall_tone = "HEALTHY", 1
    else:
        overall_state, overall_tone = "IDLE", 0

    stages = [
        {
            "name": "1. Live Tick Stream",
            "owner": "MarketLiveCoordinator / FYERS WS",
            "status": f"{conn_state} ({'OPEN' if market_open else 'CLOSED'})",
            "tone": tick_tone,
            "detail": f"Last tick: {last_tick or '—'}",
        },
        {
            "name": "2. EC2 Temp Buffer",
            "owner": "EC2CandleBufferService (100.75.185.37)",
            "status": ec2_state,
            "tone": ec2_tone,
            "detail": (
                f"Buf: {ec2_buffer_usage} | Oldest unACKed: {oldest_unacked or '—'}"
                + (f" | Legacy non-LIVE: {ec2_legacy_unacked}" if ec2_legacy_unacked else "")
            ),
        },
        {
            "name": "3. Local Sync & Recovery",
            "owner": "CandleCollectorSyncService (pull -> verify -> ACK)",
            "status": sync_health,
            "tone": sync_tone,
            "detail": (
                f"Last sync: {last_sync_at or 'Not yet run'}"
                + (f" | Mismatches: {mismatch_cnt}" if mismatch_cnt else "")
            ),
        },
        {
            "name": "4. Local 15m Store",
            "owner": "candle_store + HistoricalDownloadEngine (single-writer)",
            "status": "LOCKED/BLOCKED" if not db_writable else "VERIFIED_15M",
            "tone": db_tone,
            "detail": db_err or f"Last verified bar: {last_verified or '—'}",
        },
        {
            "name": "5. MARKET Chart",
            "owner": "MarketState (closed + 1 provisional bar)",
            "status": "GAP_VISIBLE" if miss_total > 0 else "SYNCED",
            "tone": chart_tone,
            "detail": chart_gap
            or (f"GAP: {miss_total} slot(s) missing" if miss_total else "Closed history aligned"),
        },
    ]

    alert_msg = str(
        ec2.get("alert_message")
        or c_stat.get("last_error")
        or (live_delta or {}).get("last_error")
        or ""
    )
    pending_gaps_summary = (
        f"{miss_total} missing 15m slot(s)"
        + (f" | {mismatch_cnt} OHLCV mismatch(es)" if mismatch_cnt else "")
        if (miss_total > 0 or mismatch_cnt > 0)
        else "0 pending gaps"
    )
    api_usage_src: Mapping[str, Any] = (
        dict(ec2.get("api_usage") or {})
        if isinstance(ec2.get("api_usage"), dict)
        else load_api_usage_summary(root)
    )
    api_day_used = int(api_usage_src.get("day_used") or api_usage_src.get("day_count") or 0)
    api_day_limit = int(api_usage_src.get("per_day") or 0)
    return {
        "ok": True,
        "symbol": sym,
        "api_day_used": api_day_used,
        "api_day_limit": api_day_limit,
        "api_remaining": max(0, api_day_limit - api_day_used) if api_day_limit else 0,
        "ec2_collector_state": ec2_state,
        "collection_stocks": len(universe_syms)
        if universe_syms
        else (len(sel.symbols) if sel is not None else 0),
        "next_retry_seconds": int(float(api_usage_src.get("cooldown_remaining_s") or 0)),
        "invalid_symbols_422_count": int(ec2.get("invalid_symbols_422_count") or 0),
        "ws_status": str(ec2.get("ws_status") or ""),
        "ec2_sha": str(ec2.get("server_sha") or ""),
        "overall_state": overall_state,
        "overall_tone": overall_tone,
        "complete": overall_state == "HEALTHY" and miss_total == 0 and mismatch_cnt == 0,
        "storage_blocked": storage_blocked,
        "last_received_tick": last_tick,
        "last_buffered_candle": last_buffered,
        "last_locally_verified_candle": last_verified,
        "last_successful_sync_at": last_sync_at,
        "oldest_unacked_candle": oldest_unacked,
        "oldest_legacy_unacked_candle": str(ec2.get("oldest_legacy_unacked") or ""),
        "ec2_live_unacked_rows": ec2_live_unacked,
        "ec2_legacy_unacked_rows": ec2_legacy_unacked,
        "ec2_total_unacked_rows": int(ec2.get("unacked_rows") or 0),
        "ec2_buffer_usage": ec2_buffer_usage,
        "ec2_disk_reserve": ec2_disk_reserve,
        "fyers_lookback_label": fyers_lookback_label,
        "pending_gaps_summary": pending_gaps_summary,
        "recoverable_period": recoverable_text,
        "unrecoverable_period": unrecoverable_text,
        "alert_message": alert_msg,
        "collector_selection_active": sel is not None and bool(sel.symbols),
        "stages": stages,
    }


__all__ = [
    "CandleCollectorSyncService",
    "PersistedCollectorSelection",
    "build_recovery_health_snapshot",
    "collector_quarantine_path",
    "collector_selection_path",
    "collector_status_path",
    "api_usage_path",
    "download_selection_path",
    "load_api_usage_summary",
    "load_collector_selection",
    "load_download_selection",
    "load_live_universe_resolution",
    "load_preview_strategy_symbols",
    "load_recovery_state",
    "record_tick_checkpoint",
    "recovery_state_path",
    "save_collector_selection",
    "save_download_selection",
    "sync_mismatch_dir",
]
