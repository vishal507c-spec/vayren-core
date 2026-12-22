"""Dry-run-only retention evaluation for the EC2 temporary candle buffer.

Hard safety contract:
* this module performs read-only SELECT/PRAGMA reads only;
* no DELETE/UPDATE/INSERT is ever issued;
* actual deletion is disabled and requires separate explicit authorization;
* ACK alone is NOT deletion proof: every ACKed row remains protected from this
  run, and existing ACKed records (including the 108,029 production rows) are
  never deleted by this policy;
* current LIVE sessions, warm-up history, recovery data, unverified/unacked
  rows, conflicts, and pending/revised candles are all protected and reported.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from data.candle_policy import VENUE_TZ
from data.candle_store import BASE_STORE_INTERVAL, normalize_store_symbol

DEFAULT_WARMUP_DAYS = 30
DEFAULT_RETENTION_DAYS = 7
MAX_REPORT_SAMPLES = 50


class RetentionDeletionDisabled(PermissionError):  # noqa: N818
    """Raised if any caller attempts actual retention deletion."""


def _to_naive_ist(now_ist: datetime | None) -> datetime:
    if now_ist is None:
        return datetime.now(VENUE_TZ).replace(tzinfo=None)
    if now_ist.tzinfo is not None:
        return now_ist.astimezone(VENUE_TZ).replace(tzinfo=None)
    return now_ist


def _normalize_live_symbols(live_symbols: Sequence[str] | None) -> set[str]:
    out: set[str] = set()
    for raw in live_symbols or ():
        token = str(raw or "").strip().upper()
        if not token:
            continue
        with contextlib.suppress(ValueError):
            out.add(normalize_store_symbol(token))
    return out


def _read_conflict_marks(con: sqlite3.Connection) -> set[tuple[str, str]]:
    marks: set[tuple[str, str]] = set()
    try:
        rows = con.execute("SELECT symbol, candle_time FROM candle_conflict_marks").fetchall()
    except sqlite3.Error:
        return marks
    for sym, ts in rows:
        marks.add((str(sym).upper(), str(ts)))
    return marks


def _read_pending_revision_keys(con: sqlite3.Connection) -> set[tuple[str, str]]:
    keys: set[tuple[str, str]] = set()
    for sql in (
        "SELECT symbol, candle_time FROM candle_revisions WHERE revision > 1",
        "SELECT symbol, candle_time FROM candle_delta_events WHERE kind = 'revised'",
    ):
        try:
            for sym, ts in con.execute(sql).fetchall():
                keys.add((str(sym).upper(), str(ts)))
        except sqlite3.Error:
            continue
    return keys


def _table_exists(con: sqlite3.Connection, name: str) -> bool:
    row = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?",
        (str(name),),
    ).fetchone()
    return row is not None


def evaluate_retention_dry_run(
    buffer_dir_or_db: str | Path,
    *,
    live_symbols: Sequence[str] | None = None,
    now_ist: datetime | None = None,
    warmup_days: int = DEFAULT_WARMUP_DAYS,
    retention_days: int = DEFAULT_RETENTION_DAYS,
    max_samples: int = MAX_REPORT_SAMPLES,
) -> dict[str, Any]:
    """Read-only retention classification; never deletes or mutates any row."""
    candidate = Path(buffer_dir_or_db)
    db_path = candidate / "candle_buffer.db" if candidate.is_dir() else candidate
    now_dt = _to_naive_ist(now_ist)
    now_iso = now_dt.isoformat()
    today_stamp = f"{now_dt.date().isoformat()} 00:00:00"
    warmup_cutoff = (now_dt - timedelta(days=max(0, int(warmup_days)))).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    retention_cutoff = (now_dt - timedelta(days=max(0, int(retention_days)))).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    live_set = _normalize_live_symbols(live_symbols)
    sample_limit = max(1, int(max_samples))

    base_report: dict[str, Any] = {
        "kind": "vayren.candle_buffer_retention_dry_run",
        "version": 1,
        "dry_run": True,
        "deletion_enabled": False,
        "deletion_performed": False,
        "authorization_required": True,
        "evaluated_at": now_iso,
        "buffer_db": str(db_path),
        "live_symbols_count": len(live_set),
        "warmup_days": int(warmup_days),
        "retention_days": int(retention_days),
        "total_rows": 0,
        "protected_rows": 0,
        "eligible_rows": 0,
        "potential_eligible_if_separately_authorized_rows": 0,
        "acked_rows": 0,
        "unacked_rows": 0,
        "live_rows": 0,
        "legacy_rows": 0,
        "live_acked_rows": 0,
        "live_unacked_rows": 0,
        "legacy_acked_rows": 0,
        "legacy_unacked_rows": 0,
        "legacy_symbol_count": 0,
        "conflict_mark_count": 0,
        "pending_revision_count": 0,
        "existing_acked_protected_rows": 0,
        "protection_reason_counts": {},
        "potential_eligibility_reason_counts": {},
        "protected_samples": [],
        "potential_eligible_samples": [],
        "notes": [
            "DRY-RUN ONLY: no rows were deleted or modified.",
            "ACK alone is not deletion proof; every ACKed row is protected from this run.",
            "Existing ACKed records (108,029 production baseline) must not be deleted.",
            "Deletion requires separate explicit authorization; this module has no delete path.",
        ],
    }
    if not db_path.is_file():
        base_report["error"] = f"Buffer DB not found: {db_path}"
        return base_report

    con: sqlite3.Connection | None = None
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=15.0)
        if not _table_exists(con, "candle_buffer"):
            base_report["error"] = "candle_buffer table not present"
            return base_report
        conflict_marks = _read_conflict_marks(con)
        revision_keys = _read_pending_revision_keys(con)
        rows = con.execute(
            "SELECT symbol, candle_time, interval, open, high, low, close, volume, "
            "source, collected_at, ack_at, ack_token FROM candle_buffer"
        ).fetchall()
    except sqlite3.Error as exc:
        base_report["error"] = f"Retention dry-run read failed: {exc}"
        return base_report
    finally:
        if con is not None:
            with contextlib.suppress(Exception):
                con.close()

    protection_counts: Counter[str] = Counter()
    potential_counts: Counter[str] = Counter()
    protected_samples: list[dict[str, Any]] = []
    potential_samples: list[dict[str, Any]] = []
    legacy_symbols: set[str] = set()
    totals: Counter[str] = Counter()

    for (
        sym_raw,
        ts_raw,
        interval,
        _o,
        _h,
        _low,
        _c,
        _v,
        _source,
        collected_at,
        ack_at,
        _ack_token,
    ) in rows:
        sym = str(sym_raw or "").upper()
        ts = str(ts_raw or "")
        collected = str(collected_at or "")
        acked = ack_at is not None
        is_live = sym in live_set
        key = (sym, ts)
        reasons: list[str] = []
        if not acked:
            reasons.append("unverified_unacked")
        if is_live and (ts >= today_stamp or collected[:10] >= now_dt.date().isoformat()):
            reasons.append("current_session")
        if is_live and ts >= warmup_cutoff:
            reasons.append("warmup_history")
        if not is_live and not acked:
            reasons.append("legacy_unacked_backlog")
        if key in conflict_marks:
            reasons.append("conflict_or_unresolved")
        if key in revision_keys:
            reasons.append("pending_or_revised_candle")
        if acked and not reasons:
            # Existing ACKed rows are preserved; ACK alone is not deletion proof.
            reasons.append("existing_acked_no_deletion_authorization")

        totals["total_rows"] += 1
        if acked:
            totals["acked_rows"] += 1
        else:
            totals["unacked_rows"] += 1
        if is_live:
            totals["live_rows"] += 1
            totals["live_acked_rows" if acked else "live_unacked_rows"] += 1
        else:
            totals["legacy_rows"] += 1
            legacy_symbols.add(sym)
            totals["legacy_acked_rows" if acked else "legacy_unacked_rows"] += 1
        if acked:
            totals["existing_acked_protected_rows"] += 1

        if reasons:
            totals["protected_rows"] += 1
            for reason in reasons:
                protection_counts[reason] += 1
            if len(protected_samples) < sample_limit:
                protected_samples.append(
                    {
                        "symbol": sym,
                        "candle_time": ts,
                        "interval": str(interval or BASE_STORE_INTERVAL),
                        "acked": acked,
                        "live": is_live,
                        "reasons": reasons,
                    }
                )
        else:
            totals["eligible_rows"] += 1

        # Planning-only classification: what would qualify if separate
        # authorization existed, without counting current/warmup/recovery/conflict.
        potential_reasons: list[str] = []
        if not acked:
            potential_reasons.append("unacked")
        if is_live and (
            ts >= today_stamp or collected[:10] >= now_dt.date().isoformat() or ts >= warmup_cutoff
        ):
            potential_reasons.append("live_protected_window")
        if key in conflict_marks or key in revision_keys:
            potential_reasons.append("conflict_or_revision")
        if ts >= retention_cutoff:
            potential_reasons.append("inside_retention_window")
        if acked and not potential_reasons:
            totals["potential_eligible_if_separately_authorized_rows"] += 1
            for reason in ("acked_old_non_live_eligible_if_authorized",):
                potential_counts[reason] += 1
            if len(potential_samples) < sample_limit:
                potential_samples.append(
                    {
                        "symbol": sym,
                        "candle_time": ts,
                        "acked": True,
                        "live": is_live,
                    }
                )

    base_report.update(
        {
            "total_rows": int(totals["total_rows"]),
            "protected_rows": int(totals["protected_rows"]),
            "eligible_rows": int(totals["eligible_rows"]),
            "potential_eligible_if_separately_authorized_rows": int(
                totals["potential_eligible_if_separately_authorized_rows"]
            ),
            "acked_rows": int(totals["acked_rows"]),
            "unacked_rows": int(totals["unacked_rows"]),
            "live_rows": int(totals["live_rows"]),
            "legacy_rows": int(totals["legacy_rows"]),
            "live_acked_rows": int(totals["live_acked_rows"]),
            "live_unacked_rows": int(totals["live_unacked_rows"]),
            "legacy_acked_rows": int(totals["legacy_acked_rows"]),
            "legacy_unacked_rows": int(totals["legacy_unacked_rows"]),
            "legacy_symbol_count": len(legacy_symbols),
            "conflict_mark_count": len(conflict_marks),
            "pending_revision_count": len(revision_keys),
            "existing_acked_protected_rows": int(totals["existing_acked_protected_rows"]),
            "protection_reason_counts": dict(sorted(protection_counts.items())),
            "potential_eligibility_reason_counts": dict(sorted(potential_counts.items())),
            "protected_samples": protected_samples,
            "potential_eligible_samples": potential_samples,
        }
    )
    return base_report


def execute_retention_deletion(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
    """Explicitly disabled: separate authorization is required before any deletion."""
    raise RetentionDeletionDisabled(
        "Retention deletion is disabled (dry-run only); separate explicit "
        "authorization is required before deleting any EC2 buffer rows."
    )


def retention_report_json(report: Mapping[str, Any]) -> str:
    return json.dumps(dict(report), sort_keys=True, indent=2)


__all__ = [
    "DEFAULT_RETENTION_DAYS",
    "DEFAULT_WARMUP_DAYS",
    "RetentionDeletionDisabled",
    "evaluate_retention_dry_run",
    "execute_retention_deletion",
    "retention_report_json",
]
