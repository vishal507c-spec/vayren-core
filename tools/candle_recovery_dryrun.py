"""Read-only candle recovery dry-run planner (no writes anywhere).

Reports, for every symbol present in the EC2 buffer and/or the local PC
stores: buffered rows (acked/unacked), local stamps, the exact missing
15m slots over the recent window, OHLCV conflicts between buffer and PC,
and the planned recovery operations (buffer pull+ACK eligible rows,
FYERS backfill slots). All databases are opened ``mode=ro``; the only
optional output is a JSON report file when ``--json-out`` is given.

Recovery execution itself is the normal verified sync path
(pull -> validate -> write -> read-back verify -> ACK) and is NOT run by
this tool. Rollback of a future recovery run = stop the sync: unacked
rows stay in the EC2 buffer untouched (nothing is ever deleted before a
verified ACK), and local rows written earlier are idempotent
(INSERT OR IGNORE by primary key) so a re-run converges safely.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from data.candle_policy import VENUE_TZ  # noqa: E402
from data.candle_store import expected_closed_15m_slots_for_day  # noqa: E402


def _connect_ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10.0)


def _stamps(
    db_path: Path, table: str = "ohlcv"
) -> dict[str, tuple[float, float, float, float, int]]:
    out: dict[str, tuple[float, float, float, float, int]] = {}
    if not db_path.is_file():
        return out
    con = _connect_ro(db_path)
    try:
        for ts, o, h, low, c, v in con.execute(
            f"SELECT candle_time, open, high, low, close, volume FROM {table}"  # noqa: S608 - fixed table names only
        ):
            out[str(ts)] = (float(o), float(h), float(low), float(c), int(v))
    finally:
        con.close()
    return out


def build_plan(
    *,
    buffer_db: Path,
    pc_data_dir: Path,
    ec2_data_dir: Path | None = None,
    lookback_days: int = 3,
    today: date | None = None,
) -> dict[str, Any]:
    today = today or datetime.now(VENUE_TZ).date()
    days = [today - timedelta(days=i) for i in range(max(1, lookback_days) - 1, -1, -1)]

    buffer_rows: dict[str, dict[str, Any]] = {}
    buffer_total = 0
    buffer_unacked = 0
    invalid_buffer_rows = 0
    if buffer_db.is_file():
        con = _connect_ro(buffer_db)
        try:
            buffer_total = int(con.execute("SELECT COUNT(*) FROM candle_buffer").fetchone()[0])
            buffer_unacked = int(
                con.execute("SELECT COUNT(*) FROM candle_buffer WHERE ack_at IS NULL").fetchone()[0]
            )
            invalid_buffer_rows = int(
                con.execute(
                    "SELECT COUNT(*) FROM candle_buffer WHERE high < open OR high < close "
                    "OR low > open OR low > close OR open <= 0 OR close <= 0"
                ).fetchone()[0]
            )
            acked_by_sym_end: dict[str, tuple[Any, ...]] = {}
            for row in con.execute(
                "SELECT symbol, COUNT(*), SUM(ack_at IS NULL), MIN(candle_time), MAX(candle_time) "
                "FROM candle_buffer GROUP BY symbol"
            ):
                acked_by_sym_end[str(row[0])] = row
            for sym, row in acked_by_sym_end.items():
                buffer_rows[sym] = {
                    "rows": int(row[1]),
                    "unacked": int(row[2] or 0),
                    "first": str(row[3] or ""),
                    "last": str(row[4] or ""),
                }
        finally:
            con.close()

    symbols = sorted(set(buffer_rows) | {p.stem for p in pc_data_dir.glob("*.db")})
    per_symbol: dict[str, Any] = {}
    totals: Counter[str] = Counter()
    for sym in symbols:
        pc_stamps = _stamps(pc_data_dir / f"{sym}.db")
        ec2_stamps = _stamps(ec2_data_dir / f"{sym}.db") if ec2_data_dir else {}
        buf_stamps: dict[str, tuple[float, float, float, float, int]] = {}
        if buffer_db.is_file() and sym in buffer_rows:
            con = _connect_ro(buffer_db)
            try:
                for ts, o, h, low, c, v in con.execute(
                    "SELECT candle_time, open, high, low, close, volume "
                    "FROM candle_buffer WHERE symbol = ? AND ack_at IS NULL",
                    (sym,),
                ):
                    buf_stamps[str(ts)] = (float(o), float(h), float(low), float(c), int(v))
            finally:
                con.close()
        have = set(pc_stamps) | set(ec2_stamps) | set(buf_stamps)
        missing: list[str] = []
        for day in days:
            try:
                slots, _sp = expected_closed_15m_slots_for_day(
                    day, now_ist=datetime(day.year, day.month, day.day, 23, 59, 59)
                )
            except Exception:  # noqa: BLE001 - calendar gaps are reported, never fatal
                slots = []
            missing.extend(s for s in slots if s not in have)
        conflicts = sum(
            1 for ts, vals in buf_stamps.items() if ts in pc_stamps and pc_stamps[ts] != vals
        )
        plan = {
            "buffer_rows": buffer_rows.get(sym, {}).get("rows", 0),
            "buffer_unacked": buffer_rows.get(sym, {}).get("unacked", 0),
            "buffer_first": buffer_rows.get(sym, {}).get("first", ""),
            "buffer_last": buffer_rows.get(sym, {}).get("last", ""),
            "pc_rows": len(pc_stamps),
            "pc_last": max(pc_stamps) if pc_stamps else "",
            "ec2db_rows": len(ec2_stamps),
            "ec2db_last": max(ec2_stamps) if ec2_stamps else "",
            "missing_count": len(missing),
            "missing_first": missing[0] if missing else "",
            "missing_last": missing[-1] if missing else "",
            "missing_slots": missing,
            "buffer_pc_conflicts": conflicts,
            "planned_pull_rows": sum(1 for ts in buf_stamps if ts not in pc_stamps),
            "planned_backfill_slots": len(missing),
        }
        per_symbol[sym] = plan
        totals["planned_pull_rows"] += plan["planned_pull_rows"]
        totals["planned_backfill_slots"] += plan["planned_backfill_slots"]
        totals["buffer_pc_conflicts"] += conflicts

    return {
        "kind": "vayren.candle_recovery_dryrun",
        "generated_at": datetime.now(VENUE_TZ).isoformat(),
        "read_only": True,
        "buffer_db": str(buffer_db),
        "pc_data_dir": str(pc_data_dir),
        "ec2_data_dir": str(ec2_data_dir or ""),
        "window_days": [d.isoformat() for d in days],
        "buffer_total_rows": buffer_total,
        "buffer_unacked_rows": buffer_unacked,
        "invalid_buffer_rows": invalid_buffer_rows,
        "totals": dict(totals),
        "per_symbol": per_symbol,
        "rollback": (
            "No writes were performed by this dry-run. A future recovery run "
            "uses pull -> validate -> write -> read-back verify -> ACK; "
            "stopping it at any point leaves unacked rows in the EC2 buffer "
            "and local inserts are idempotent (INSERT OR IGNORE), so "
            "re-running converges without duplicates."
        ),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only candle recovery dry-run planner")
    parser.add_argument("--buffer-db", required=True, help="EC2 candle_buffer.db path (read-only)")
    parser.add_argument(
        "--pc-data-dir", required=True, help="Local PC data dir with <SYM>.db stores"
    )
    parser.add_argument(
        "--ec2-data-dir", default=None, help="EC2 permanent data dir (optional, read-only)"
    )
    parser.add_argument("--lookback-days", type=int, default=3)
    parser.add_argument("--json-out", default=None, help="Optional JSON report path (only write)")
    args = parser.parse_args(argv)
    plan = build_plan(
        buffer_db=Path(args.buffer_db),
        pc_data_dir=Path(args.pc_data_dir),
        ec2_data_dir=Path(args.ec2_data_dir) if args.ec2_data_dir else None,
        lookback_days=max(1, int(args.lookback_days)),
    )
    print(json.dumps(plan, indent=2))
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(plan, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
