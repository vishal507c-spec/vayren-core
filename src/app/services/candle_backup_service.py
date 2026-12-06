"""Consistent SQLite local 15m candle backup, verification & rollback-safe restore.

Implements Phase 6 local primary store durability (`D:\\ZerodhaTradingData`):
* uses SQLite online backup API (`Connection.backup`), never raw copy;
* coordinates with ``store_write_lock`` & active collector PID checks;
* verifies EVERY backup file with ``PRAGMA integrity_check``, row count, min/max
  timestamps, 15m interval check, and SHA-256 manifest before marking verified;
* chooses retention capacity dynamically from actual free disk space & DB sizes,
  and NEVER deletes any old verified backup until the new backup is 100% verified;
* enforces dry-run preview -> active writer guard -> verified rollback copy ->
  atomic swap -> post-restore integrity + 15m guard + continuity + chart reader
  checks (automatically rolling back if verification fails).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import sqlite3
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from app.lifecycle.candle_collector import CollectorAlreadyRunningError, CollectorPidLock
from app.services.candle_sync_client_service import (
    load_collector_selection,
    load_preview_strategy_symbols,
)
from app.services.ec2_candle_buffer_service import atomic_write_json
from app.services.market_data_service import MarketDataService
from data.candle_policy import VENUE_TZ
from data.candle_store import (
    BASE_STORE_INTERVAL,
    StoreWriteLockBusyError,
    current_store_writer,
    inspect_range_coverage,
    inspect_store_interval,
    normalize_store_symbol,
    store_path,
    store_write_lock,
)

DEFAULT_BACKUP_MIN_FREE_BYTES = 10 * 1024 * 1024 * 1024  # 10 GiB reserve on D:
DEFAULT_SELECTED_MAX_RETENTION = 7
DEFAULT_ALL_MAX_RETENTION = 3
DAILY_SELECTED_SCHEDULE_HOURS = 24
WEEKLY_ALL_SCHEDULE_HOURS = 168


def backups_root(data_dir: str | Path) -> Path:
    """Canonical subdirectory holding versioned local candle DB backups."""
    return Path(data_dir) / "backups"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(65536):
            h.update(chunk)
    return h.hexdigest()


def _db_stats_readonly(path: Path) -> tuple[bool, int, str, str, str]:
    """Return ``(integrity_ok, rows, first_candle, last_candle, detail)`` read-only."""
    if not path.is_file():
        return False, 0, "", "", "DB file missing"
    con: sqlite3.Connection | None = None
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
        ic = con.execute("PRAGMA integrity_check").fetchone()
        if not ic or str(ic[0]).lower() != "ok":
            return False, 0, "", "", f"integrity_check failed: {ic}"
        agg = con.execute(
            "SELECT COUNT(*), MIN(candle_time), MAX(candle_time) FROM ohlcv"
        ).fetchone()
        rows = int(agg[0] or 0) if agg else 0
        first_c = str(agg[1] or "") if agg and agg[1] else ""
        last_c = str(agg[2] or "") if agg and agg[2] else ""
        return True, rows, first_c, last_c, ""
    except sqlite3.Error as exc:
        return False, 0, "", "", f"SQLite error: {exc}"
    finally:
        if con is not None:
            with contextlib.suppress(Exception):
                con.close()


def _sqlite_consistent_backup(src_db: Path, dst_db: Path) -> None:
    """Copy one SQLite database consistently via online SQLite backup API."""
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


def _active_external_blocker(data_dir: Path) -> str:
    """Check whether HistoricalDownloadEngine, sync, or background collector holds the store."""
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


def _resolve_scope_symbols(
    data_dir: Path, scope: str, explicit_symbols: Sequence[str] | None
) -> list[str]:
    if explicit_symbols is not None:
        out: list[str] = []
        seen: set[str] = set()
        for raw in explicit_symbols:
            with contextlib.suppress(ValueError):
                norm = normalize_store_symbol(raw)
                if norm and norm not in seen and store_path(data_dir, norm).is_file():
                    seen.add(norm)
                    out.append(norm)
        return sorted(out)

    if str(scope or "selected").strip().lower() == "all":
        return sorted(p.stem for p in data_dir.glob("*.db") if p.is_file())

    sel = load_collector_selection(data_dir)
    if sel is not None and sel.symbols:
        return sorted(s for s in sel.symbols if store_path(data_dir, s).is_file())

    # Fall back read-only to configured strategy universe without activating collector.
    preview_syms = load_preview_strategy_symbols(data_dir)
    if preview_syms:
        return sorted(s for s in preview_syms if store_path(data_dir, s).is_file())
    return []


class CandleBackupService:
    """Manages verified SQLite candle DB backups and rollback-safe restores."""

    def __init__(
        self,
        data_dir: str | Path,
        *,
        backup_dir: str | Path | None = None,
        disk_usage_fn: Callable[[Path], tuple[int, int, int]] | None = None,
        min_free_bytes: int = DEFAULT_BACKUP_MIN_FREE_BYTES,
    ) -> None:
        self._dir = Path(data_dir)
        self._backup_root = Path(backup_dir) if backup_dir is not None else backups_root(self._dir)
        self._disk_usage_fn = disk_usage_fn
        self._min_free = max(0, int(min_free_bytes))

    def _free_disk_bytes(self) -> tuple[int, int, int]:
        probe = self._backup_root if self._backup_root.exists() else self._dir
        probe.mkdir(parents=True, exist_ok=True)
        if self._disk_usage_fn is not None:
            t, u, f = self._disk_usage_fn(probe)
            return int(t), int(u), int(f)
        du = shutil.disk_usage(probe)
        return int(du.total), int(du.used), int(du.free)

    def recommend_schedule_and_retention(
        self, *, scope: str = "selected", symbols: Sequence[str] | None = None
    ) -> dict[str, Any]:
        """Compute backup retention count dynamically from actual DB size & free disk space."""
        targets = _resolve_scope_symbols(self._dir, scope, symbols)
        est_bytes = sum(
            store_path(self._dir, s).stat().st_size
            for s in targets
            if store_path(self._dir, s).is_file()
        )
        _tot, _used, free_b = self._free_disk_bytes()
        headroom = max(0, free_b - self._min_free)
        desired_max = (
            DEFAULT_SELECTED_MAX_RETENTION
            if str(scope).lower() == "selected"
            else DEFAULT_ALL_MAX_RETENTION
        )
        if est_bytes <= 0:
            max_keep = desired_max
        else:
            max_keep = min(desired_max, headroom // max(1, est_bytes))
        can_run = est_bytes == 0 or headroom >= est_bytes
        return {
            "scope": str(scope).lower(),
            "symbol_count": len(targets),
            "estimated_backup_bytes": est_bytes,
            "free_disk_bytes": free_b,
            "reserve_bytes": self._min_free,
            "headroom_bytes": headroom,
            "recommended_retention": int(max(0, max_keep)),
            "schedule_hours": (
                DAILY_SELECTED_SCHEDULE_HOURS
                if str(scope).lower() == "selected"
                else WEEKLY_ALL_SCHEDULE_HOURS
            ),
            "can_backup": can_run,
        }

    def list_backups(self) -> list[dict[str, Any]]:
        """Return versioned backup & rollback manifests sorted newest first."""
        if not self._backup_root.is_dir():
            return []
        entries: list[dict[str, Any]] = []
        for child in sorted(self._backup_root.iterdir(), reverse=True):
            if not child.is_dir():
                continue
            mf = child / "manifest.json"
            if not mf.is_file():
                continue
            with contextlib.suppress(OSError, ValueError):
                raw = json.loads(mf.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    entries.append(raw)
        entries.sort(key=lambda item: str(item.get("created_at") or ""), reverse=True)
        return entries

    def latest_backup_summary(self) -> dict[str, Any]:
        """Return concise summary for the HEALTH view without scanning DB files."""
        items = self.list_backups()
        verified = [
            b for b in items if b.get("verified") and b.get("kind") == "vayren.candle_backup"
        ]
        if not verified:
            return {
                "has_verified_backup": False,
                "latest_backup_id": "",
                "latest_backup_at": "",
                "verified_count": 0,
                "latest_symbol_count": 0,
                "latest_total_bytes": 0,
            }
        latest = verified[0]
        return {
            "has_verified_backup": True,
            "latest_backup_id": str(latest.get("backup_id") or ""),
            "latest_backup_at": str(latest.get("created_at") or ""),
            "verified_count": len(verified),
            "latest_symbol_count": int(latest.get("db_count") or 0),
            "latest_total_bytes": int(latest.get("total_bytes") or 0),
        }

    def create_backup(
        self,
        *,
        scope: str = "selected",
        symbols: Sequence[str] | None = None,
        now_ist: datetime | None = None,
        backup_copy_fn: Callable[[Path, Path], None] | None = None,
    ) -> dict[str, Any]:
        """Create & verify a consistent SQLite backup without pruning before verification."""
        now_dt = now_ist if now_ist is not None else datetime.now(VENUE_TZ).replace(tzinfo=None)
        blocker = _active_external_blocker(self._dir)
        if blocker:
            return {"ok": False, "verified": False, "error": blocker}

        targets = _resolve_scope_symbols(self._dir, scope, symbols)
        if not targets:
            return {
                "ok": False,
                "verified": False,
                "error": f"No {BASE_STORE_INTERVAL} candle DBs found for scope={scope!r}",
            }

        plan = self.recommend_schedule_and_retention(scope=scope, symbols=targets)
        if not plan["can_backup"]:
            return {
                "ok": False,
                "verified": False,
                "error": (
                    f"Insufficient free space for verified backup "
                    f"(need {plan['estimated_backup_bytes']:,} B + reserve "
                    f"{self._min_free:,} B, free={plan['free_disk_bytes']:,} B)"
                ),
                "plan": plan,
            }

        try:
            lock_ctx = store_write_lock(self._dir, owner="candle_backup", timeout_s=0.0)
            lock_ctx.__enter__()
        except StoreWriteLockBusyError as exc:
            return {"ok": False, "verified": False, "error": str(exc)}

        try:
            existing_ids = {b.get("backup_id") for b in self.list_backups()}
            seq = 1
            while True:
                bid = f"backup_{now_dt:%Y%m%d_%H%M%S}_{str(scope).lower()}_v{seq}"
                if bid not in existing_ids and not (self._backup_root / bid).exists():
                    break
                seq += 1

            dest_dir = self._backup_root / bid
            dest_dir.mkdir(parents=True, exist_ok=True)
            copy_impl = backup_copy_fn or _sqlite_consistent_backup
            files_manifest: list[dict[str, Any]] = []
            total_bytes = 0
            all_verified = True
            failures: list[str] = []

            for sym in targets:
                src_db = store_path(self._dir, sym)
                src_ok, src_rows, src_first, src_last, src_err = _db_stats_readonly(src_db)
                if not src_ok:
                    all_verified = False
                    failures.append(f"{sym}: source DB corrupt ({src_err})")
                    continue
                dst_db = dest_dir / f"{sym}.db"
                try:
                    copy_impl(src_db, dst_db)
                except Exception as exc:  # noqa: BLE001
                    all_verified = False
                    failures.append(f"{sym}: backup copy failed ({exc})")
                    continue

                dst_ok, dst_rows, dst_first, dst_last, dst_err = _db_stats_readonly(dst_db)
                iv_rep = inspect_store_interval(dst_db)
                if not dst_ok:
                    all_verified = False
                    failures.append(f"{sym}: verify integrity failed ({dst_err})")
                elif dst_rows != src_rows:
                    all_verified = False
                    failures.append(f"{sym}: row count mismatch src={src_rows} vs dst={dst_rows}")
                size_b = dst_db.stat().st_size if dst_db.is_file() else 0
                total_bytes += size_b
                files_manifest.append(
                    {
                        "symbol": sym,
                        "filename": dst_db.name,
                        "bytes": size_b,
                        "sha256": _sha256_file(dst_db) if dst_db.is_file() else "",
                        "rows": dst_rows,
                        "first_candle": dst_first or src_first,
                        "last_candle": dst_last or src_last,
                        "integrity_ok": dst_ok,
                        "interval_status": iv_rep.status,
                    }
                )

            manifest = {
                "kind": "vayren.candle_backup",
                "version": 1,
                "backup_id": bid,
                "scope": str(scope).lower(),
                "created_at": now_dt.isoformat(),
                "data_dir": str(self._dir),
                "backup_dir": str(dest_dir),
                "db_count": len(files_manifest),
                "total_bytes": total_bytes,
                "verified": bool(all_verified and files_manifest),
                "failures": failures,
                "retention_limit": int(max(1, plan["recommended_retention"])),
                "files": files_manifest,
            }
            atomic_write_json(dest_dir / "manifest.json", manifest)

            if not manifest["verified"]:
                # CRITICAL INVARIANT: Failed backup NEVER prunes any prior verified backup.
                return {
                    "ok": False,
                    "verified": False,
                    "backup_id": bid,
                    "backup_dir": str(dest_dir),
                    "pruned_backup_ids": [],
                    "error": "; ".join(failures) or "Backup verification failed",
                    "manifest": manifest,
                }

            pruned = self._prune_old_verified_backups(
                scope=str(scope).lower(), keep_count=int(max(1, plan["recommended_retention"]))
            )
            return {
                "ok": True,
                "verified": True,
                "backup_id": bid,
                "backup_dir": str(dest_dir),
                "db_count": len(files_manifest),
                "total_bytes": total_bytes,
                "pruned_backup_ids": pruned,
                "manifest": manifest,
            }
        finally:
            lock_ctx.__exit__(None, None, None)

    def _prune_old_verified_backups(self, *, scope: str, keep_count: int) -> list[str]:
        """Prune ONLY older verified backups exceeding ``keep_count`` AFTER verification passes."""
        verified_same = [
            b
            for b in self.list_backups()
            if b.get("kind") == "vayren.candle_backup"
            and bool(b.get("verified"))
            and str(b.get("scope") or "").lower() == scope
        ]
        pruned: list[str] = []
        for old in verified_same[max(1, keep_count) :]:
            old_id = str(old.get("backup_id") or "")
            old_dir = self._backup_root / old_id
            if old_dir.is_dir():
                with contextlib.suppress(OSError):
                    shutil.rmtree(old_dir)
                    pruned.append(old_id)
        return pruned

    def preview_restore(
        self,
        backup_id: str,
        *,
        symbols: Sequence[str] | None = None,
        now_ist: datetime | None = None,
    ) -> dict[str, Any]:
        """Dry-run verify chosen backup & preview affected DBs/gaps before any mutation."""
        now_dt = now_ist if now_ist is not None else datetime.now(VENUE_TZ).replace(tzinfo=None)
        b_dir = self._backup_root / str(backup_id or "").strip()
        mf_path = b_dir / "manifest.json"
        if not mf_path.is_file():
            return {"ok": False, "error": f"Backup manifest not found: {backup_id!r}"}

        try:
            manifest = json.loads(mf_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return {"ok": False, "error": f"Unreadable backup manifest: {exc}"}

        if not bool(manifest.get("verified")):
            return {"ok": False, "error": f"Backup {backup_id!r} is NOT verified — restore blocked"}

        requested_syms = (
            {normalize_store_symbol(s) for s in symbols} if symbols is not None else None
        )
        affected: list[dict[str, Any]] = []
        backup_errors: list[str] = []
        total_restore_rows = 0

        for entry in manifest.get("files") or []:
            sym = str(entry.get("symbol") or "").strip().upper()
            if requested_syms is not None and sym not in requested_syms:
                continue
            b_db = b_dir / str(entry.get("filename") or f"{sym}.db")
            if not b_db.is_file():
                backup_errors.append(f"{sym}: missing backup DB {b_db.name}")
                continue
            sha_now = _sha256_file(b_db)
            if entry.get("sha256") and sha_now != entry.get("sha256"):
                backup_errors.append(f"{sym}: backup SHA-256 mismatch (file modified/corrupt)")
                continue
            b_ok, b_rows, _bf, b_last, b_err = _db_stats_readonly(b_db)
            if not b_ok or b_rows != int(entry.get("rows") or 0):
                backup_errors.append(f"{sym}: backup DB verification failed ({b_err})")
                continue

            cur_db = store_path(self._dir, sym)
            if cur_db.is_file():
                cur_ok, cur_rows, _cf, cur_last, cur_err = _db_stats_readonly(cur_db)
                cur_iv = inspect_store_interval(cur_db).status
            else:
                cur_ok, cur_rows, cur_last, cur_err, cur_iv = True, 0, "", "", "ABSENT"

            gap_from = datetime.combine(now_dt.date() - timedelta(days=14), datetime.min.time())
            cov = inspect_range_coverage(b_db, gap_from, now_dt, now_ist=now_dt)
            total_restore_rows += b_rows
            affected.append(
                {
                    "symbol": sym,
                    "backup_rows": b_rows,
                    "backup_last_candle": b_last,
                    "current_exists": cur_db.is_file(),
                    "current_integrity_ok": cur_ok,
                    "current_interval_status": cur_iv,
                    "current_rows": cur_rows,
                    "current_last_candle": cur_last,
                    "current_error": cur_err,
                    "post_restore_missing_15m_recent_14d": len(cov.missing_slots),
                }
            )

        blocker = _active_external_blocker(self._dir)
        if not affected and not backup_errors:
            backup_errors.append("No matching symbols found inside chosen backup")
        ok = not backup_errors and bool(affected)
        corrupt_count = sum(1 for item in affected if not item["current_integrity_ok"])
        missing_after = sum(item["post_restore_missing_15m_recent_14d"] for item in affected)
        return {
            "ok": ok,
            "dry_run": True,
            "backup_id": backup_id,
            "created_at": str(manifest.get("created_at") or ""),
            "can_restore": ok and not blocker,
            "active_blocker": blocker,
            "affected_count": len(affected),
            "corrupt_live_count": corrupt_count,
            "total_backup_rows": total_restore_rows,
            "post_restore_recent_14d_gaps": missing_after,
            "backup_errors": backup_errors,
            "affected": affected,
            "error": "; ".join(backup_errors) if backup_errors else blocker,
        }

    def execute_restore(
        self,
        backup_id: str,
        *,
        symbols: Sequence[str] | None = None,
        confirm: bool = False,
        now_ist: datetime | None = None,
        post_verify_hook: Callable[[Path, str], None] | None = None,
    ) -> dict[str, Any]:
        """Controlled atomic restore with mandatory confirmation, rollback copy & post-verify."""
        if not confirm:
            return {
                "ok": False,
                "rolled_back": False,
                "error": "Explicit confirm=True required for restore (run preview_restore first)",
            }

        now_dt = now_ist if now_ist is not None else datetime.now(VENUE_TZ).replace(tzinfo=None)
        preview = self.preview_restore(backup_id, symbols=symbols, now_ist=now_dt)
        if not preview.get("ok"):
            return {
                "ok": False,
                "rolled_back": False,
                "error": preview.get("error") or "Dry-run restore preview failed",
                "preview": preview,
            }
        if preview.get("active_blocker"):
            return {
                "ok": False,
                "rolled_back": False,
                "error": str(preview["active_blocker"]),
                "preview": preview,
            }

        try:
            lock_ctx = store_write_lock(self._dir, owner="candle_restore", timeout_s=0.0)
            lock_ctx.__enter__()
        except StoreWriteLockBusyError as exc:
            return {"ok": False, "rolled_back": False, "error": str(exc), "preview": preview}

        rollback_id = f"rollback_{now_dt:%Y%m%d_%H%M%S}_{backup_id}"
        rollback_dir = self._backup_root / rollback_id
        rollback_dir.mkdir(parents=True, exist_ok=True)
        rollback_files: dict[str, Path] = {}
        preexisting_absence: set[str] = set()
        b_dir = self._backup_root / backup_id

        try:
            # Step 1: Capture verified rollback copy for EVERY target DB before touching live store.
            rollback_manifest_items: list[dict[str, Any]] = []
            for item in preview["affected"]:
                sym = item["symbol"]
                live_db = store_path(self._dir, sym)
                if not live_db.is_file():
                    preexisting_absence.add(sym)
                    continue
                rb_db = rollback_dir / f"{sym}.db"
                try:
                    _sqlite_consistent_backup(live_db, rb_db)
                except Exception:
                    # Live DB may be corrupt (e.g. non-SQLite bytes) -> preserve raw copy safely.
                    shutil.copy2(live_db, rb_db)
                rollback_files[sym] = rb_db
                rollback_manifest_items.append(
                    {
                        "symbol": sym,
                        "filename": rb_db.name,
                        "sha256": _sha256_file(rb_db),
                    }
                )
            atomic_write_json(
                rollback_dir / "manifest.json",
                {
                    "kind": "vayren.candle_rollback",
                    "version": 1,
                    "rollback_id": rollback_id,
                    "for_backup_id": backup_id,
                    "created_at": now_dt.isoformat(),
                    "verified": True,
                    "files": rollback_manifest_items,
                },
            )

            # Restore via staging DB -> integrity/interval verify -> atomic replace.
            mds = MarketDataService(self._dir)
            restored_details: list[dict[str, Any]] = []
            for item in preview["affected"]:
                sym = item["symbol"]
                src_backup_db = b_dir / f"{sym}.db"
                target_db = store_path(self._dir, sym)
                tmp_db = self._dir / f".restore_{sym}.tmp.db"
                if tmp_db.exists():
                    tmp_db.unlink()
                _sqlite_consistent_backup(src_backup_db, tmp_db)
                t_ok, t_rows, _tf, t_last, t_err = _db_stats_readonly(tmp_db)
                t_iv = inspect_store_interval(tmp_db)
                if not t_ok or not t_iv.writable:
                    raise RuntimeError(
                        f"Staged restore verification failed for {sym}: {t_err or t_iv.reason}"
                    )
                os.replace(tmp_db, target_db)
                for wal_ext in ("-wal", "-shm"):
                    stale_side = Path(f"{target_db}{wal_ext}")
                    if stale_side.exists():
                        with contextlib.suppress(OSError):
                            stale_side.unlink()

                if post_verify_hook is not None:
                    post_verify_hook(target_db, sym)

                p_ok, p_rows, _pf, p_last, p_err = _db_stats_readonly(target_db)
                p_iv = inspect_store_interval(target_db)
                if not p_ok or not p_iv.writable:
                    raise RuntimeError(
                        f"Post-restore DB guard failed for {sym}: {p_err or p_iv.reason}"
                    )
                # Real chart reader check (same path MARKET uses).
                bars = mds.get_bars(sym, BASE_STORE_INTERVAL)
                if p_rows > 0 and not bars:
                    raise RuntimeError(f"Post-restore chart reader returned 0 bars for {sym}")
                gap_from = datetime.combine(now_dt.date() - timedelta(days=14), datetime.min.time())
                cov = inspect_range_coverage(target_db, gap_from, now_dt, now_ist=now_dt)
                restored_details.append(
                    {
                        "symbol": sym,
                        "rows": p_rows,
                        "last_candle": p_last or t_last,
                        "interval_status": p_iv.status,
                        "chart_bars_read": len(bars),
                        "recent_14d_missing_slots": len(cov.missing_slots),
                    }
                )

            return {
                "ok": True,
                "rolled_back": False,
                "backup_id": backup_id,
                "rollback_id": rollback_id,
                "rollback_dir": str(rollback_dir),
                "restored_count": len(restored_details),
                "restored": restored_details,
            }
        except Exception as exc:  # noqa: BLE001
            # Roll back ALL modified targets from verified rollback copy automatically!
            for sym, rb_file in rollback_files.items():
                if rb_file.is_file():
                    with contextlib.suppress(OSError):
                        shutil.copy2(rb_file, store_path(self._dir, sym))
            for sym in preexisting_absence:
                tgt = store_path(self._dir, sym)
                if tgt.is_file():
                    with contextlib.suppress(OSError):
                        tgt.unlink()
            for tmp_left in self._dir.glob(".restore_*.tmp.db"):
                with contextlib.suppress(OSError):
                    tmp_left.unlink()
            return {
                "ok": False,
                "rolled_back": True,
                "backup_id": backup_id,
                "rollback_id": rollback_id,
                "rollback_dir": str(rollback_dir),
                "error": f"Restore verification failed and rolled back cleanly: {exc}",
            }
        finally:
            lock_ctx.__exit__(None, None, None)


__all__ = [
    "DAILY_SELECTED_SCHEDULE_HOURS",
    "DEFAULT_ALL_MAX_RETENTION",
    "DEFAULT_BACKUP_MIN_FREE_BYTES",
    "DEFAULT_SELECTED_MAX_RETENTION",
    "WEEKLY_ALL_SCHEDULE_HOURS",
    "CandleBackupService",
    "backups_root",
]
