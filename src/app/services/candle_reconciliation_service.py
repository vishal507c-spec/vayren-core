"""Guarded closed-15m conflict detection, policy gating & atomic SQLite repair.

Unifies conflict reconciliation across ``CandleCollectorSyncService``,
``LiveMarketCandleService``, and explicit single-row broker repairs while keeping
LIVE trading/order state strictly isolated:

* Confirms closed ``15m`` candles against FYERS historical responses (strict
  symbol, interval, clock alignment, OHLCV bounds, and consistency checks).
* Writes deduplicated structured conflict audits (source, timestamp, interval,
  age, local vs broker OHLCV, resolution status) without retry log spam.
* Never silently overwrites historical/settled rows, UNVERIFIED special sessions,
  open/active intervals, ambiguous symbol stores, or broker later revisions
  outside policy; allows guarded automatic replacement ONLY for verified closed
  tick-derived / partial-tick mismatches under explicit policy.
* Wraps every single-row repair inside ``store_write_lock``, an exclusive SQLite
  transaction, optional consistent SQLite rollback copy, full read-back +
  ``PRAGMA integrity_check`` + ``inspect_range_coverage`` + derived ``30m``
  verification, with automatic rollback & actionable ``ERROR`` alerts on failure.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from app.services.ec2_candle_buffer_service import atomic_write_json
from app.services.market_data_service import MarketDataService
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
    is_valid_15m_ohlcv_row,
    normalize_store_symbol,
    resolve_store_read_path,
    store_path,
    store_write_lock,
)
from data.settings import special_session_status
from market import native_aggregate

RESOLVED_MISMATCH_ACTIONS: frozenset[str] = frozenset(
    {
        "CONFLICT_RESOLVED_TO_FYERS_15M",
        "REPAIRED_FROM_FYERS_15M",
        "CONFLICT_RESOLVED",
        "REVISED_TO_BROKER_15M",
        "RESOLVED",
    }
)
MAX_PERSISTED_TICK_STAMPS = 200
DEFAULT_AUTO_CORRECT_MAX_AGE_S = 86400.0
DEFAULT_MAX_PRICE_DEVIATION_PCT = 20.0
_DEFAULT_ANCHOR_HHMM = "09:15"


@dataclass(frozen=True)
class ConflictResolutionPolicy:
    """Explicit safety policy governing automatic closed-15m conflict repairs."""

    mode: str = "guarded_auto"
    max_auto_correct_age_s: float = DEFAULT_AUTO_CORRECT_MAX_AGE_S
    max_price_deviation_pct: float = DEFAULT_MAX_PRICE_DEVIATION_PCT
    allow_partial_tick_signature: bool = True
    require_fyers_confirmation: bool = True
    verify_derived_timeframe: str = "30m"


def sync_mismatch_file(data_dir: str | Path, symbol: str) -> Path:
    """Canonical mismatch audit JSONL path for ``symbol``."""
    return Path(data_dir) / "live" / "sync_ohlcv_mismatches" / f"{_bare_symbol(symbol)}.jsonl"


def candle_revisions_file(data_dir: str | Path, symbol: str) -> Path:
    """Canonical live-candle revision audit JSONL path for ``symbol``."""
    return Path(data_dir) / "live" / "candle_revisions" / f"{_bare_symbol(symbol)}.jsonl"


def _recovery_state_file(data_dir: str | Path) -> Path:
    return Path(data_dir) / "live" / "candle_recovery_state.json"


def _alerts_file(data_dir: str | Path) -> Path:
    return Path(data_dir) / "live" / "candle_health_alerts.json"


def _bare_symbol(symbol: object) -> str:
    clean = normalize_store_symbol(symbol)
    return clean[:-3] if clean.endswith("-EQ") else clean


def _to_naive_ist(value: datetime | None = None) -> datetime:
    if value is None:
        return datetime.now(VENUE_TZ).replace(tzinfo=None)
    if value.tzinfo is not None:
        return value.astimezone(VENUE_TZ).replace(tzinfo=None)
    return value


def _parse_stamp(raw: Any) -> datetime | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, datetime):
        return _to_naive_ist(raw)
    if isinstance(raw, (int, float)):
        if not math.isfinite(float(raw)) or float(raw) <= 0.0:
            return None
        try:
            return datetime.fromtimestamp(float(raw), VENUE_TZ).replace(tzinfo=None)
        except (OSError, OverflowError, ValueError):
            return None
    text = str(raw).strip()
    if not text:
        return None
    if text.isdigit():
        return _parse_stamp(int(text))
    text = text.replace("T", " ")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return _to_naive_ist(dt)


def ohlcv_equal(
    a: tuple[float, float, float, float, int],
    b: tuple[float, float, float, float, int],
) -> bool:
    """Return True if two OHLCV tuples agree within float tolerance and exact volume."""
    return (
        abs(a[0] - b[0]) <= 1e-6
        and abs(a[1] - b[1]) <= 1e-6
        and abs(a[2] - b[2]) <= 1e-6
        and abs(a[3] - b[3]) <= 1e-6
        and int(a[4]) == int(b[4])
    )


def _bar_dict(row: tuple[float, float, float, float, int]) -> dict[str, Any]:
    return {
        "o": float(row[0]),
        "h": float(row[1]),
        "l": float(row[2]),
        "c": float(row[3]),
        "v": int(row[4]),
    }


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(65536):
            h.update(chunk)
    return h.hexdigest()


def _sqlite_consistent_copy(src_db: Path, dst_db: Path) -> None:
    dst_db.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(f"file:{src_db}?mode=ro", uri=True, timeout=15.0)
    try:
        dst = sqlite3.connect(str(dst_db), timeout=15.0)
        try:
            src.backup(dst)
            dst.commit()
        finally:
            dst.close()
    finally:
        src.close()


def _active_external_writer_reason(data_dir: Path) -> str:
    """Return human-readable reason if an external process owns ``data_dir`` writes."""
    from app.lifecycle.candle_collector import CollectorAlreadyRunningError, CollectorPidLock

    writer = current_store_writer(data_dir)
    if writer is not None:
        return (
            f"Active store writer blocking operation: {writer.get('owner', 'writer')} "
            f"(pid={writer.get('pid', '?')})"
        )
    try:
        with CollectorPidLock(data_dir):
            pass
    except CollectorAlreadyRunningError as exc:
        return str(exc)
    except OSError:
        pass
    return ""


def read_mismatch_records(mismatch_dir: Path, symbol: str) -> list[dict[str, Any]]:
    """Read raw mismatch audit JSONL entries for ``symbol`` in chronological order."""
    path = mismatch_dir / f"{_bare_symbol(symbol)}.jsonl"
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    with contextlib.suppress(OSError):
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                out.append({"raw": line, "resolved": False})
                continue
            if isinstance(obj, dict):
                out.append(obj)
    return out


def _is_record_resolved(rec: Mapping[str, Any]) -> bool:
    if bool(rec.get("resolved", False)):
        return True
    return str(rec.get("action") or "").strip().upper() in RESOLVED_MISMATCH_ACTIONS


def summarize_unresolved_mismatches(
    mismatch_dir: Path, symbol: str
) -> tuple[int, str, list[dict[str, Any]]]:
    """Return ``(unresolved_count, first_unresolved_ts, unresolved_records)`` for ``symbol``.

    Latest event per ``candle_time`` determines whether that slot is resolved or still
    active, while preserving historical append-only audit lines in JSONL.
    """
    records = read_mismatch_records(mismatch_dir, symbol)
    if not records:
        return 0, "", []

    latest_by_stamp: dict[str, dict[str, Any]] = {}
    legacy_unresolved: list[dict[str, Any]] = []
    stamp_order: list[str] = []
    for rec in records:
        ts = str(rec.get("candle_time") or "").strip()
        if not ts:
            if not _is_record_resolved(rec):
                legacy_unresolved.append(rec)
            continue
        if ts not in latest_by_stamp:
            stamp_order.append(ts)
        latest_by_stamp[ts] = rec

    active: list[dict[str, Any]] = [
        latest_by_stamp[ts] for ts in stamp_order if not _is_record_resolved(latest_by_stamp[ts])
    ]
    active.extend(legacy_unresolved)
    first_ts = ""
    for rec in active:
        ts = str(rec.get("candle_time") or rec.get("detected_at") or "").strip()
        if ts:
            first_ts = ts
            break
    return len(active), first_ts, active


def append_mismatch_event(
    data_dir: str | Path,
    symbol: str,
    record: Mapping[str, Any],
    *,
    deduplicate: bool = True,
) -> bool:
    """Append a mismatch or resolution record to JSONL if not an idempotent duplicate."""
    path = sync_mismatch_file(data_dir, symbol)
    rec = dict(record)
    rec.setdefault("symbol", _bare_symbol(symbol))
    ts = str(rec.get("candle_time") or "").strip()
    action = str(rec.get("action") or "").strip().upper()
    resolved = _is_record_resolved(rec)

    if deduplicate and ts and path.is_file():
        existing = read_mismatch_records(path.parent, symbol)
        last_same: dict[str, Any] | None = None
        for prev in existing:
            if str(prev.get("candle_time") or "").strip() == ts:
                last_same = prev
        if last_same is not None:
            same_action = str(last_same.get("action") or "").strip().upper() == action
            same_state = _is_record_resolved(last_same) == resolved
            same_local = last_same.get("local") == rec.get("local")
            prev_inc = last_same.get("incoming") or last_same.get("broker")
            cur_inc = rec.get("incoming") or rec.get("broker")
            if same_state and (resolved or (same_action and same_local and prev_inc == cur_inc)):
                return False

    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec) + "\n")
    return True


def append_revision_event(
    data_dir: str | Path,
    symbol: str,
    record: Mapping[str, Any],
    *,
    deduplicate: bool = True,
) -> bool:
    """Append a structured revision/repair event to ``live/candle_revisions/<SYM>.jsonl``."""
    path = candle_revisions_file(data_dir, symbol)
    rec = dict(record)
    rec.setdefault("symbol", _bare_symbol(symbol))
    ts = str(rec.get("candle_time") or "").strip()
    action = str(rec.get("action") or "").strip().upper()
    if deduplicate and ts and path.is_file():
        with contextlib.suppress(OSError):
            for raw_line in path.read_text(encoding="utf-8").splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                with contextlib.suppress(ValueError):
                    prev = json.loads(line)
                    if (
                        isinstance(prev, dict)
                        and str(prev.get("candle_time") or "").strip() == ts
                        and str(prev.get("action") or "").strip().upper() == action
                        and prev.get("local") == rec.get("local")
                        and prev.get("broker") == rec.get("broker")
                    ):
                        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec) + "\n")
    return True


def _load_recovery_doc(data_dir: str | Path) -> dict[str, Any]:
    path = _recovery_state_file(data_dir)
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


def record_live_tick_written_stamp(data_dir: str | Path, symbol: str, candle_time: str) -> None:
    """Persist ``LIVE_TICK`` written timestamp so restart/reconnect remembers provenance."""
    sym = _bare_symbol(symbol)
    stamp = str(candle_time or "").strip()
    if not stamp:
        return
    with contextlib.suppress(OSError, ValueError):
        state = _load_recovery_doc(data_dir)
        per_sym = state.setdefault("per_symbol", {})
        if not isinstance(per_sym, dict):
            per_sym = {}
            state["per_symbol"] = per_sym
        cur = dict(per_sym.get(sym) or {})
        stamps = list(cur.get("live_tick_stamps") or [])
        if stamp not in stamps:
            stamps.append(stamp)
        cur["live_tick_stamps"] = sorted(set(stamps))[-MAX_PERSISTED_TICK_STAMPS:]
        cur["updated_at"] = datetime.now(VENUE_TZ).isoformat()
        per_sym[sym] = cur
        atomic_write_json(_recovery_state_file(data_dir), state)


def load_live_tick_written_stamps(data_dir: str | Path, symbol: str) -> set[str]:
    """Return persisted ``LIVE_TICK`` written timestamps for ``symbol``."""
    sym = _bare_symbol(symbol)
    state = _load_recovery_doc(data_dir)
    per_sym = state.get("per_symbol")
    if not isinstance(per_sym, dict):
        return set()
    cur = per_sym.get(sym)
    if not isinstance(cur, dict):
        return set()
    return {str(s).strip() for s in (cur.get("live_tick_stamps") or ()) if str(s).strip()}


def reconcile_recovery_mismatch_count(
    data_dir: str | Path,
    symbol: str,
    *,
    now_ist: datetime | None = None,
    last_error: str | None = None,
) -> int:
    """Synchronize ``candle_recovery_state.json`` mismatch_count with unresolved audits."""
    sym = _bare_symbol(symbol)
    unresolved, _, _ = summarize_unresolved_mismatches(
        Path(data_dir) / "live" / "sync_ohlcv_mismatches", sym
    )
    now_iso = _to_naive_ist(now_ist).isoformat()
    with contextlib.suppress(OSError, ValueError):
        state = _load_recovery_doc(data_dir)
        per_sym = state.setdefault("per_symbol", {})
        if not isinstance(per_sym, dict):
            per_sym = {}
            state["per_symbol"] = per_sym
        cur = dict(per_sym.get(sym) or {})
        cur["mismatch_count"] = unresolved
        if last_error is not None:
            cur["last_error"] = str(last_error)
        elif unresolved == 0 and "mismatch" in str(cur.get("last_error") or "").lower():
            cur["last_error"] = ""
        cur["updated_at"] = now_iso
        per_sym[sym] = cur
        atomic_write_json(_recovery_state_file(data_dir), state)
    return unresolved


def _record_critical_repair_alert(
    data_dir: str | Path,
    *,
    symbol: str,
    code: str,
    evidence: str,
    next_action: str,
    now_iso: str,
) -> None:
    alerts_p = _alerts_file(data_dir)
    store: dict[str, Any] = {"kind": "vayren.candle_health_alerts", "version": 1, "records": {}}
    if alerts_p.is_file():
        with contextlib.suppress(OSError, ValueError):
            raw = json.loads(alerts_p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                store = raw
    records = store.setdefault("records", {})
    if not isinstance(records, dict):
        records = {}
        store["records"] = records
    key = f"{code}:{_bare_symbol(symbol)}"
    prev = records.get(key) if isinstance(records.get(key), dict) else {}
    records[key] = {
        "key": key,
        "source": "LOCAL_PC",
        "code": code,
        "severity": "CRITICAL",
        "symbol": _bare_symbol(symbol),
        "first_seen_at": str((prev or {}).get("first_seen_at") or now_iso),
        "last_seen_at": now_iso,
        "occurrences": int((prev or {}).get("occurrences") or 0) + 1,
        "evidence": evidence,
        "next_action": next_action,
        "active": True,
        "resolved_at": "",
    }
    store["updated_at"] = now_iso
    with contextlib.suppress(OSError):
        atomic_write_json(alerts_p, store)


def verify_broker_15m_candle(
    symbol: str,
    candle_time: str,
    history_fn: Callable[[str, str, datetime, datetime], Sequence[Any]],
    *,
    now_ist: datetime | None = None,
    security_category: str | None = None,
    require_min_day_rows: int = 1,
) -> tuple[tuple[str, float, float, float, float, int] | None, str]:
    """Fetch FYERS historical ``15m`` bars and strictly verify exact slot + OHLCV consistency."""
    bare = _bare_symbol(symbol)
    target_dt = _parse_stamp(candle_time)
    if target_dt is None:
        return None, f"Invalid target candle_time: {candle_time!r}"
    target_stamp = target_dt.strftime("%Y-%m-%d %H:%M:%S")
    now_naive = _to_naive_ist(now_ist)
    if target_dt + timedelta(seconds=BASE_STORE_SECONDS) > now_naive:
        return None, f"Target candle {target_stamp} is still OPEN/unclosed at {now_naive:%H:%M:%S}"

    day_start = datetime.combine(target_dt.date(), datetime.min.time())
    day_end = datetime.combine(target_dt.date(), datetime.max.time().replace(microsecond=0))
    try:
        raw_rows = list(history_fn(bare, BASE_STORE_INTERVAL, day_start, day_end))
    except Exception as exc:  # noqa: BLE001
        return None, f"Broker history fetch failed for {bare} {target_stamp}: {exc}"

    if not raw_rows:
        return None, f"Empty broker history response for {bare} on {target_dt:%Y-%m-%d}"

    allowed = set(
        allowed_closed_15m_slots_for_day(
            target_dt.date(),
            now_ist=now_naive,
            security_category=security_category,
            provider="FYERS",
        )
    )
    if target_stamp not in allowed or is_excluded(target_stamp):
        return None, f"Target slot {target_stamp} is excluded or outside allowed closed 15m slots"

    valid_by_ts: dict[str, tuple[float, float, float, float, int]] = {}
    for item in raw_rows:
        if not isinstance(item, Mapping):
            return None, f"Malformed non-mapping item in broker history for {bare}"
        item_sym = str(item.get("symbol") or "").strip()
        if item_sym:
            with contextlib.suppress(ValueError):
                if _bare_symbol(item_sym) != bare:
                    return None, f"Broker symbol mismatch: expected {bare}, got {item_sym}"
        item_iv = str(item.get("interval") or item.get("resolution") or "").strip()
        if item_iv and item_iv.lower() not in {"15", "15m"}:
            return None, f"Broker interval mismatch: expected 15m, got {item_iv!r}"

        dt = _parse_stamp(item.get("date") or item.get("candle_time") or item.get("timestamp"))
        if dt is None:
            return None, f"Unparseable broker timestamp for {bare}"
        stamp = dt.strftime("%Y-%m-%d %H:%M:%S")
        try:
            o = float(item.get("open"))  # type: ignore[arg-type]
            h = float(item.get("high"))  # type: ignore[arg-type]
            low = float(item.get("low"))  # type: ignore[arg-type]
            c = float(item.get("close"))  # type: ignore[arg-type]
            v = int(float(item.get("volume")))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return None, f"Non-numeric broker OHLCV at {stamp}"
        if is_valid_15m_ohlcv_row(stamp, o, h, low, c, v) is None:
            if stamp == target_stamp:
                return None, f"Invalid broker OHLCV bounds at target {stamp}"
            return None, f"Inconsistent/invalid broker OHLCV row at {stamp} in day batch"
        parsed = (o, h, low, c, v)
        if stamp in valid_by_ts and not ohlcv_equal(valid_by_ts[stamp], parsed):
            return None, f"Conflicting duplicate broker rows for {bare} at {stamp}"
        valid_by_ts[stamp] = parsed

    if len(valid_by_ts) < max(1, int(require_min_day_rows)):
        return (
            None,
            f"Partial broker history for {bare} on {target_dt:%Y-%m-%d}: "
            f"only {len(valid_by_ts)} row(s)",
        )
    target_bar = valid_by_ts.get(target_stamp)
    if target_bar is None:
        return None, f"Broker history missing target closed candle {bare} {target_stamp}"
    return (target_stamp, *target_bar), ""


def is_partial_tick_signature(
    local_bar: tuple[float, float, float, float, int],
    broker_bar: tuple[float, float, float, float, int],
) -> bool:
    """Return True if local bar matches an incomplete tick candle (subset H/L, lower vol)."""
    lo_vol = int(local_bar[4])
    br_vol = int(broker_bar[4])
    return (
        br_vol > lo_vol
        and broker_bar[1] >= local_bar[1] - 1e-6
        and broker_bar[2] <= local_bar[2] + 1e-6
    )


def evaluate_conflict_policy(
    *,
    local_bar: tuple[float, float, float, float, int],
    broker_bar: tuple[float, float, float, float, int],
    candle_time: str,
    source_label: str,
    now_naive: datetime,
    policy: ConflictResolutionPolicy,
    is_tick_derived: bool,
    explicit_operator_repair: bool = False,
) -> tuple[bool, str, float]:
    """Evaluate whether policy permits atomic repair for a verified closed 15m mismatch.

    Returns ``(allow_overwrite, reason, age_seconds)``.
    """
    candle_dt = datetime.fromisoformat(candle_time)
    close_dt = candle_dt + timedelta(seconds=BASE_STORE_SECONDS)
    age_s = max(0.0, (now_naive - close_dt).total_seconds())

    if explicit_operator_repair:
        return True, "Explicit verified operator conflict repair", age_s

    if policy.mode != "guarded_auto":
        return False, f"Policy mode {policy.mode!r} forbids automatic overwrite", age_s

    src = str(source_label or "").strip().lower()
    if not src or src in {"unknown", "ambiguous"}:
        return False, f"Ambiguous conflict source {source_label!r}; manual review required", age_s

    if age_s > policy.max_auto_correct_age_s:
        return (
            False,
            f"Candle age {age_s:.0f}s exceeds auto-repair limit "
            f"({policy.max_auto_correct_age_s:.0f}s)",
            age_s,
        )

    if local_bar[3] > 0.0:
        pct_diff = abs(broker_bar[3] - local_bar[3]) / local_bar[3] * 100.0
        if pct_diff > policy.max_price_deviation_pct:
            return (
                False,
                f"Price divergence {pct_diff:.2f}% exceeds limit "
                f"({policy.max_price_deviation_pct:.1f}%)",
                age_s,
            )

    if is_tick_derived:
        return True, "Verified closed FYERS 15m repair of tick-derived local bar", age_s

    if policy.allow_partial_tick_signature and is_partial_tick_signature(local_bar, broker_bar):
        return (
            True,
            "Verified closed FYERS 15m repair of incomplete tick-signature bar within age policy",
            age_s,
        )

    return (
        False,
        "Settled non-tick historical bar diverged (broker later revision); manual review required",
        age_s,
    )


def _verify_derived_timeframe_bar(
    data_dir: Path,
    symbol: str,
    candle_time: str,
    timeframe: str = "30m",
) -> tuple[bool, dict[str, Any] | None, str]:
    """Verify derived timeframe (e.g. ``30m``) reflects SQLite 15m rows identically."""
    tf = str(timeframe or "30m").strip() or "30m"
    day_str = candle_time[:10]
    db_file = store_path(data_dir, symbol)
    if db_file.is_file():
        con_c = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True, timeout=10.0)
        try:
            row_cnt = int((con_c.execute("SELECT COUNT(*) FROM ohlcv").fetchone() or (0,))[0])
        finally:
            con_c.close()
        if row_cnt < 2:
            # MarketDataService requires >= 2 bars for a chart series; single-row store
            # still passes full SQLite readback & coverage checks cleanly.
            return True, {"timeframe": tf, "skipped": "single_row_store"}, ""
    try:
        mds = MarketDataService(data_dir)
        bars_15m = mds.get_bars(symbol, BASE_STORE_INTERVAL, start=day_str, end=day_str)
        bars_tf = mds.get_bars(symbol, tf, start=day_str, end=day_str)
    except Exception as exc:  # noqa: BLE001
        return False, None, f"Derived {tf} reader failed: {exc}"

    tf_seconds = 1800 if tf == "30m" else BASE_STORE_SECONDS * 2
    anchor_s = int(native_aggregate.session_anchor_seconds(_DEFAULT_ANCHOR_HHMM))
    target_bucket = native_aggregate.bucket_start(candle_time, tf_seconds, anchor_s)
    if not target_bucket:
        return False, None, f"Could not resolve {tf} bucket for {candle_time}"

    bucket_15m = [
        b
        for b in bars_15m
        if native_aggregate.bucket_start(b.timestamp, tf_seconds, anchor_s) == target_bucket
    ]
    if not bucket_15m:
        return False, None, f"No base 15m rows found for derived {tf} bucket {target_bucket}"

    days: list[int] = []
    secs: list[int] = []
    opens: list[float] = []
    highs: list[float] = []
    lows: list[float] = []
    closes: list[float] = []
    volumes: list[float] = []
    for bar in bucket_15m:
        dt_b = datetime.fromisoformat(bar.timestamp)
        days.append(dt_b.date().toordinal())
        secs.append(dt_b.hour * 3600 + dt_b.minute * 60 + dt_b.second)
        opens.append(float(bar.open))
        highs.append(float(bar.high))
        lows.append(float(bar.low))
        closes.append(float(bar.close))
        volumes.append(float(bar.volume))

    agg = native_aggregate.aggregate(
        days, secs, opens, highs, lows, closes, volumes, tf_seconds, anchor_s
    )
    actual_bar = next((b for b in bars_tf if str(b.timestamp) == target_bucket), None)
    if not agg or actual_bar is None:
        return False, None, f"Missing derived {tf} bar {target_bucket} after repair"

    bucket_row = agg[0]
    exp_tuple = (
        float(bucket_row[2]),
        float(bucket_row[3]),
        float(bucket_row[4]),
        float(bucket_row[5]),
        int(round(float(bucket_row[6]))),
    )
    act_tuple = (
        float(actual_bar.open),
        float(actual_bar.high),
        float(actual_bar.low),
        float(actual_bar.close),
        int(actual_bar.volume),
    )
    if not ohlcv_equal(exp_tuple, act_tuple):
        return False, None, f"Derived {tf} aggregation mismatch at {target_bucket}"

    return (
        True,
        {
            "timeframe": tf,
            "candle_time": target_bucket,
            "open": float(actual_bar.open),
            "high": float(actual_bar.high),
            "low": float(actual_bar.low),
            "close": float(actual_bar.close),
            "volume": int(actual_bar.volume),
        },
        "",
    )


def _rollback_single_row(
    db_path: Path,
    *,
    candle_time: str,
    original_row: tuple[float, float, float, float, int],
    rollback_db_path: Path | None,
    rollback_hook: Callable[[Path, str], None] | None = None,
) -> tuple[bool, str]:
    """Restore pre-repair row via SQLite rollback file or SQLite UPDATE transaction."""
    try:
        if rollback_hook is not None:
            rollback_hook(db_path, candle_time)
        if rollback_db_path is not None and rollback_db_path.is_file():
            tmp_rb = db_path.parent / f".rollback_{db_path.stem}.tmp.db"
            if tmp_rb.exists():
                tmp_rb.unlink()
            _sqlite_consistent_copy(rollback_db_path, tmp_rb)
            os.replace(tmp_rb, db_path)
            for ext in ("-wal", "-shm"):
                side = Path(f"{db_path}{ext}")
                if side.exists():
                    with contextlib.suppress(OSError):
                        side.unlink()
            return True, ""

        con_rb = sqlite3.connect(str(db_path), timeout=15.0, isolation_level=None)
        try:
            con_rb.execute("BEGIN IMMEDIATE")
            con_rb.execute(
                "UPDATE ohlcv SET open = ?, high = ?, low = ?, close = ?, volume = ? "
                "WHERE candle_time = ?",
                (*original_row, candle_time),
            )
            con_rb.commit()
        finally:
            con_rb.close()
        return True, ""
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)


def guarded_replace_15m_candle(
    data_dir: str | Path,
    symbol: str,
    candle_time: str,
    broker_bar: tuple[float, float, float, float, int],
    *,
    source_label: str = "fyers_historical_15m",
    now_ist: datetime | None = None,
    security_category: str | None = None,
    policy: ConflictResolutionPolicy | None = None,
    explicit_operator_repair: bool = False,
    check_external_blocker: bool = True,
    create_rollback_copy: bool = True,
    rollback_dir: Path | None = None,
    live_tick_stamps: set[str] | None = None,
    post_write_verify_hook: Callable[[Path, str, str], None] | None = None,
    rollback_hook: Callable[[Path, str], None] | None = None,
    revision_action_name: str = "CONFLICT_RESOLVED_TO_FYERS_15M",
) -> dict[str, Any]:
    """Atomically replace ONE verified closed 15m row under locks, verify, or rollback cleanly."""
    root = Path(data_dir)
    bare = _bare_symbol(symbol)
    now_naive = _to_naive_ist(now_ist)
    now_iso = now_naive.isoformat()
    eff_policy = policy or ConflictResolutionPolicy()

    ambig = detect_symbol_ambiguity(root, bare)
    if ambig is not None:
        return {"ok": False, "changed": False, "error": ambig.reason, "symbol": bare}

    target_dt = _parse_stamp(candle_time)
    if target_dt is None:
        return {"ok": False, "changed": False, "error": f"Invalid candle_time: {candle_time!r}"}
    target_stamp = target_dt.strftime("%Y-%m-%d %H:%M:%S")
    if target_dt + timedelta(seconds=BASE_STORE_SECONDS) > now_naive:
        return {
            "ok": False,
            "changed": False,
            "action": "MANUAL_REVIEW_REQUIRED",
            "error": f"Refusing overwrite on open/active 15m interval {target_stamp}",
        }

    sp_status, sp_reason = special_session_status(target_dt.date())
    if sp_status == "UNVERIFIED":
        return {
            "ok": False,
            "changed": False,
            "action": "MANUAL_REVIEW_REQUIRED",
            "error": f"Refusing overwrite on UNVERIFIED special session ({sp_reason})",
        }
    if is_excluded(target_stamp):
        return {
            "ok": False,
            "changed": False,
            "action": "MANUAL_REVIEW_REQUIRED",
            "error": f"Refusing overwrite on excluded slot {target_stamp}",
        }
    allowed = set(
        allowed_closed_15m_slots_for_day(
            target_dt.date(),
            now_ist=now_naive,
            security_category=security_category,
            provider="FYERS",
        )
    )
    if target_stamp not in allowed:
        return {
            "ok": False,
            "changed": False,
            "action": "MANUAL_REVIEW_REQUIRED",
            "error": f"Slot {target_stamp} is not a closed allowed NSE 15m slot",
        }

    bo, bh, blo, bc, bv = (
        float(broker_bar[0]),
        float(broker_bar[1]),
        float(broker_bar[2]),
        float(broker_bar[3]),
        int(broker_bar[4]),
    )
    if is_valid_15m_ohlcv_row(target_stamp, bo, bh, blo, bc, bv) is None:
        return {
            "ok": False,
            "changed": False,
            "error": f"Invalid broker OHLCV bounds for {bare} {target_stamp}",
        }
    clean_broker = (bo, bh, blo, bc, bv)

    try:
        db_path = resolve_store_read_path(root, bare)
    except ValueError as exc:
        db_path = store_path(root, bare)
        if not db_path.is_file():
            return {"ok": False, "changed": False, "error": str(exc)}
    if not db_path.is_file():
        return {"ok": False, "changed": False, "error": f"Store file missing for {bare}"}

    rep = inspect_store_interval(db_path)
    if not rep.writable:
        return {"ok": False, "changed": False, "error": f"Store non-writable: {rep.reason}"}

    if check_external_blocker:
        blocker = _active_external_writer_reason(root)
        if blocker:
            return {"ok": False, "changed": False, "error": blocker}

    try:
        lock_ctx = store_write_lock(root, owner=f"candle_repair:{bare}", timeout_s=0.0)
        lock_ctx.__enter__()
    except StoreWriteLockBusyError as exc:
        return {"ok": False, "changed": False, "error": str(exc)}

    rb_file: Path | None = None
    try:
        con_ro = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=15.0)
        try:
            row_cur = con_ro.execute(
                "SELECT open, high, low, close, volume FROM ohlcv WHERE candle_time = ?",
                (target_stamp,),
            ).fetchone()
            total_before = int((con_ro.execute("SELECT COUNT(*) FROM ohlcv").fetchone() or (0,))[0])
            ic_before = con_ro.execute("PRAGMA integrity_check").fetchone()
        finally:
            con_ro.close()

        if not ic_before or str(ic_before[0]).lower() != "ok":
            return {
                "ok": False,
                "changed": False,
                "error": f"Pre-repair integrity failed: {ic_before}",
            }
        if row_cur is None:
            return {
                "ok": False,
                "changed": False,
                "error": f"Target row {target_stamp} not found in {db_path.name}",
            }

        local_row = (
            float(row_cur[0]),
            float(row_cur[1]),
            float(row_cur[2]),
            float(row_cur[3]),
            int(row_cur[4]),
        )
        close_dt = target_dt + timedelta(seconds=BASE_STORE_SECONDS)
        age_s = max(0.0, (now_naive - close_dt).total_seconds())

        if ohlcv_equal(local_row, clean_broker):
            # Already equals verified broker candle -> resolve any open mismatch idempotently.
            _, _, unresolved = summarize_unresolved_mismatches(
                root / "live" / "sync_ohlcv_mismatches", bare
            )
            if any(str(r.get("candle_time") or "") == target_stamp for r in unresolved):
                append_mismatch_event(
                    root,
                    bare,
                    {
                        "detected_at": now_iso,
                        "symbol": bare,
                        "candle_time": target_stamp,
                        "interval": BASE_STORE_INTERVAL,
                        "source": source_label,
                        "action": revision_action_name,
                        "resolved": True,
                        "age_seconds": round(age_s, 1),
                        "local": _bar_dict(local_row),
                        "broker": _bar_dict(clean_broker),
                        "reason": "Local DB row already matches verified FYERS 15m candle",
                    },
                )
            rem = reconcile_recovery_mismatch_count(root, bare, now_ist=now_naive)
            return {
                "ok": True,
                "changed": False,
                "idempotent": True,
                "symbol": bare,
                "candle_time": target_stamp,
                "before": _bar_dict(local_row),
                "after": _bar_dict(clean_broker),
                "unresolved_remaining": rem,
            }

        persisted_ticks = (
            live_tick_stamps
            if live_tick_stamps is not None
            else load_live_tick_written_stamps(root, bare)
        )
        allowed_policy, policy_reason, age_s = evaluate_conflict_policy(
            local_bar=local_row,
            broker_bar=clean_broker,
            candle_time=target_stamp,
            source_label=source_label,
            now_naive=now_naive,
            policy=eff_policy,
            is_tick_derived=target_stamp in persisted_ticks,
            explicit_operator_repair=explicit_operator_repair,
        )
        if not allowed_policy:
            rec_payload = {
                "detected_at": now_iso,
                "symbol": bare,
                "candle_time": target_stamp,
                "interval": BASE_STORE_INTERVAL,
                "source": source_label,
                "action": "CONFLICT_KEPT_LOCAL",
                "resolved": False,
                "manual_review_required": True,
                "age_seconds": round(age_s, 1),
                "local": _bar_dict(local_row),
                "incoming": _bar_dict(clean_broker),
                "reason": policy_reason,
            }
            append_mismatch_event(root, bare, rec_payload)
            reconcile_recovery_mismatch_count(
                root, bare, now_ist=now_naive, last_error=policy_reason
            )
            return {
                "ok": False,
                "changed": False,
                "action": "MANUAL_REVIEW_REQUIRED",
                "manual_review_required": True,
                "symbol": bare,
                "candle_time": target_stamp,
                "before": _bar_dict(local_row),
                "broker": _bar_dict(clean_broker),
                "age_seconds": round(age_s, 1),
                "error": policy_reason,
            }

        rollback_sha = ""
        if create_rollback_copy:
            rb_root = (
                rollback_dir
                if rollback_dir is not None
                else root / "backups" / f"repair_rollback_{now_naive:%Y%m%d_%H%M%S}_{bare}"
            )
            rb_file = rb_root / f"{bare}.db"
            _sqlite_consistent_copy(db_path, rb_file)
            rollback_sha = _sha256_file(rb_file)
            atomic_write_json(
                rb_root / "manifest.json",
                {
                    "kind": "vayren.single_row_rollback",
                    "version": 1,
                    "symbol": bare,
                    "candle_time": target_stamp,
                    "created_at": now_iso,
                    "sha256": rollback_sha,
                    "original_row": _bar_dict(local_row),
                },
            )

        con_w = sqlite3.connect(str(db_path), timeout=15.0, isolation_level=None)
        try:
            con_w.execute("BEGIN IMMEDIATE")
            cur_u = con_w.execute(
                "UPDATE ohlcv SET open = ?, high = ?, low = ?, close = ?, volume = ? "
                "WHERE candle_time = ?",
                (*clean_broker, target_stamp),
            )
            if cur_u.rowcount != 1:
                con_w.execute("ROLLBACK")
                raise RuntimeError(
                    f"Expected 1 updated row for {target_stamp}, got {cur_u.rowcount}"
                )
            con_w.commit()
        except Exception:
            with contextlib.suppress(sqlite3.Error):
                con_w.execute("ROLLBACK")
            con_w.close()
            raise
        con_w.close()

        try:
            if post_write_verify_hook is not None:
                post_write_verify_hook(db_path, bare, target_stamp)

            con_v = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=15.0)
            try:
                ic_after = con_v.execute("PRAGMA integrity_check").fetchone()
                if not ic_after or str(ic_after[0]).lower() != "ok":
                    raise RuntimeError(f"Post-repair integrity check failed: {ic_after}")
                total_after = int(
                    (con_v.execute("SELECT COUNT(*) FROM ohlcv").fetchone() or (0,))[0]
                )
                if total_after != total_before:
                    raise RuntimeError(f"Row count shifted {total_before} -> {total_after}")
                rb_row = con_v.execute(
                    "SELECT open, high, low, close, volume FROM ohlcv WHERE candle_time = ?",
                    (target_stamp,),
                ).fetchone()
            finally:
                con_v.close()

            if rb_row is None:
                raise RuntimeError(f"Post-repair row disappeared at {target_stamp}")
            actual = (
                float(rb_row[0]),
                float(rb_row[1]),
                float(rb_row[2]),
                float(rb_row[3]),
                int(rb_row[4]),
            )
            if not ohlcv_equal(actual, clean_broker):
                raise RuntimeError(f"Post-repair readback mismatch: {actual} != {clean_broker}")

            day_lo = datetime.combine(target_dt.date(), datetime.min.time())
            day_hi = datetime.combine(target_dt.date(), datetime.max.time().replace(microsecond=0))
            cov = inspect_range_coverage(
                db_path,
                day_lo,
                min(now_naive, day_hi),
                now_ist=now_naive,
                security_category=security_category,
                provider="FYERS",
            )
            if target_stamp in cov.missing_slots:
                raise RuntimeError(
                    f"Post-repair slot {target_stamp} missing in inspect_range_coverage"
                )
            if cov.special_session_uncertain:
                raise RuntimeError(
                    f"Uncertain special session post-repair: {cov.special_session_uncertain}"
                )

            ok_tf, derived_30m, tf_err = _verify_derived_timeframe_bar(
                root, bare, target_stamp, timeframe=eff_policy.verify_derived_timeframe
            )
            if not ok_tf:
                raise RuntimeError(tf_err)
        except Exception as exc:  # noqa: BLE001
            rb_ok, rb_err = _rollback_single_row(
                db_path,
                candle_time=target_stamp,
                original_row=local_row,
                rollback_db_path=rb_file,
                rollback_hook=rollback_hook,
            )
            if not rb_ok:
                err_msg = f"Post-repair verify failed ({exc}) AND rollback failed ({rb_err})"
                append_mismatch_event(
                    root,
                    bare,
                    {
                        "detected_at": now_iso,
                        "symbol": bare,
                        "candle_time": target_stamp,
                        "interval": BASE_STORE_INTERVAL,
                        "source": source_label,
                        "action": "CONFLICT_REPAIR_FAILED",
                        "resolved": False,
                        "manual_review_required": True,
                        "age_seconds": round(age_s, 1),
                        "local": _bar_dict(local_row),
                        "broker": _bar_dict(clean_broker),
                        "reason": err_msg,
                    },
                    deduplicate=False,
                )
                reconcile_recovery_mismatch_count(root, bare, now_ist=now_naive, last_error=err_msg)
                _record_critical_repair_alert(
                    root,
                    symbol=bare,
                    code="CONFLICT_REPAIR_FAILED",
                    evidence=err_msg,
                    next_action=f"Restore {bare}.db manually from verified backup immediately.",
                    now_iso=now_iso,
                )
                return {
                    "ok": False,
                    "changed": False,
                    "rolled_back": False,
                    "rollback_failed": True,
                    "symbol": bare,
                    "candle_time": target_stamp,
                    "error": err_msg,
                }
            rb_msg = f"Post-repair verification failed and rolled back cleanly: {exc}"
            append_mismatch_event(
                root,
                bare,
                {
                    "detected_at": now_iso,
                    "symbol": bare,
                    "candle_time": target_stamp,
                    "interval": BASE_STORE_INTERVAL,
                    "source": source_label,
                    "action": "CONFLICT_KEPT_LOCAL",
                    "resolved": False,
                    "manual_review_required": True,
                    "age_seconds": round(age_s, 1),
                    "local": _bar_dict(local_row),
                    "incoming": _bar_dict(clean_broker),
                    "reason": rb_msg,
                },
            )
            reconcile_recovery_mismatch_count(root, bare, now_ist=now_naive, last_error=rb_msg)
            _record_critical_repair_alert(
                root,
                symbol=bare,
                code="CONFLICT_REPAIR_FAILED",
                evidence=f"Repair verification failed & rolled back cleanly: {exc}",
                next_action=f"Inspect {bare}.db and FYERS history before retrying repair.",
                now_iso=now_iso,
            )
            return {
                "ok": False,
                "changed": False,
                "rolled_back": True,
                "rollback_failed": False,
                "symbol": bare,
                "candle_time": target_stamp,
                "error": rb_msg,
            }

        rev_record = {
            "timestamp": now_iso,
            "symbol": bare,
            "candle_time": target_stamp,
            "interval": BASE_STORE_INTERVAL,
            "source": source_label,
            "action": revision_action_name,
            "resolved": True,
            "age_seconds": round(age_s, 1),
            "local": _bar_dict(local_row),
            "broker": _bar_dict(clean_broker),
            "reason": policy_reason,
            "rollback_path": str(rb_file) if rb_file is not None else "",
            "rollback_sha256": rollback_sha,
            "derived_30m": derived_30m,
        }
        append_revision_event(root, bare, rev_record)
        append_mismatch_event(root, bare, rev_record)
        rem = reconcile_recovery_mismatch_count(root, bare, now_ist=now_naive)

        return {
            "ok": True,
            "changed": True,
            "rolled_back": False,
            "symbol": bare,
            "candle_time": target_stamp,
            "before": _bar_dict(local_row),
            "after": _bar_dict(clean_broker),
            "total_rows": total_before,
            "integrity": "ok",
            "derived_30m": derived_30m,
            "rollback_path": str(rb_file) if rb_file is not None else "",
            "rollback_sha256": rollback_sha,
            "unresolved_remaining": rem,
            "audit_record": rev_record,
        }
    finally:
        lock_ctx.__exit__(None, None, None)


def reconcile_pending_symbol_conflicts(
    data_dir: str | Path,
    symbol: str,
    *,
    history_fn: Callable[[str, str, datetime, datetime], Sequence[Any]] | None,
    now_ist: datetime | None = None,
    security_category: str | None = None,
    policy: ConflictResolutionPolicy | None = None,
    check_external_blocker: bool = True,
) -> dict[str, Any]:
    """Re-check pending unresolved mismatches for ``symbol`` safely on restart/reconnect."""
    root = Path(data_dir)
    bare = _bare_symbol(symbol)
    now_naive = _to_naive_ist(now_ist)
    mm_dir = root / "live" / "sync_ohlcv_mismatches"
    unresolved_cnt, _, active = summarize_unresolved_mismatches(mm_dir, bare)
    if unresolved_cnt == 0:
        reconcile_recovery_mismatch_count(root, bare, now_ist=now_naive)
        return {"ok": True, "symbol": bare, "repaired": 0, "remaining": 0, "checked": 0}

    stamps = [str(r.get("candle_time") or "").strip() for r in active if r.get("candle_time")]
    if not stamps or history_fn is None:
        return {
            "ok": False,
            "symbol": bare,
            "repaired": 0,
            "remaining": unresolved_cnt,
            "checked": 0,
            "error": "No FYERS history source available to verify pending conflicts"
            if history_fn is None
            else "No valid conflict timestamps found",
        }

    # Cache raw FYERS responses per calendar day to avoid duplicate RPC calls on multi-slot days.
    day_cache: dict[date, list[Any]] = {}

    def _cached_history(sym: str, iv: str, lo: datetime, hi: datetime) -> Sequence[Any]:
        if lo.date() == hi.date() and lo.date() in day_cache:
            return day_cache[lo.date()]
        res = list(history_fn(sym, iv, lo, hi))
        if lo.date() == hi.date():
            day_cache[lo.date()] = res
        return res

    repaired = 0
    errors: list[str] = []
    eff_policy = policy or ConflictResolutionPolicy()
    for stamp in stamps:
        verified, v_err = verify_broker_15m_candle(
            bare,
            stamp,
            _cached_history,
            now_ist=now_naive,
            security_category=security_category,
        )
        if verified is None:
            errors.append(v_err)
            continue
        _ts, bo, bh, blo, bc, bv = verified
        outcome = guarded_replace_15m_candle(
            root,
            bare,
            stamp,
            (bo, bh, blo, bc, bv),
            source_label="fyers_historical_recheck",
            now_ist=now_naive,
            security_category=security_category,
            policy=eff_policy,
            explicit_operator_repair=False,
            check_external_blocker=check_external_blocker,
            create_rollback_copy=False,
        )
        if outcome.get("ok"):
            if outcome.get("changed"):
                repaired += 1
        elif outcome.get("error"):
            errors.append(str(outcome["error"]))

    rem_after, _, _ = summarize_unresolved_mismatches(mm_dir, bare)
    reconcile_recovery_mismatch_count(root, bare, now_ist=now_naive)
    return {
        "ok": rem_after == 0 and not errors,
        "symbol": bare,
        "repaired": repaired,
        "remaining": rem_after,
        "checked": len(stamps),
        "error": "; ".join(errors),
    }


__all__ = [
    "ConflictResolutionPolicy",
    "DEFAULT_AUTO_CORRECT_MAX_AGE_S",
    "DEFAULT_MAX_PRICE_DEVIATION_PCT",
    "RESOLVED_MISMATCH_ACTIONS",
    "append_mismatch_event",
    "append_revision_event",
    "candle_revisions_file",
    "evaluate_conflict_policy",
    "guarded_replace_15m_candle",
    "is_partial_tick_signature",
    "load_live_tick_written_stamps",
    "ohlcv_equal",
    "read_mismatch_records",
    "reconcile_pending_symbol_conflicts",
    "reconcile_recovery_mismatch_count",
    "record_live_tick_written_stamp",
    "summarize_unresolved_mismatches",
    "sync_mismatch_file",
    "verify_broker_15m_candle",
]
