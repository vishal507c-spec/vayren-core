"""Phase 6 unified candle-data health monitoring & deduplicated alert engine.

Observes the complete 15m candle pipeline cleanly isolated from LIVE trading:
  Tick / History -> EC2 Temp Buffer -> Local Sync -> Local 15m DB -> MARKET Chart

Latency & honesty guarantees:
* Inspects ONLY selected symbols (never globs or scans all 530 DBs on UI open).
* Makes zero synchronous broker network calls during fast health views.
* Reports ``zero_gaps_verified = True`` ONLY across a bounded verified calendar
  range with valid writable 15m stores, zero unacked EC2 rows, zero corrupt DBs,
  zero OHLCV revision mismatches, and zero uncertain special sessions.
* Persists deduplicated alerts in ``live/candle_health_alerts.json`` (merging
  EC2 durable alerts stored while PC/UI were offline) so repeated cycles update
  counters & ``last_seen_at`` without alert spam.
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import os
import sqlite3
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from app.services.candle_backup_service import CandleBackupService
from app.services.candle_reconciliation_service import summarize_unresolved_mismatches
from app.services.candle_sync_client_service import (
    collector_quarantine_path,
    collector_status_path,
    load_collector_selection,
    load_preview_strategy_symbols,
    load_recovery_state,
    sync_mismatch_dir,
)
from app.services.ec2_candle_buffer_service import (
    FYERS_15M_MAX_LOOKBACK_DAYS,
    atomic_write_json,
)
from app.services.live_universe_authority import resolve_live_universe
from data.candle_policy import VENUE_TZ
from data.candle_store import (
    detect_symbol_ambiguity,
    inspect_range_coverage,
    inspect_store_interval,
    is_valid_15m_ohlcv_row,
    latest_candle,
    store_path,
)
from data.settings import special_session_status

VALID_HEALTH_STATES = (
    "HEALTHY",
    "CATCHING_UP",
    "PARTIAL",
    "OFFLINE",
    "STORAGE_BLOCKED",
    "CALENDAR_UNCERTAIN",
    "ERROR",
)

DEFAULT_CHECKED_RANGE_DAYS = 14
DEFAULT_LOCAL_STALL_MINUTES = 180
DEFAULT_LOOKBACK_WARN_DAYS = 30
DEFAULT_REJECT_WARN_THRESHOLD = 5
MAX_QUARANTINE_DIAGNOSTIC_SAMPLES = 20
_BAR_CLOSE_DELTA = timedelta(minutes=15)


@dataclass(frozen=True)
class _ParsedQuarantineEntry:
    """One deduplicated quarantine event with its earliest observed timestamp."""

    event_key: str
    symbol: str
    raw_stamp: str
    reason: str
    first_recorded_dt: datetime | None
    first_recorded_iso: str
    unparseable: bool = False
    raw_count: int = 1


@dataclass(frozen=True)
class _QuarantineSummary:
    """Partitioned quarantine counts and event metadata for one snapshot."""

    recent_unresolved: int
    recovered: int
    historical: int
    duplicates_collapsed: int
    recent_unresolved_keys: tuple[str, ...]
    recent_unresolved_event_times: tuple[tuple[str, str], ...]
    first_event_at: str
    last_event_at: str
    unresolved_samples: tuple[dict[str, str], ...]


def _parse_iso_to_naive_ist(raw: str) -> datetime | None:
    """Parse an ISO timestamp (including UTC ``Z``) into naive IST wall clock."""
    text = str(raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    with contextlib.suppress(ValueError):
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is not None:
            return dt.astimezone(VENUE_TZ).replace(tzinfo=None)
        return dt
    return None


def _canonical_15m_stamp(raw: str) -> str | None:
    """Normalize a 15m candle timestamp string to ``YYYY-MM-DD HH:MM:SS``."""
    dt = _parse_iso_to_naive_ist(raw)
    if dt is None or dt.second != 0 or dt.minute % 15 != 0:
        return None
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _quarantine_event_digest(parts: tuple[str, ...]) -> str:
    payload = json.dumps(parts, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def _parse_quarantine_file(path: Path) -> tuple[tuple[_ParsedQuarantineEntry, ...], int]:
    """Read and deduplicate quarantine JSONL lines, keeping earliest ``recorded_at``."""
    if not path.is_file():
        return (), 0
    by_key: dict[str, _ParsedQuarantineEntry] = {}
    duplicates = 0
    with contextlib.suppress(OSError):
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        for ln in lines:
            stripped = ln.strip()
            if not stripped:
                continue
            sym = ""
            raw_stamp = ""
            reason = ""
            rec_dt: datetime | None = None
            rec_iso = ""
            key = ""
            unparseable = False
            parsed_ok = False
            with contextlib.suppress(ValueError):
                rec = json.loads(stripped)
                if isinstance(rec, dict):
                    parsed_ok = True
                    raw_rec_at = str(rec.get("recorded_at") or "").strip()
                    rec_dt = _parse_iso_to_naive_ist(raw_rec_at)
                    rec_iso = rec_dt.isoformat() if rec_dt is not None else ""
                    sym = str(rec.get("symbol") or "").strip().upper()
                    raw_stamp = str(rec.get("raw_stamp") or "").strip()
                    reason = str(rec.get("reason") or "").strip()
                    if sym or raw_stamp or reason:
                        payload = json.dumps(rec.get("payload"), sort_keys=True, default=str)
                        key = _quarantine_event_digest((sym, raw_stamp, reason, payload))
            if not parsed_ok or not key:
                unparseable = True
                key = _quarantine_event_digest(("raw", stripped))
            prev = by_key.get(key)
            if prev is not None:
                duplicates += 1
                # Anchor identical rejection events to their earliest observed time so
                # repeated re-logging cannot indefinitely reset the rolling 14d window,
                # while keeping raw_count so aged-out historical volume stays honest.
                earliest_dt = prev.first_recorded_dt
                earliest_iso = prev.first_recorded_iso
                if rec_dt is not None and (earliest_dt is None or rec_dt < earliest_dt):
                    earliest_dt = rec_dt
                    earliest_iso = rec_iso
                by_key[key] = _ParsedQuarantineEntry(
                    event_key=key,
                    symbol=prev.symbol,
                    raw_stamp=prev.raw_stamp,
                    reason=prev.reason,
                    first_recorded_dt=earliest_dt,
                    first_recorded_iso=earliest_iso,
                    unparseable=prev.unparseable,
                    raw_count=prev.raw_count + 1,
                )
                continue
            by_key[key] = _ParsedQuarantineEntry(
                event_key=key,
                symbol=sym,
                raw_stamp=raw_stamp,
                reason=reason,
                first_recorded_dt=rec_dt,
                first_recorded_iso=rec_iso,
                unparseable=unparseable,
            )
    return tuple(by_key.values()), duplicates


def _db_file_stat(db_path: Path) -> tuple[int, int, int, int] | None:
    if not db_path.is_file():
        return None
    try:
        st = db_path.stat()
    except OSError:
        return None
    wal_mtime = 0
    wal_size = 0
    wal_path = db_path.with_name(db_path.name + "-wal")
    if wal_path.is_file():
        with contextlib.suppress(OSError):
            wst = wal_path.stat()
            wal_mtime = wst.st_mtime_ns
            wal_size = wst.st_size
    return (st.st_mtime_ns, st.st_size, wal_mtime, wal_size)


def _read_verified_15m_candle_dt_ro(data_dir: Path, symbol: str, raw_stamp: str) -> datetime | None:
    """Strictly read-only check for a valid stored 15m candle at ``(symbol, raw_stamp)``."""
    canon_stamp = _canonical_15m_stamp(raw_stamp)
    if not symbol or canon_stamp is None:
        return None
    if detect_symbol_ambiguity(data_dir, symbol) is not None:
        return None
    db_path = store_path(data_dir, symbol)
    if not db_path.is_file():
        return None
    con: sqlite3.Connection | None = None
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        row = con.execute(
            "SELECT candle_time, open, high, low, close, volume "
            "FROM ohlcv WHERE candle_time = ? LIMIT 1",
            (canon_stamp,),
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        if con is not None:
            with contextlib.suppress(Exception):
                con.close()
    if row is None:
        return None
    return is_valid_15m_ohlcv_row(row[0], row[1], row[2], row[3], row[4], row[5])


def candle_health_alerts_path(data_dir: str | Path) -> Path:
    return Path(data_dir) / "live" / "candle_health_alerts.json"


def _interval_cache_path(data_dir: str | Path) -> Path:
    return Path(data_dir) / "live" / "candle_health_interval_cache.json"


def _fmt_bytes(n: int) -> str:
    val = float(max(0, int(n)))
    if val >= 1024**3:
        return f"{val / (1024**3):.2f} GiB"
    if val >= 1024**2:
        return f"{val / (1024**2):.1f} MiB"
    if val >= 1024:
        return f"{val / 1024:.1f} KiB"
    return f"{int(val)} B"


def _fast_sqlite_integrity(db_path: Path) -> tuple[bool, str]:
    if not db_path.is_file():
        return False, "Missing local DB file"
    con: sqlite3.Connection | None = None
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        res = con.execute("PRAGMA quick_check(1)").fetchone()
        if not res or str(res[0]).lower() != "ok":
            return False, f"SQLite quick_check failed: {res}"
        has_ohlcv = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ohlcv'"
        ).fetchone()
        if not has_ohlcv:
            return False, "Missing ohlcv table"
        return True, ""
    except sqlite3.Error as exc:
        return False, f"Corrupt/unreadable DB: {exc}"
    finally:
        if con is not None:
            with contextlib.suppress(Exception):
                con.close()


def _count_mismatch_records(mismatch_dir: Path, sym: str) -> tuple[int, str]:
    count, first_ts, _ = summarize_unresolved_mismatches(mismatch_dir, sym)
    return count, first_ts


def _count_local_quarantine(path: Path) -> int:
    if not path.is_file():
        return 0
    with contextlib.suppress(OSError):
        return sum(1 for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip())
    return 0


def _count_quarantine_split(path: Path, now_dt: datetime, within_days: int) -> tuple[int, int]:
    """Split quarantine records into (recent unique, historical) by ``recorded_at``.

    Kept as a lightweight wrapper over ``_parse_quarantine_file``.
    """
    entries, _ = _parse_quarantine_file(path)
    cutoff = now_dt - timedelta(days=max(1, int(within_days)))
    recent = 0
    historical = 0
    for entry in entries:
        if entry.unparseable or entry.first_recorded_dt is None:
            recent += 1
        elif entry.first_recorded_dt < cutoff:
            historical += entry.raw_count
        else:
            recent += 1
    return recent, historical


class CandleDataHealthService:
    """Fast, bounded monitoring & persistent alert engine for SYSTEM health view."""

    def __init__(
        self,
        data_dir: str | Path,
        *,
        checked_days: int = DEFAULT_CHECKED_RANGE_DAYS,
        sync_stall_minutes: int = DEFAULT_LOCAL_STALL_MINUTES,
        lookback_warn_days: int = DEFAULT_LOOKBACK_WARN_DAYS,
        reject_warn_threshold: int = DEFAULT_REJECT_WARN_THRESHOLD,
        security_category: str | None = None,
    ) -> None:
        self._dir = Path(data_dir)
        self._checked_days = max(1, min(60, int(checked_days)))
        self._sync_stall_minutes = max(1, int(sync_stall_minutes))
        self._lookback_warn_days = max(1, int(lookback_warn_days))
        self._reject_warn_threshold = max(1, int(reject_warn_threshold))
        self._security_category = security_category
        # Opt-in TTL cache for the poll path (cache_ttl_s>0): repeated UI
        # polls inside the window reuse one build instead of rescanning.
        self._snapshot_cache: tuple[tuple[Any, ...], float, dict[str, Any]] | None = None
        # Parse cache for quarantine JSONL keyed by (path, mtime_ns, size).
        self._quarantine_parse_cache: (
            tuple[tuple[str, int, int], tuple[_ParsedQuarantineEntry, ...], int] | None
        ) = None
        # Read-only DB recovery lookup cache keyed by (symbol, canonical_stamp)
        # -> (db_and_wal_stat, verified_candle_dt).
        self._recovery_cache: dict[
            tuple[str, str], tuple[tuple[int, int, int, int] | None, datetime | None]
        ] = {}

    def _analyze_quarantine(self, now_dt: datetime) -> _QuarantineSummary:
        qpath = collector_quarantine_path(self._dir)
        if not qpath.is_file():
            self._quarantine_parse_cache = None
            return _QuarantineSummary(
                recent_unresolved=0,
                recovered=0,
                historical=0,
                duplicates_collapsed=0,
                recent_unresolved_keys=(),
                recent_unresolved_event_times=(),
                first_event_at="",
                last_event_at="",
                unresolved_samples=(),
            )
        try:
            qst = qpath.stat()
            file_key = (str(qpath), qst.st_mtime_ns, qst.st_size)
        except OSError:
            file_key = ("", -1, -1)
        if (
            file_key[0]
            and self._quarantine_parse_cache is not None
            and self._quarantine_parse_cache[0] == file_key
        ):
            entries = self._quarantine_parse_cache[1]
            duplicates = self._quarantine_parse_cache[2]
        else:
            entries, duplicates = _parse_quarantine_file(qpath)
            if file_key[0]:
                self._quarantine_parse_cache = (file_key, entries, duplicates)

        cutoff = now_dt - timedelta(days=max(1, int(self._checked_days)))
        recovered = 0
        historical = 0
        recent_keys: list[str] = []
        recent_event_times: list[tuple[str, str]] = []
        event_isos: list[str] = []
        samples: list[dict[str, str]] = []
        for entry in entries:
            if not entry.unparseable and entry.symbol and entry.raw_stamp:
                canon = _canonical_15m_stamp(entry.raw_stamp)
                if canon is not None:
                    cache_k = (entry.symbol, canon)
                    db_stat = _db_file_stat(store_path(self._dir, entry.symbol))
                    cached = self._recovery_cache.get(cache_k)
                    if cached is not None and cached[0] == db_stat:
                        verified_dt = cached[1]
                    else:
                        verified_dt = _read_verified_15m_candle_dt_ro(
                            self._dir, entry.symbol, canon
                        )
                        self._recovery_cache[cache_k] = (db_stat, verified_dt)
                    if verified_dt is not None and verified_dt + _BAR_CLOSE_DELTA <= now_dt:
                        recovered += 1
                        continue
            is_recent = (
                entry.unparseable
                or entry.first_recorded_dt is None
                or entry.first_recorded_dt >= cutoff
            )
            if is_recent:
                recent_keys.append(entry.event_key)
                recent_event_times.append((entry.event_key, entry.first_recorded_iso))
                if entry.first_recorded_iso:
                    event_isos.append(entry.first_recorded_iso)
                samples.append(
                    {
                        "symbol": entry.symbol,
                        "raw_stamp": entry.raw_stamp,
                        "reason": entry.reason or "unparseable",
                        "recorded_at": entry.first_recorded_iso,
                        "age_class": "recent",
                    }
                )
            else:
                historical += entry.raw_count
                samples.append(
                    {
                        "symbol": entry.symbol,
                        "raw_stamp": entry.raw_stamp,
                        "reason": entry.reason or "unparseable",
                        "recorded_at": entry.first_recorded_iso,
                        "age_class": "historical",
                    }
                )
        samples.sort(key=lambda s: (s["age_class"], s["symbol"], s["raw_stamp"], s["reason"]))
        return _QuarantineSummary(
            recent_unresolved=len(recent_keys),
            recovered=recovered,
            historical=historical,
            duplicates_collapsed=duplicates,
            recent_unresolved_keys=tuple(sorted(recent_keys)),
            recent_unresolved_event_times=tuple(sorted(recent_event_times)),
            first_event_at=min(event_isos) if event_isos else "",
            last_event_at=max(event_isos) if event_isos else "",
            unresolved_samples=tuple(samples[:MAX_QUARANTINE_DIAGNOSTIC_SAMPLES]),
        )

    def _load_interval_cache(self) -> dict[str, dict[str, Any]]:
        p = _interval_cache_path(self._dir)
        if p.is_file():
            with contextlib.suppress(OSError, ValueError):
                raw = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and isinstance(raw.get("entries"), dict):
                    return dict(raw["entries"])
        return {}

    def _save_interval_cache(self, entries: Mapping[str, dict[str, Any]]) -> None:
        with contextlib.suppress(OSError):
            atomic_write_json(
                _interval_cache_path(self._dir),
                {"kind": "vayren.candle_health_interval_cache", "version": 1, "entries": entries},
            )

    def _load_local_alerts_store(self) -> dict[str, Any]:
        p = candle_health_alerts_path(self._dir)
        if p.is_file():
            with contextlib.suppress(OSError, ValueError):
                raw = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    return raw
        return {"kind": "vayren.candle_health_alerts", "version": 1, "records": {}}

    def _persist_dedup_alerts(
        self,
        *,
        now_iso: str,
        pc_desired: Mapping[str, Mapping[str, str]],
        ec2_alerts: Sequence[Mapping[str, Any]],
        event_meta: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        alerts_path = candle_health_alerts_path(self._dir)
        store = self._load_local_alerts_store()
        raw_records = store.get("records")
        records: dict[str, dict[str, Any]] = (
            copy.deepcopy(raw_records) if isinstance(raw_records, dict) else {}
        )
        prev_canonical = json.dumps(
            raw_records if isinstance(raw_records, dict) else {}, sort_keys=True
        )
        meta_map = event_meta or {}
        new_reject_events = 0

        # Update local PC alerts without spamming duplicates.
        for key, item in pc_desired.items():
            existing = records.get(key)
            meta = meta_map.get(key)
            if meta is not None:
                curr_keys = set(meta.get("event_keys") or ())
                event_times: dict[str, str] = dict(meta.get("event_times") or {})
                curr_cstat = int(meta.get("c_stat_quarantined_count") or 0)
                first_ev = str(meta.get("first_event_at") or "")
                last_ev = str(meta.get("last_event_at") or "")
                if existing and bool(existing.get("active", False)):
                    existing["severity"] = item["severity"]
                    existing["evidence"] = item["evidence"]
                    existing["next_action"] = item["next_action"]
                    if "seen_event_keys" not in existing:
                        # Legacy v1 active record upgrade: adopt current keys without
                        # bumping occurrences or refreshing last_seen_at to poll time.
                        existing["seen_event_keys"] = sorted(curr_keys)
                        existing["c_stat_quarantined_count"] = curr_cstat
                        existing["last_event_at"] = last_ev or str(
                            existing.get("last_seen_at") or now_iso
                        )
                    else:
                        prev_keys = set(existing.get("seen_event_keys") or ())
                        prev_cstat = int(existing.get("c_stat_quarantined_count") or 0)
                        new_keys = curr_keys - prev_keys
                        cstat_increased = curr_cstat > prev_cstat
                        new_count = len(new_keys) + (1 if cstat_increased and not new_keys else 0)
                        if new_count > 0:
                            new_reject_events += new_count
                            new_isos = [event_times[k] for k in new_keys if event_times.get(k)]
                            new_last = max(new_isos) if new_isos else (last_ev or now_iso)
                            existing["occurrences"] = (
                                int(existing.get("occurrences") or 1) + new_count
                            )
                            existing["last_seen_at"] = new_last
                            existing["last_event_at"] = last_ev or new_last
                            existing["seen_event_keys"] = sorted(prev_keys | curr_keys)
                        existing["c_stat_quarantined_count"] = curr_cstat
                else:
                    opened_first = first_ev or last_ev or now_iso
                    opened_last = last_ev or now_iso
                    new_reject_events += len(curr_keys) + (
                        1 if curr_cstat > 0 and not curr_keys else 0
                    )
                    records[key] = {
                        "key": key,
                        "source": "LOCAL_PC",
                        "code": item["code"],
                        "severity": item["severity"],
                        "symbol": item["symbol"],
                        "first_seen_at": opened_first,
                        "last_seen_at": opened_last,
                        "occurrences": 1,
                        "evidence": item["evidence"],
                        "next_action": item["next_action"],
                        "active": True,
                        "resolved_at": "",
                        "seen_event_keys": sorted(curr_keys),
                        "last_event_at": opened_last,
                        "c_stat_quarantined_count": curr_cstat,
                    }
            elif existing and bool(existing.get("active", False)):
                existing["severity"] = item["severity"]
                existing["evidence"] = item["evidence"]
                existing["next_action"] = item["next_action"]
                existing["last_seen_at"] = now_iso
                existing["occurrences"] = int(existing.get("occurrences") or 1) + 1
            else:
                records[key] = {
                    "key": key,
                    "source": "LOCAL_PC",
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
            if (
                existing.get("source") == "LOCAL_PC"
                and key not in pc_desired
                and bool(existing.get("active", False))
            ):
                existing["active"] = False
                existing["resolved_at"] = now_iso
                existing.pop("seen_event_keys", None)
                existing.pop("c_stat_quarantined_count", None)

        active_pc = [r for r in records.values() if bool(r.get("active", False))]
        inactive_pc = sorted(
            [r for r in records.values() if not bool(r.get("active", False))],
            key=lambda r: str(r.get("resolved_at") or ""),
            reverse=True,
        )[:40]
        new_records = {r["key"]: r for r in [*active_pc, *inactive_pc]}
        new_canonical = json.dumps(new_records, sort_keys=True)
        if new_canonical != prev_canonical:
            store["records"] = new_records
            store["updated_at"] = now_iso
            with contextlib.suppress(OSError):
                atomic_write_json(alerts_path, store)

        # Combine durable EC2 alerts + local deduplicated alerts cleanly.
        combined: dict[str, dict[str, Any]] = {}
        for row in ec2_alerts:
            if not isinstance(row, Mapping):
                continue
            k = str(row.get("key") or f"EC2:{row.get('code')}:{row.get('symbol') or 'GLOBAL'}")
            combined[k] = {
                "key": k,
                "source": str(row.get("source") or "EC2"),
                "code": str(row.get("code") or "EC2_ALERT"),
                "severity": str(row.get("severity") or "WARNING"),
                "symbol": str(row.get("symbol") or ""),
                "first_seen_at": str(row.get("first_seen_at") or ""),
                "last_seen_at": str(row.get("last_seen_at") or ""),
                "occurrences": int(row.get("occurrences") or 1),
                "evidence": str(row.get("evidence") or ""),
                "next_action": str(row.get("next_action") or ""),
            }
        for r in active_pc:
            combined[r["key"]] = {
                "key": r["key"],
                "source": "LOCAL_PC",
                "code": str(r.get("code") or ""),
                "severity": str(r.get("severity") or "WARNING"),
                "symbol": str(r.get("symbol") or ""),
                "first_seen_at": str(r.get("first_seen_at") or ""),
                "last_seen_at": str(r.get("last_seen_at") or ""),
                "occurrences": int(r.get("occurrences") or 1),
                "evidence": str(r.get("evidence") or ""),
                "next_action": str(r.get("next_action") or ""),
            }

        sorted_alerts = sorted(
            combined.values(),
            key=lambda a: (0 if a["severity"] == "CRITICAL" else 1, a["first_seen_at"], a["code"]),
        )
        return sorted_alerts, new_reject_events

    def build_health_snapshot(
        self,
        *,
        now_ist: datetime | None = None,
        symbols: Sequence[str] | None = None,
        ec2_status: Mapping[str, Any] | None = None,
        collector_status: Mapping[str, Any] | None = None,
        broker_connected: bool | None = None,
        broker_status_label: str = "",
        backup_service: CandleBackupService | None = None,
        cache_ttl_s: float = 0.0,
    ) -> dict[str, Any]:
        """Build bounded fast Candle Data Health report without scanning all 530 DBs.

        ``cache_ttl_s`` (opt-in, poll path only): within the TTL, a call
        with the same key returns a copy of the previous build. Default
        0 = always rebuild (existing behavior, used by action paths).
        """
        t0 = time.monotonic()
        cache_key: tuple[Any, ...] = (
            tuple(str(s) for s in symbols) if symbols is not None else None,
            broker_connected,
            broker_status_label,
            str(ec2_status.get("state") or "") if isinstance(ec2_status, Mapping) else "",
            str(ec2_status.get("last_tick_at") or "") if isinstance(ec2_status, Mapping) else "",
            str(ec2_status.get("server_sha") or "") if isinstance(ec2_status, Mapping) else "",
            (int(ec2_status.get("unacked_rows") or 0) if isinstance(ec2_status, Mapping) else 0),
            (
                int(ec2_status.get("live_unacked_rows") or 0)
                if isinstance(ec2_status, Mapping)
                else 0
            ),
            (
                int(ec2_status.get("legacy_unacked_rows") or 0)
                if isinstance(ec2_status, Mapping)
                else 0
            ),
        )
        if cache_ttl_s > 0 and self._snapshot_cache is not None:
            cached_key, cached_at, cached_snap = self._snapshot_cache
            if cached_key == cache_key and (t0 - cached_at) < cache_ttl_s:
                return copy.deepcopy(cached_snap)
        now_dt = now_ist if now_ist is not None else datetime.now(VENUE_TZ).replace(tzinfo=None)
        now_iso = now_dt.isoformat()

        sel = load_collector_selection(self._dir)
        rec_state = load_recovery_state(self._dir)

        persisted_col: dict[str, Any] = {}
        st_path = collector_status_path(self._dir)
        if collector_status is None and st_path.is_file():
            with contextlib.suppress(OSError, ValueError):
                raw_st = json.loads(st_path.read_text(encoding="utf-8"))
                if isinstance(raw_st, dict):
                    persisted_col = raw_st
        c_stat = dict(collector_status) if collector_status is not None else persisted_col
        ec2 = (
            dict(ec2_status)
            if ec2_status is not None
            else dict(c_stat.get("ec2_buffer_health") or {})
        )
        ec2_total_unacked = int(ec2.get("unacked_rows") or 0)
        live_unacked_raw = ec2.get("live_unacked_rows")
        ec2_live_unacked = (
            int(live_unacked_raw) if live_unacked_raw is not None else ec2_total_unacked
        )
        ec2_legacy_unacked = int(ec2.get("legacy_unacked_rows") or 0)

        if symbols is not None:
            targets = tuple(sorted({str(s).strip().upper() for s in symbols if str(s).strip()}))
            sel_source = "explicit"
        else:
            # Single source of truth = authoritative EC2 LIVE strategy
            # universe (never the legacy collector-selection file, never a
            # hardcoded list). The persisted 3162-symbol selection poisoned
            # this panel for a day (Dec-16): it scanned thousands of stale
            # DBs and reported non-LIVE corruption as LIVE health.
            live_targets: tuple[str, ...] = ()
            with contextlib.suppress(Exception):
                resolution = resolve_live_universe(self._dir)
                if resolution.ok and resolution.symbols:
                    live_targets = tuple(
                        sorted(
                            {str(s).strip().upper() for s in resolution.symbols if str(s).strip()}
                        )
                    )
            if live_targets:
                targets = live_targets
                sel_source = "live_universe"
            elif sel is not None and sel.symbols:
                targets = sel.symbols
                sel_source = "persisted"
            else:
                targets = load_preview_strategy_symbols(self._dir)
                sel_source = "strategy_preview" if targets else "none"

        iv_cache = self._load_interval_cache()
        iv_cache_dirty = False

        scan_from = datetime.combine(
            now_dt.date() - timedelta(days=self._checked_days),
            datetime.min.time(),
        )
        checked_from_str = scan_from.strftime("%Y-%m-%d")
        checked_to_str = now_dt.strftime("%Y-%m-%d")
        fyers_floor_day = now_dt.date() - timedelta(days=FYERS_15M_MAX_LOOKBACK_DAYS - 1)

        mismatch_dir = sync_mismatch_dir(self._dir)
        per_sym_rec = (
            rec_state.get("per_symbol", {}) if isinstance(rec_state.get("per_symbol"), dict) else {}
        )

        symbol_rows: list[dict[str, Any]] = []
        pc_desired_alerts: dict[str, dict[str, str]] = {}
        corrupt_syms: list[str] = []
        mismatch_syms: list[str] = []
        uncertain_days_all: list[str] = []
        total_missing_slots = 0
        oldest_gap_overall = ""
        latest_verified_overall = ""
        latest_tick_overall = ""

        # Check today's special session status once up front.
        sp_today, sp_reason = special_session_status(now_dt.date())
        if sp_today == "UNVERIFIED":
            uncertain_days_all.append(f"{now_dt.date().isoformat()}: {sp_reason}")

        for sym in targets:
            db_p = store_path(self._dir, sym)
            ambig = detect_symbol_ambiguity(self._dir, sym)
            s_rec = dict(per_sym_rec.get(sym) or {})
            m_count, m_stamp = _count_mismatch_records(mismatch_dir, sym)
            tick_at = str(s_rec.get("last_received_tick") or "")
            if tick_at > latest_tick_overall:
                latest_tick_overall = tick_at

            if ambig is not None:
                corrupt_syms.append(sym)
                pc_desired_alerts[f"AMBIGUOUS_SYMBOL:{sym}"] = {
                    "code": "AMBIGUOUS_SYMBOL",
                    "severity": "CRITICAL",
                    "symbol": sym,
                    "evidence": ambig.reason,
                    "next_action": "Resolve duplicate symbol DB files safely before syncing.",
                }
                symbol_rows.append(
                    {
                        "symbol": sym,
                        "db_path": str(db_p),
                        "exists": db_p.is_file(),
                        "integrity_ok": False,
                        "interval_status": "AMBIGUOUS",
                        "last_verified_candle": "",
                        "missing_slots_count": 0,
                        "oldest_gap": "",
                        "mismatch_count": m_count,
                        "status": "ERROR",
                        "tone": 3,
                    }
                )
                continue

            if not db_p.is_file():
                symbol_rows.append(
                    {
                        "symbol": sym,
                        "db_path": str(db_p),
                        "exists": False,
                        "integrity_ok": True,
                        "interval_status": "ABSENT",
                        "last_verified_candle": "",
                        "missing_slots_count": 0,
                        "oldest_gap": checked_from_str,
                        "mismatch_count": m_count,
                        "status": "PARTIAL",
                        "tone": 2,
                    }
                )
                if not oldest_gap_overall or checked_from_str < oldest_gap_overall:
                    oldest_gap_overall = checked_from_str
                continue

            ic_ok, ic_err = _fast_sqlite_integrity(db_p)
            iv_status = "CORRUPT"
            iv_writable = False
            iv_reason = ""
            if ic_ok:
                st = db_p.stat()
                cached_iv = iv_cache.get(sym)
                if (
                    isinstance(cached_iv, dict)
                    and cached_iv.get("mtime_ns") == st.st_mtime_ns
                    and cached_iv.get("size") == st.st_size
                ):
                    iv_status = str(cached_iv.get("status") or "VALID_15M")
                    iv_writable = bool(cached_iv.get("writable", False))
                    iv_reason = str(cached_iv.get("reason") or "")
                else:
                    iv_rep = inspect_store_interval(db_p)
                    iv_status = iv_rep.status
                    iv_writable = iv_rep.writable
                    iv_reason = iv_rep.reason
                    iv_cache[sym] = {
                        "mtime_ns": st.st_mtime_ns,
                        "size": st.st_size,
                        "status": iv_status,
                        "writable": iv_writable,
                        "reason": iv_reason,
                    }
                    iv_cache_dirty = True
            if not ic_ok or not iv_writable:
                err_txt = ic_err or iv_reason or "Non-writable store"
                corrupt_syms.append(sym)
                pc_desired_alerts[f"CORRUPT_LOCAL_DB:{sym}"] = {
                    "code": "CORRUPT_LOCAL_DB",
                    "severity": "CRITICAL",
                    "symbol": sym,
                    "evidence": err_txt,
                    "next_action": f"Preview and restore {sym}.db from verified local backup.",
                }
                symbol_rows.append(
                    {
                        "symbol": sym,
                        "db_path": str(db_p),
                        "exists": True,
                        "integrity_ok": False,
                        "interval_status": iv_status if ic_ok else "CORRUPT",
                        "last_verified_candle": "",
                        "missing_slots_count": 0,
                        "oldest_gap": "",
                        "mismatch_count": m_count,
                        "status": "ERROR",
                        "tone": 3,
                    }
                )
                continue

            cov = inspect_range_coverage(
                db_p,
                scan_from,
                now_dt,
                now_ist=now_dt,
                security_category=self._security_category,
            )
            lt = latest_candle(self._dir, sym)
            last_ver = str(lt["candle_time"]) if lt else ""
            if last_ver > latest_verified_overall:
                latest_verified_overall = last_ver

            miss_cnt = len(cov.missing_slots)
            total_missing_slots += miss_cnt
            if cov.special_session_uncertain:
                uncertain_days_all.extend(cov.special_session_uncertain)

            rec_first_gap = str(s_rec.get("first_missing") or "")
            slot_first_gap = cov.missing_slots[0] if cov.missing_slots else ""
            oldest_gap = min([g for g in (rec_first_gap, slot_first_gap) if g], default="")
            if oldest_gap and (not oldest_gap_overall or oldest_gap < oldest_gap_overall):
                oldest_gap_overall = oldest_gap

            if m_count > 0:
                mismatch_syms.append(sym)
                pc_desired_alerts[f"REVISION_MISMATCH:{sym}"] = {
                    "code": "REVISION_MISMATCH",
                    "severity": "CRITICAL",
                    "symbol": sym,
                    "evidence": f"{m_count} OHLCV mismatch(es) logged (first={m_stamp or '?'})",
                    "next_action": (
                        f"Inspect live/sync_ohlcv_mismatches/{sym}.jsonl; local preserved."
                    ),
                }

            if oldest_gap:
                with contextlib.suppress(ValueError):
                    g_day = date.fromisoformat(oldest_gap[:10])
                    age_d = (now_dt.date() - g_day).days
                    rem_d = FYERS_15M_MAX_LOOKBACK_DAYS - age_d
                    if rem_d <= self._lookback_warn_days:
                        pc_desired_alerts[f"LOOKBACK_EXPIRING:{sym}"] = {
                            "code": "LOOKBACK_EXPIRING",
                            "severity": "CRITICAL",
                            "symbol": sym,
                            "evidence": (
                                f"Oldest gap {oldest_gap} is {age_d}d old "
                                f"({max(0, rem_d)}d left in FYERS 366d limit)"
                            ),
                            "next_action": f"Recover {sym} gaps now before 366d history drops.",
                        }

            row_status = "HEALTHY"
            row_tone = 1
            if m_count > 0:
                row_status, row_tone = "ERROR", 3
            elif cov.special_session_uncertain:
                row_status, row_tone = "CALENDAR_UNCERTAIN", 2
            elif miss_cnt > 0:
                row_status, row_tone = "PARTIAL", 2

            symbol_rows.append(
                {
                    "symbol": sym,
                    "db_path": str(db_p),
                    "exists": True,
                    "integrity_ok": True,
                    "interval_status": iv_status,
                    "last_verified_candle": last_ver,
                    "missing_slots_count": miss_cnt,
                    "oldest_gap": oldest_gap,
                    "mismatch_count": m_count,
                    "status": row_status,
                    "tone": row_tone,
                }
            )

        if uncertain_days_all:
            pc_desired_alerts["CALENDAR_UNVERIFIED:GLOBAL"] = {
                "code": "CALENDAR_UNVERIFIED",
                "severity": "WARNING",
                "symbol": "",
                "evidence": f"Uncertain special calendar entry: {uncertain_days_all[0]}",
                "next_action": "Verify official exchange circular in settings; gaps never hidden.",
            }

        q_summary = self._analyze_quarantine(now_dt)
        quarantine_historical_cnt = q_summary.historical
        c_stat_q = max(0, int(c_stat.get("quarantined_count") or 0))
        quarantine_cnt = c_stat_q + q_summary.recent_unresolved
        alert_event_meta: dict[str, dict[str, Any]] = {}
        if quarantine_cnt >= self._reject_warn_threshold:
            c_stat_cycle_dt = _parse_iso_to_naive_ist(str(c_stat.get("last_cycle_at") or ""))
            fallback_event_at = c_stat_cycle_dt.isoformat() if c_stat_cycle_dt is not None else ""
            alert_event_meta["REPEATED_REJECTS:GLOBAL"] = {
                "event_keys": q_summary.recent_unresolved_keys,
                "event_times": dict(q_summary.recent_unresolved_event_times),
                "first_event_at": q_summary.first_event_at or fallback_event_at,
                "last_event_at": q_summary.last_event_at or fallback_event_at,
                "c_stat_quarantined_count": c_stat_q,
            }
            pc_desired_alerts["REPEATED_REJECTS:GLOBAL"] = {
                "code": "REPEATED_REJECTS",
                "severity": "WARNING",
                "symbol": "",
                "evidence": (
                    f"{quarantine_cnt} active unresolved rejected/quarantined 15m bars "
                    f"({q_summary.recovered} recovered, "
                    f"{quarantine_historical_cnt} historical unresolved)"
                ),
                "next_action": "Review quarantine JSONL for malformed timestamps or OHLCV bounds.",
            }

        last_sync_at = str(
            c_stat.get("last_successful_sync_at") or rec_state.get("last_successful_sync_at") or ""
        )
        if last_sync_at and targets:
            with contextlib.suppress(ValueError):
                ls_dt = datetime.fromisoformat(last_sync_at[:19])
                if ls_dt.tzinfo is not None:
                    ls_dt = ls_dt.replace(tzinfo=None)
                stall_mins = (now_dt - ls_dt).total_seconds() / 60.0
                if stall_mins >= self._sync_stall_minutes and (
                    ec2_live_unacked > 0 or total_missing_slots > 0
                ):
                    pc_desired_alerts["SYNC_STALLED:GLOBAL"] = {
                        "code": "SYNC_STALLED",
                        "severity": "WARNING",
                        "symbol": "",
                        "evidence": (
                            f"No successful sync for {round(stall_mins / 60.0, 1)}h "
                            f"(last={last_sync_at[:19]})"
                        ),
                        "next_action": "Verify EC2 connectivity and run recovery sync.",
                    }

        if iv_cache_dirty:
            self._save_interval_cache(iv_cache)

        ec2_alerts = list(ec2.get("alerts") or []) if isinstance(ec2.get("alerts"), list) else []
        merged_alerts, new_reject_events = self._persist_dedup_alerts(
            now_iso=now_iso,
            pc_desired=pc_desired_alerts,
            ec2_alerts=ec2_alerts,
            event_meta=alert_event_meta,
        )

        storage_blocked = bool(ec2.get("storage_blocked", False)) or (
            str(ec2.get("state") or "") == "STORAGE_BLOCKED"
        )
        ec2_unacked = ec2_live_unacked
        ec2_used = int(ec2.get("buffer_bytes") or 0)
        ec2_limit = int(ec2.get("hard_limit_bytes") or 512 * 1024 * 1024)
        ec2_free = int(ec2.get("disk_free_bytes") or 0)
        oldest_unacked = str(
            (
                ec2.get("oldest_live_unacked")
                if "oldest_live_unacked" in ec2
                else ec2.get("oldest_unacked")
            )
            or ""
        )
        oldest_legacy_unacked = str(ec2.get("oldest_legacy_unacked") or "")
        sync_lag_s = ec2.get("sync_lag_seconds")
        sync_lag_label = (
            f"{round(float(sync_lag_s) / 60.0, 1)}m"
            if isinstance(sync_lag_s, (int, float))
            else ("0m" if ec2_unacked == 0 else "Unknown")
        )

        if broker_connected is not None:
            broker_avail = bool(broker_connected)
        elif ec2:
            broker_avail = bool(ec2.get("broker_available", False))
        else:
            broker_avail = bool(c_stat.get("broker_available", False))

        if not broker_status_label:
            broker_status_label = str(ec2.get("broker_status") or "")
            if not broker_status_label:
                broker_status_label = "CONNECTED" if broker_avail else "UNVERIFIED / OFFLINE"

        absent_cnt = sum(1 for r in symbol_rows if not r["exists"])
        last_error = str(
            ec2.get("alert_message") or c_stat.get("last_error") or ec2.get("last_error") or ""
        )

        # Canonical 7-state classification precedence.
        if storage_blocked:
            overall_state, overall_tone = "STORAGE_BLOCKED", 3
        elif corrupt_syms or mismatch_syms or quarantine_cnt >= self._reject_warn_threshold:
            overall_state, overall_tone = "ERROR", 3
        elif uncertain_days_all:
            overall_state, overall_tone = "CALENDAR_UNCERTAIN", 2
        elif not broker_avail and (ec2_unacked > 0 or total_missing_slots > 0 or absent_cnt > 0):
            overall_state, overall_tone = "OFFLINE", 3
        elif ec2_unacked > 0:
            overall_state, overall_tone = "CATCHING_UP", 2
        elif total_missing_slots > 0 or absent_cnt > 0 or not targets:
            overall_state, overall_tone = "PARTIAL", 2
        elif any(a.get("severity") == "CRITICAL" for a in merged_alerts):
            overall_state, overall_tone = "ERROR", 3
        else:
            overall_state, overall_tone = "HEALTHY", 1

        zero_gaps_verified = (
            overall_state == "HEALTHY"
            and bool(targets)
            and absent_cnt == 0
            and total_missing_slots == 0
            and not uncertain_days_all
            and ec2_unacked == 0
            and not corrupt_syms
            and not mismatch_syms
        )

        bk_svc = backup_service or CandleBackupService(self._dir)
        bk_summary = bk_svc.latest_backup_summary()
        bk_plan = bk_svc.recommend_schedule_and_retention(scope="selected", symbols=targets)
        recent_backups = [
            {
                "backup_id": str(b.get("backup_id") or ""),
                "scope": str(b.get("scope") or ""),
                "created_at": str(b.get("created_at") or ""),
                "db_count": int(b.get("db_count") or 0),
                "total_bytes": int(b.get("total_bytes") or 0),
                "verified": bool(b.get("verified", False)),
            }
            for b in bk_svc.list_backups()[:8]
            if b.get("kind") == "vayren.candle_backup"
        ]

        stages = [
            {
                "name": "1. Tick / History Source",
                "owner": "FYERS API v3 / WS",
                "last_event_time": latest_tick_overall or now_iso,
                "last_verified_candle": str(ec2.get("last_collected_candle") or ""),
                "pending_gaps": 0 if broker_avail else total_missing_slots,
                "status": "CONNECTED" if broker_avail else "OFFLINE",
                "tone": 1 if broker_avail else 3,
                "error_source": "" if broker_avail else broker_status_label,
            },
            {
                "name": "2. EC2 Temp Buffer",
                "owner": "EC2CandleBufferService",
                "last_event_time": str(ec2.get("last_successful_collect_at") or ""),
                "last_verified_candle": str(ec2.get("last_collected_candle") or ""),
                "pending_gaps": ec2_unacked,
                "legacy_pending": ec2_legacy_unacked,
                "status": str(ec2.get("state") or ("UNDEPLOYED" if not ec2 else "HEALTHY")),
                "tone": 3
                if storage_blocked
                else (2 if ec2_unacked > 0 or ec2_legacy_unacked > 0 or not ec2 else 1),
                "error_source": str(ec2.get("alert_message") or ec2.get("last_error") or ""),
            },
            {
                "name": "3. Local Sync Client",
                "owner": "CandleCollectorSyncService",
                "last_event_time": last_sync_at,
                "last_verified_candle": latest_verified_overall,
                "pending_gaps": total_missing_slots + len(mismatch_syms),
                "status": "ERROR" if mismatch_syms else ("CATCHING_UP" if ec2_unacked else "READY"),
                "tone": 3 if mismatch_syms else (2 if ec2_unacked else 1),
                "error_source": f"Mismatches: {','.join(mismatch_syms)}" if mismatch_syms else "",
            },
            {
                "name": "4. Local 15m DB Store",
                "owner": "D:\\ZerodhaTradingData (*.db)",
                "last_event_time": str(bk_summary.get("latest_backup_at") or ""),
                "last_verified_candle": latest_verified_overall,
                "pending_gaps": total_missing_slots + len(corrupt_syms),
                "status": (
                    "ERROR"
                    if corrupt_syms
                    else ("PARTIAL" if total_missing_slots else "VERIFIED_15M")
                ),
                "tone": 3 if corrupt_syms else (2 if total_missing_slots else 1),
                "error_source": f"Corrupt DBs: {','.join(corrupt_syms)}" if corrupt_syms else "",
            },
            {
                "name": "5. MARKET Chart",
                "owner": "MarketState (closed + 1 provisional)",
                "last_event_time": now_iso,
                "last_verified_candle": latest_verified_overall,
                "pending_gaps": total_missing_slots,
                "status": "CALENDAR_UNCERTAIN"
                if uncertain_days_all
                else ("GAP_VISIBLE" if total_missing_slots else "SYNCED"),
                "tone": 2 if (uncertain_days_all or total_missing_slots) else 1,
                "error_source": uncertain_days_all[0] if uncertain_days_all else "",
            },
        ]

        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
        api_usage = (
            dict(ec2.get("api_usage") or {})
            if isinstance(ec2.get("api_usage"), dict) and ec2.get("api_usage")
            else (
                dict(c_stat.get("api_usage") or {})
                if isinstance(c_stat.get("api_usage"), dict)
                else {}
            )
        )
        ws_status = str(ec2.get("ws_status") or ("CONNECTED" if broker_avail else "OFFLINE"))
        last_tick_at = str(ec2.get("last_tick_at") or "")
        invalid_422_cnt = int(ec2.get("invalid_symbols_422_count") or 0)
        api_day_used = int(api_usage.get("day_used") or 0)
        api_per_day = int(api_usage.get("per_day") or 4500)
        api_rem = int(api_usage.get("day_remaining") or max(0, api_per_day - api_day_used))
        cooldown_rem_s = float(api_usage.get("cooldown_remaining_s") or 0.0)
        ec2_sha = str(ec2.get("server_sha") or os.environ.get("VAYREN_SERVER_SHA", "") or "")
        ec2_buf_summary = (
            f"{_fmt_bytes(ec2_used)} / {_fmt_bytes(ec2_limit)} "
            f"(Free: {_fmt_bytes(ec2_free) if ec2_free else 'N/A'}, Unacked: {ec2_unacked}, "
            + (f"Legacy: {ec2_legacy_unacked}, " if ec2_legacy_unacked else "")
            + f"WS: {ws_status}, 422: {invalid_422_cnt})"
        )
        api_label = f"API {api_day_used}/{api_per_day} (rem {api_rem}" + (
            f", cd {int(cooldown_rem_s)}s)" if cooldown_rem_s > 0 else ")"
        )
        broker_feed_rich = f"{broker_status_label} | {api_label}"
        if last_tick_at:
            broker_feed_rich += f" | Tick: {last_tick_at}"
        if ec2_sha:
            broker_feed_rich += f" | EC2: {ec2_sha[:7]}"
        snapshot: dict[str, Any] = {
            "ok": True,
            "domain": "CANDLE_DATA_MONITORING",
            "live_trading_isolated": True,
            "live_isolation_note": "Candle data health & alerts are separate from LIVE orders.",
            "overall_state": overall_state,
            "overall_tone": overall_tone,
            "zero_gaps_verified": zero_gaps_verified,
            "collector_selection_active": bool(targets)
            and sel_source in ("live_universe", "persisted"),
            "selection_source": sel_source,
            "quarantine_recent_count": quarantine_cnt,
            "quarantine_historical_count": quarantine_historical_cnt,
            "quarantine_recovered_count": q_summary.recovered,
            "quarantine_new_count": new_reject_events,
            "quarantine_active_unresolved_count": quarantine_cnt,
            "quarantine_last_event_at": q_summary.last_event_at,
            "quarantine_diagnostics": {
                "new_rejections": new_reject_events,
                "recovered_candles": q_summary.recovered,
                "unresolved_historical": quarantine_historical_cnt,
                "unresolved_recent": q_summary.recent_unresolved,
                "active_problems": len(merged_alerts),
                "duplicate_events_collapsed": q_summary.duplicates_collapsed,
                "last_rejection_event_at": q_summary.last_event_at,
                "unresolved_samples": list(q_summary.unresolved_samples),
            },
            "collector_status": str(ec2.get("state") or ("IDLE" if not targets else overall_state)),
            "ws_status": ws_status,
            "last_tick_at": last_tick_at,
            "invalid_symbols_422_count": invalid_422_cnt,
            "api_usage": api_usage,
            "ec2_sha": ec2_sha,
            "data_dir": str(self._dir),
            "scanned_db_count": len(targets),
            "selected_count": len(targets),
            "selected_summary": (
                f"{len(targets)} selected "
                f"({'ACTIVE' if sel_source in ('live_universe', 'persisted') else 'PREVIEW'})"
            ),
            "checked_from": checked_from_str,
            "checked_to": checked_to_str,
            "checked_range_label": f"{checked_from_str}..{checked_to_str} ({self._checked_days}d)",
            "fyers_floor": fyers_floor_day.isoformat(),
            "total_missing_slots": total_missing_slots,
            "oldest_gap": oldest_gap_overall,
            "last_verified_candle": latest_verified_overall,
            "ec2_buffer_used_bytes": ec2_used,
            "ec2_buffer_limit_bytes": ec2_limit,
            "ec2_disk_free_bytes": ec2_free,
            "ec2_buffer_summary": ec2_buf_summary,
            "ec2_unacked_rows": ec2_unacked,
            "ec2_live_unacked_rows": ec2_unacked,
            "ec2_legacy_unacked_rows": ec2_legacy_unacked,
            "ec2_total_unacked_rows": ec2_total_unacked,
            "oldest_unacked": oldest_unacked,
            "oldest_legacy_unacked": oldest_legacy_unacked,
            "sync_lag_label": sync_lag_label,
            "broker_available": broker_avail,
            "broker_feed_label": broker_feed_rich,
            "last_successful_sync_at": last_sync_at,
            "last_error": last_error,
            "scan_duration_ms": elapsed_ms,
            "symbols": symbol_rows,
            "alerts": merged_alerts,
            "alert_count": len(merged_alerts),
            "backups": recent_backups,
            "latest_backup_summary": bk_summary,
            "backup_plan": bk_plan,
            "stages": stages,
        }
        if cache_ttl_s > 0:
            self._snapshot_cache = (cache_key, time.monotonic(), copy.deepcopy(snapshot))
        return snapshot


__all__ = [
    "DEFAULT_CHECKED_RANGE_DAYS",
    "DEFAULT_LOCAL_STALL_MINUTES",
    "DEFAULT_LOOKBACK_WARN_DAYS",
    "DEFAULT_REJECT_WARN_THRESHOLD",
    "VALID_HEALTH_STATES",
    "CandleDataHealthService",
    "candle_health_alerts_path",
]
