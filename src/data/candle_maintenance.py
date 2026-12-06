"""Candle-store maintenance: consistent backup and excluded-session purge.

One operation applied in place to the per-symbol SQLite stores:

1. a WAL-safe consistent backup of every DB (SQLite backup API - a raw copy
   of a database with an active WAL is NOT a backup),
2. a transactional delete of exactly the excluded session rows
   ``[day 00:00:00, next day 00:00:00)`` in the stored wall-clock text,
3. metadata repair: chunk checkpoints / progress rows that reference the
   removed period are retired (listing boundaries and unrelated history stay),
4. an idempotent report: a second run deletes nothing.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from data.candle_policy import EXCLUDED_SESSIONS, exclusion_bounds


@dataclass
class PurgeReport:
    """What one purge run actually did, per database."""

    backup_dir: str = ""
    backed_up: dict[str, int] = field(default_factory=dict)
    deleted: dict[str, int] = field(default_factory=dict)
    metadata_repaired: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)

    @property
    def total_deleted(self) -> int:
        return sum(self.deleted.values())


def _db_paths(data_dir: Path) -> list[Path]:
    return sorted(p for p in data_dir.glob("*.db") if p.is_file())


def _affected_paths(data_dir: Path) -> list[Path]:
    """DBs that actually contain an excluded session row (read-only probe)."""
    affected: list[Path] = []
    for path in _db_paths(data_dir):
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
        try:
            found = False
            for day in sorted(EXCLUDED_SESSIONS):
                bounds = exclusion_bounds(day)
                if bounds is None:
                    continue
                if conn.execute(
                    "SELECT 1 FROM ohlcv WHERE candle_time >= ? AND candle_time < ? LIMIT 1",
                    bounds,
                ).fetchone():
                    found = True
                    break
        except sqlite3.Error:
            found = False
        finally:
            conn.close()
        if found:
            affected.append(path)
    return affected


def backup_databases(
    data_dir: str | Path,
    backup_dir: str | Path,
    *,
    paths: list[Path] | None = None,
) -> PurgeReport:
    """Consistent WAL-aware backups, each verified (integrity + row count)."""
    report = PurgeReport(backup_dir=str(backup_dir))
    target = Path(backup_dir)
    target.mkdir(parents=True, exist_ok=True)
    for path in paths if paths is not None else _db_paths(Path(data_dir)):
        dst_path = target / path.name
        src = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
        try:
            source_rows = src.execute("SELECT COUNT(*) FROM ohlcv").fetchone()[0]
            dst = sqlite3.connect(str(dst_path))
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
        check = sqlite3.connect(f"file:{dst_path}?mode=ro", uri=True)
        try:
            integrity = str(check.execute("PRAGMA integrity_check").fetchone()[0])
            copied_rows = check.execute("SELECT COUNT(*) FROM ohlcv").fetchone()[0]
        finally:
            check.close()
        if integrity == "ok" and int(copied_rows) == int(source_rows):
            report.backed_up[path.name] = int(copied_rows)
        else:
            report.skipped.append(
                f"{path.name}: backup verify failed (integrity={integrity}, "
                f"rows {copied_rows}/{source_rows})"
            )
    return report


def _repair_metadata(conn: sqlite3.Connection) -> list[str]:
    """Retire metadata that claims the removed period still exists."""
    repaired: list[str] = []
    stamps = [day.isoformat() for day in sorted(EXCLUDED_SESSIONS)]
    for stamp in stamps:
        try:
            rows = list(
                conn.execute(
                    "SELECT boundary_type, boundary_date FROM history_boundaries "
                    "WHERE boundary_type LIKE 'CHECKPOINT_%' AND boundary_date LIKE ?",
                    (f"%{stamp}%",),
                )
            )
        except sqlite3.Error:
            rows = []
        for boundary_type, boundary_date in rows:
            conn.execute(
                "DELETE FROM history_boundaries WHERE boundary_type = ?",
                (boundary_type,),
            )
            repaired.append(f"history_boundaries {boundary_type}={boundary_date}")
        try:
            columns = [row[1] for row in conn.execute("PRAGMA table_info(chunk_progress)")]
        except sqlite3.Error:
            columns = []
        if {"from_ts", "to_ts"}.issubset(columns):
            removed = conn.execute(
                "DELETE FROM chunk_progress WHERE from_ts <= ? AND to_ts >= ?",
                (f"{stamp} 23:59:59", f"{stamp} 00:00:00"),
            ).rowcount
            if removed:
                repaired.append(f"chunk_progress rows={removed} for {stamp}")
        try:
            revisions = conn.execute(
                "DELETE FROM price_revisions WHERE candle_time >= ? AND candle_time < ?",
                (f"{stamp} 00:00:00", f"{stamp} 23:59:59"),
            ).rowcount
            if revisions:
                repaired.append(f"price_revisions rows={revisions} for {stamp}")
        except sqlite3.Error:
            pass
    return repaired


def purge_excluded_sessions(
    data_dir: str | Path,
    backup_dir: str | Path | None = None,
) -> PurgeReport:
    """Delete exactly the excluded sessions; safe to run twice."""
    data = Path(data_dir)
    affected = _affected_paths(data)
    if backup_dir is not None:
        report = backup_databases(data, backup_dir, paths=affected)
    else:
        report = PurgeReport()
    for path in affected:
        if report.backup_dir and path.name not in report.backed_up:
            # Never delete from a DB whose backup was not verified.
            report.skipped.append(f"{path.name}: no verified backup, deletion skipped")
            continue
        conn = sqlite3.connect(str(path), timeout=30)
        try:
            with conn:
                deleted = 0
                for day in sorted(EXCLUDED_SESSIONS):
                    bounds = exclusion_bounds(day)
                    if bounds is None:
                        continue
                    deleted += conn.execute(
                        "DELETE FROM ohlcv WHERE candle_time >= ? AND candle_time < ?",
                        bounds,
                    ).rowcount
                if deleted:
                    report.deleted[path.name] = deleted
                report.metadata_repaired.extend(
                    f"{path.name}: {item}" for item in _repair_metadata(conn)
                )
        finally:
            conn.close()
    return report


def count_excluded_rows(data_dir: str | Path) -> dict[str, int]:
    """Per-DB remaining rows for every excluded session (post-cleanup proof)."""
    remaining: dict[str, int] = {}
    for path in _db_paths(Path(data_dir)):
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
        try:
            count = 0
            for day in sorted(EXCLUDED_SESSIONS):
                bounds = exclusion_bounds(day)
                if bounds is None:
                    continue
                count += conn.execute(
                    "SELECT COUNT(*) FROM ohlcv WHERE candle_time >= ? AND candle_time < ?",
                    bounds,
                ).fetchone()[0]
        finally:
            conn.close()
        if count:
            remaining[path.name] = int(count)
    return remaining


__all__ = [
    "PurgeReport",
    "backup_databases",
    "count_excluded_rows",
    "purge_excluded_sessions",
]
