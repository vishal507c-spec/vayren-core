"""Read-only migration readiness, version drift, and isolated dry-run audit tool.

Strictly read-only against any production directory or Task Scheduler state:
- Compares source tree git HEAD against optional legacy install clone SHA.
- Inspects Task Scheduler status via ``schtasks /Query`` when requested (read-only).
- Audits ``candle_buffer.db`` and local per-symbol SQLite DBs via ``mode=ro``.
- Validates authoritative LIVE universe union without falling back to all-NSE lists.
- Can run an isolated sandbox dry-run copy under a temporary workspace to prove
  pending ACKs, checkpoints, and DB integrity remain intact before production cutover.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

_SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from app.services.ec2_candle_buffer_service import EC2CandleBufferService  # noqa: E402
from app.services.live_universe_authority import resolve_live_universe  # noqa: E402


def read_git_head_sha(repo_dir: str | Path) -> str:
    """Resolve current HEAD SHA for a git working copy read-only."""
    path = Path(repo_dir)
    git_dir = path / ".git"
    if not git_dir.exists():
        return ""
    try:
        proc = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except Exception:
        return ""
    return ""


def query_scheduled_task_readonly(task_name: str = "VAYREN_CandleCollector_15m") -> dict[str, Any]:
    """Read-only check of whether a legacy Windows Task Scheduler task is registered."""
    if os.name != "nt":
        return {"platform": os.name, "present": False, "state": "NOT_APPLICABLE"}
    try:
        proc = subprocess.run(
            ["schtasks", "/Query", "/TN", task_name, "/FO", "LIST", "/V"],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
    except Exception as exc:
        return {"platform": "nt", "present": False, "state": "QUERY_ERROR", "error": str(exc)}
    if proc.returncode != 0:
        return {"platform": "nt", "present": False, "state": "NOT_FOUND"}
    status_line = ""
    for line in proc.stdout.splitlines():
        if line.strip().lower().startswith("status:"):
            status_line = line.split(":", 1)[-1].strip()
            break
    return {
        "platform": "nt",
        "present": True,
        "task_name": task_name,
        "state": status_line or "REGISTERED",
    }


def audit_candle_stores_readonly(data_dir: str | Path) -> dict[str, Any]:
    """Inspect ``candle_buffer.db`` and local symbol DBs strictly via SQLite mode=ro."""
    root = Path(data_dir)
    buf_db = root / "candle_buffer" / "candle_buffer.db"
    buffer_info: dict[str, Any] = {
        "exists": buf_db.is_file(),
        "total_rows": 0,
        "unacked_rows": 0,
        "ws_rows": 0,
        "rest_verified_rows": 0,
        "oldest_unacked": "",
        "latest_candle": "",
        "integrity": "MISSING" if not buf_db.is_file() else "UNKNOWN",
    }
    if buf_db.is_file():
        con = sqlite3.connect(f"file:{buf_db}?mode=ro", uri=True, timeout=5.0)
        try:
            row = con.execute(
                "SELECT COUNT(*), "
                "SUM(CASE WHEN ack_at IS NULL THEN 1 ELSE 0 END), "
                "SUM(CASE WHEN source = 'fyers_ws' THEN 1 ELSE 0 END), "
                "SUM(CASE WHEN source = 'fyers' THEN 1 ELSE 0 END), "
                "MIN(CASE WHEN ack_at IS NULL THEN candle_time END), "
                "MAX(candle_time) "
                "FROM candle_buffer"
            ).fetchone()
            quick = con.execute("PRAGMA quick_check").fetchone()
            buffer_info.update(
                {
                    "total_rows": int(row[0] or 0),
                    "unacked_rows": int(row[1] or 0),
                    "ws_rows": int(row[2] or 0),
                    "rest_verified_rows": int(row[3] or 0),
                    "oldest_unacked": str(row[4] or ""),
                    "latest_candle": str(row[5] or ""),
                    "integrity": str(quick[0] or "ok") if quick else "unknown",
                }
            )
        finally:
            con.close()

    universe = resolve_live_universe(root)
    invalid_422_file = root / "candle_buffer" / "invalid_symbols_422.json"
    invalid_422_count = 0
    if invalid_422_file.is_file():
        with contextlib.suppress(OSError, ValueError):
            raw = json.loads(invalid_422_file.read_text(encoding="utf-8"))
            syms = raw.get("symbols") if isinstance(raw, dict) else {}
            if isinstance(syms, dict):
                invalid_422_count = len(syms)

    db_files = sorted(p for p in root.glob("*.db") if p.is_file()) if root.is_dir() else []
    return {
        "data_dir": str(root),
        "live_universe": universe.to_dict(),
        "candle_buffer": buffer_info,
        "invalid_422_count": invalid_422_count,
        "local_symbol_db_count": len(db_files),
    }


def check_version_drift(
    source_repo: str | Path,
    *,
    legacy_clone: str | Path | None = None,
    ec2_running_sha: str = "",
) -> dict[str, Any]:
    """Compare source repo HEAD vs optional legacy install clone and EC2 running SHA."""
    source_sha = read_git_head_sha(source_repo)
    legacy_path = (
        Path(legacy_clone)
        if legacy_clone is not None
        else (Path.home() / ".vayren" / "app" / "vayren-core")
    )
    legacy_sha = read_git_head_sha(legacy_path) if legacy_path.is_dir() else ""
    drifted_clone = bool(source_sha and legacy_sha and source_sha != legacy_sha)
    drifted_ec2 = bool(
        source_sha and ec2_running_sha and not ec2_running_sha.startswith(source_sha[:7])
    )
    return {
        "source_repo": str(source_repo),
        "source_sha": source_sha,
        "legacy_clone_path": str(legacy_path),
        "legacy_clone_present": legacy_path.is_dir(),
        "legacy_clone_sha": legacy_sha,
        "legacy_clone_drift": drifted_clone,
        "ec2_running_sha": ec2_running_sha,
        "ec2_sha_drift": drifted_ec2,
    }


def run_isolated_migration_dryrun(
    *,
    universe_symbols: Sequence[str] = ("SBIN", "KEC"),
    sample_candles: Sequence[tuple[str, float, float, float, float, int]] = (),
) -> dict[str, Any]:
    """Verify full EC2 authority -> WS/REST buffer -> app sync migration in an isolated tmpdir.

    Touches ZERO production files, ZERO Task Scheduler entries, ZERO broker APIs.
    """
    from datetime import datetime

    from app.services.candle_sync_client_service import CandleCollectorSyncService

    with tempfile.TemporaryDirectory(prefix="vayren_mig_dryrun_") as tmp_str:
        tmp = Path(tmp_str)
        ec2_dir = tmp / "ec2_data"
        pc_dir = tmp / "pc_data"
        for root in (ec2_dir, pc_dir):
            (root / "live").mkdir(parents=True, exist_ok=True)
            uni_payload = {
                "kind": "vayren.strategy_universes",
                "version": 2,
                "universes": {
                    "obr-c1c4": {
                        "instruments": [f"NSE:{s}" for s in universe_symbols],
                        "symbols": [f"NSE:{s}" for s in universe_symbols],
                        "unresolved": [],
                        "updated_at": "2026-12-16T00:00:00+05:30",
                    }
                },
            }
            (root / "live" / "strategy_universes.json").write_text(
                json.dumps(uni_payload), encoding="utf-8"
            )

        rows_in = list(sample_candles) or [
            ("2026-12-15 09:15:00", 100.0, 102.0, 99.0, 101.0, 1000),
            ("2026-12-15 09:30:00", 101.0, 103.0, 100.0, 102.5, 1200),
        ]
        ec2_buf = EC2CandleBufferService(ec2_dir / "candle_buffer")
        auth_res = ec2_buf.sync_authoritative_universe(ec2_dir)
        rejected_overwrite = ec2_buf.set_subscription(["A_BROAD_LIST"], source="local-pc-collector")
        ws_total = 0
        for sym in auth_res.get("symbols", []):
            ing = ec2_buf.ingest_closed_15m_bars(
                sym, rows_in, now_ist=datetime(2026, 12, 16, 12, 0, 0)
            )
            ws_total += int(ing.get("inserted") or 0)

        class _SandboxClient:
            def status(self) -> dict[str, Any]:
                return {"ok": True, "status": ec2_buf.status()}

            def set_subscription(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
                raise AssertionError("desktop sync must not push local-pc-collector overwrites")

            def pull_candles(
                self,
                *,
                symbols: list[str] | None = None,
                since_by_symbol: dict[str, str] | None = None,
                limit: int = 1500,
            ) -> dict[str, Any]:
                return ec2_buf.pull_candles(
                    symbols=symbols, since_by_symbol=since_by_symbol, limit=limit
                )

            def ack_candles(
                self, items: list[tuple[str, str]], *, ack_token: str = ""
            ) -> dict[str, Any]:
                return ec2_buf.ack_candles(items, ack_token=ack_token)

        pc_sync = CandleCollectorSyncService(
            pc_dir, buffer_client=_SandboxClient(), backfill_lookback_days=2
        )
        sync_rep = pc_sync.sync_once(now_ist=datetime(2026, 12, 16, 12, 0, 0))
        ec2_after = ec2_buf.status(now_ist=datetime(2026, 12, 16, 12, 0, 0))

        return {
            "ok": bool(
                auth_res.get("subscription_ok")
                and rejected_overwrite.get("rejected")
                and int(sync_rep.get("acked_to_ec2") or 0) == ws_total
                and int(ec2_after.get("unacked_rows") or 0) == 0
            ),
            "authoritative_universe_state": auth_res.get("state"),
            "subscribed_count": len(auth_res.get("symbols") or []),
            "client_overwrite_rejected": bool(rejected_overwrite.get("rejected")),
            "ws_buffered_rows": ws_total,
            "local_written_rows": int(sync_rep.get("written_local") or 0),
            "acked_rows": int(sync_rep.get("acked_to_ec2") or 0),
            "remaining_unacked_ec2": int(ec2_after.get("unacked_rows") or 0),
        }


def build_migration_audit_report(
    *,
    source_repo: str | Path,
    data_dir: str | Path | None = None,
    legacy_clone: str | Path | None = None,
    ec2_running_sha: str = "",
    check_task: bool = False,
    dry_run_isolated: bool = False,
) -> dict[str, Any]:
    """Produce a consolidated read-only migration and drift report."""
    drift = check_version_drift(
        source_repo, legacy_clone=legacy_clone, ec2_running_sha=ec2_running_sha
    )
    out: dict[str, Any] = {
        "kind": "vayren.zero_laptop_migration_audit",
        "read_only": True,
        "version_drift": drift,
    }
    if check_task:
        out["scheduled_task"] = query_scheduled_task_readonly()
    if data_dir is not None:
        out["store_audit"] = audit_candle_stores_readonly(data_dir)
    if dry_run_isolated:
        out["isolated_dry_run"] = run_isolated_migration_dryrun()
    return out


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only drift & isolated dry-run verifier for zero-laptop architecture"
    )
    parser.add_argument("--source-repo", default=".")
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--legacy-clone", default=None)
    parser.add_argument("--ec2-sha", default="")
    parser.add_argument("--check-task", action="store_true")
    parser.add_argument("--dry-run-isolated", action="store_true")
    args = parser.parse_args(list(argv) if argv is not None else None)
    rep = build_migration_audit_report(
        source_repo=args.source_repo,
        data_dir=args.data_dir,
        legacy_clone=args.legacy_clone,
        ec2_running_sha=args.ec2_sha,
        check_task=args.check_task,
        dry_run_isolated=args.dry_run_isolated,
    )
    print(json.dumps(rep, indent=2))
    return 0


__all__ = [
    "audit_candle_stores_readonly",
    "build_migration_audit_report",
    "check_version_drift",
    "main",
    "query_scheduled_task_readonly",
    "read_git_head_sha",
    "run_isolated_migration_dryrun",
]

if __name__ == "__main__":
    sys.exit(main())
