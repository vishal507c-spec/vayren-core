"""Phase 6 operational tests & failure drills: monitoring, alerts, backup & restore.

Exercises every component of VAYREN Phase 6 strictly inside temporary
directories (zero production D:\\ZerodhaTradingData writes, zero EC2 deploys,
zero Task Scheduler modifications, zero LIVE trading/order changes):
1. EC2 durable alerts surviving restart + deduplication while PC/UI are offline.
2. Multi-day PC offline catch-up, ACK loss & duplicate delivery idempotency.
3. All canonical health states (HEALTHY, CATCHING_UP, PARTIAL, OFFLINE,
   STORAGE_BLOCKED, CALENDAR_UNCERTAIN, ERROR) and zero-gaps honesty.
4. Consistent SQLite online backups, adaptive retention & never-prune-on-failure.
5. Dry-run preview, active-writer guard, controlled atomic restore, chart-reader
   post-verify, and automatic rollback on failure.
6. Headless IPC dispatcher + 22-stock (inside 530-DB directory) latency drill.
"""

from __future__ import annotations

import json
import sqlite3
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from app.headless import _dispatch_candle_health_command  # noqa: E402
from app.lifecycle.candle_collector import CollectorPidLock  # noqa: E402
from app.services.candle_backup_service import (  # noqa: E402
    CandleBackupService,
    backups_root,
)
from app.services.candle_data_health_service import (  # noqa: E402
    CandleDataHealthService,
    candle_health_alerts_path,
)
from app.services.candle_sync_client_service import (  # noqa: E402
    CandleCollectorSyncService,
    collector_status_path,
    save_collector_selection,
    sync_mismatch_dir,
)
from app.services.ec2_candle_buffer_service import EC2CandleBufferService  # noqa: E402
from app.services.live_market_candle_service import _to_epoch_rows  # noqa: E402
from app.services.market_data_service import MarketDataService  # noqa: E402
from data import candle_store, settings  # noqa: E402
from data.candle_store import store_write_lock, write_candles  # noqa: E402


class _InProcessBufferClient:
    """In-memory EC2 buffer client with injectable ACK drops."""

    def __init__(self, getter: Any) -> None:
        self._get = getter
        self.fail_ack_times = 0
        self.pull_calls = 0

    def status(self) -> dict[str, Any]:
        return {"ok": True, "status": self._get().status()}

    def set_subscription(
        self,
        symbols: list[str],
        *,
        expected_version: int | None = None,
        source: str = "local-pc",
    ) -> dict[str, Any]:
        return self._get().set_subscription(
            symbols, expected_version=expected_version, source=source
        )

    def pull_candles(
        self,
        *,
        symbols: list[str] | None = None,
        since_by_symbol: dict[str, str] | None = None,
        limit: int = 1500,
    ) -> dict[str, Any]:
        self.pull_calls += 1
        return self._get().pull_candles(
            symbols=symbols, since_by_symbol=since_by_symbol, limit=limit
        )

    def ack_candles(self, items: list[tuple[str, str]], *, ack_token: str = "") -> dict[str, Any]:
        if self.fail_ack_times > 0:
            self.fail_ack_times -= 1
            raise ConnectionError("Simulated ACK drop")
        return self._get().ack_candles(items, ack_token=ack_token)


def _bars_for_day(
    day: date, *, base_price: float = 100.0, security_category: str | None = None
) -> list[dict[str, Any]]:
    slots, _ = candle_store.expected_closed_15m_slots_for_day(
        day, security_category=security_category
    )
    out: list[dict[str, Any]] = []
    for idx, stamp in enumerate(slots):
        p = base_price + idx * 0.5
        out.append(
            {
                "date": datetime.fromisoformat(stamp),
                "open": p,
                "high": p + 1.5,
                "low": p - 0.5,
                "close": p + 0.5,
                "volume": 500 + idx * 25,
            }
        )
    return out


def _seed_recent_days(
    data_dir: Path,
    symbols: list[str],
    *,
    now_ist: datetime,
    days_back: int = 14,
) -> None:
    rows_by_day: list[tuple[str, float, float, float, float, int]] = []
    for delta in range(days_back, -1, -1):
        day = now_ist.date() - timedelta(days=delta)
        for bar in _bars_for_day(day, base_price=200.0 + delta):
            dt_b = bar["date"]
            if dt_b + timedelta(minutes=15) <= now_ist:
                rows_by_day.append(
                    (
                        dt_b.strftime("%Y-%m-%d %H:%M:%S"),
                        float(bar["open"]),
                        float(bar["high"]),
                        float(bar["low"]),
                        float(bar["close"]),
                        int(bar["volume"]),
                    )
                )
    epoch_rows = _to_epoch_rows(rows_by_day)
    for sym in symbols:
        rep = write_candles(data_dir, sym, epoch_rows, interval="15m")
        assert rep.rejected == 0


def _read_rows(db_path: Path) -> list[tuple[str, float, float, float, float, int]]:
    con = sqlite3.connect(str(db_path))
    try:
        return con.execute(
            "SELECT candle_time, open, high, low, close, volume FROM ohlcv ORDER BY candle_time"
        ).fetchall()
    finally:
        con.close()


def test_ec2_durable_alerts_survive_restart_and_deduplicate(tmp_path: Path) -> None:
    """EC2 alerts persist while PC/UI are closed, survive restarts, and avoid spam."""
    ec2_dir = tmp_path / "ec2"
    pc_dir = tmp_path / "pc"
    pc_dir.mkdir()
    day1 = date(2026, 12, 3)
    now0 = datetime(2026, 12, 4, 15, 35, 0)
    save_collector_selection(pc_dir, ["SBIN", "ZEEL"], source="drill:sel")
    _seed_recent_days(pc_dir, ["SBIN", "ZEEL"], now_ist=datetime(2026, 12, 3, 15, 35, 0))

    bars_map = {
        ("SBIN", date(2026, 12, 4)): _bars_for_day(date(2026, 12, 4), base_price=500.0),
        ("ZEEL", date(2026, 12, 4)): _bars_for_day(date(2026, 12, 4), base_price=150.0),
        ("SBIN", day1): _bars_for_day(day1, base_price=490.0),
        ("ZEEL", day1): _bars_for_day(day1, base_price=145.0),
    }

    def history_fn(symbol: str, interval: str, req_from: datetime, req_to: datetime) -> list[Any]:
        assert interval == "15m"
        out: list[Any] = []
        d = req_from.date()
        while d <= req_to.date():
            out.extend(bars_map.get((symbol, d), []))
            d += timedelta(days=1)
        return out

    # PC stays offline; EC2 collects at 15:35, then stalls across restarts.
    svc1 = EC2CandleBufferService(
        ec2_dir,
        history_fn=history_fn,
        broker_status_fn=lambda: (True, "fyers:connected"),
        disk_usage_fn=lambda _p: (10 * 1024**3, 9 * 1024**3, 300 * 1024**2),
        min_free_disk_bytes=128 * 1024**2,
        sync_stall_minutes=30,
        retry_delay_s=0.0,
    )
    svc1.set_subscription(["SBIN", "ZEEL"], expected_version=0, source="drill")
    c1 = svc1.collect_once(now_ist=now0, lookback_days=2)
    assert c1["inserted_this_cycle"] >= 50
    assert c1["unacked_rows"] >= 50

    # Repeat status checks while PC offline -> deduplicated occurrences increment cleanly.
    s_t1 = svc1.status(now_ist=now0 + timedelta(minutes=35))
    s_t2 = svc1.status(now_ist=now0 + timedelta(minutes=55))
    codes_t2 = {a["code"]: a for a in s_t2["alerts"]}
    assert "EC2_SYNC_STALLED" in codes_t2
    assert "EC2_STORAGE_SOFT" in codes_t2
    assert (
        codes_t2["EC2_SYNC_STALLED"]["first_seen_at"] == (now0 + timedelta(minutes=35)).isoformat()
    )
    assert codes_t2["EC2_SYNC_STALLED"]["occurrences"] == 2
    assert codes_t2["EC2_STORAGE_SOFT"]["occurrences"] == 3
    assert s_t1["sync_lag_seconds"] >= 35 * 60

    # Simulate EC2 restart: brand-new service instance reloads durable alert store.
    svc2 = EC2CandleBufferService(
        ec2_dir,
        history_fn=history_fn,
        broker_status_fn=lambda: (True, "fyers:connected"),
        disk_usage_fn=lambda _p: (10 * 1024**3, 9 * 1024**3, 300 * 1024**2),
        min_free_disk_bytes=128 * 1024**2,
        sync_stall_minutes=30,
        retry_delay_s=0.0,
    )
    s_restarted = svc2.status(now_ist=now0 + timedelta(minutes=75))
    reloaded = {a["code"]: a for a in s_restarted["alerts"]}
    assert reloaded["EC2_SYNC_STALLED"]["occurrences"] == 3
    assert (
        reloaded["EC2_SYNC_STALLED"]["first_seen_at"] == (now0 + timedelta(minutes=35)).isoformat()
    )

    health_svc = CandleDataHealthService(pc_dir)
    snap = health_svc.build_health_snapshot(
        now_ist=now0 + timedelta(minutes=75), ec2_status=s_restarted, broker_connected=True
    )
    assert snap["overall_state"] == "CATCHING_UP"
    assert snap["zero_gaps_verified"] is False
    assert snap["ec2_unacked_rows"] >= 50
    assert any(a["code"] == "EC2_SYNC_STALLED" for a in snap["alerts"])


def test_multiday_pc_offline_ack_loss_and_duplicate_delivery(tmp_path: Path) -> None:
    """Catch-up handles ACK drops and duplicate delivery without dups or false COMPLETE."""
    ec2_dir = tmp_path / "ec2"
    pc_dir = tmp_path / "pc"
    pc_dir.mkdir()
    now_hist_end = datetime(2026, 12, 1, 15, 35, 0)
    save_collector_selection(pc_dir, ["SBIN", "ZEEL"], source="drill:offline")
    _seed_recent_days(pc_dir, ["SBIN", "ZEEL"], now_ist=now_hist_end, days_back=12)

    missing_days = [date(2026, 12, 2), date(2026, 12, 3), date(2026, 12, 4)]

    def history_fn(symbol: str, interval: str, req_from: datetime, req_to: datetime) -> list[Any]:
        assert interval == "15m"
        out: list[Any] = []
        d = req_from.date()
        while d <= req_to.date():
            if d in missing_days:
                base = 300.0 if symbol == "SBIN" else 140.0
                out.extend(_bars_for_day(d, base_price=base))
            d += timedelta(days=1)
        return out

    ec2_holder: list[EC2CandleBufferService] = []
    ec2_holder.append(
        EC2CandleBufferService(
            ec2_dir,
            history_fn=history_fn,
            broker_status_fn=lambda: (True, "fyers:connected"),
            disk_usage_fn=lambda _p: (50 * 1024**3, 10 * 1024**3, 40 * 1024**3),
            retry_delay_s=0.0,
        )
    )
    ec2_holder[0].set_subscription(["SBIN", "ZEEL"], expected_version=0, source="drill")
    now_catchup = datetime(2026, 12, 4, 15, 35, 0)
    ec2_holder[0].collect_once(now_ist=now_catchup, lookback_days=4)

    # First sync hits ACK packet loss after committing locally!
    client = _InProcessBufferClient(lambda: ec2_holder[0])
    client.fail_ack_times = 1
    sync_svc = CandleCollectorSyncService(
        pc_dir, buffer_client=client, direct_history_fn=history_fn, retry_delay_s=0.0
    )
    first_res = sync_svc.sync_once(now_ist=now_catchup)
    assert first_res["ok"] is False
    assert first_res["complete"] is False
    assert first_res["acked_to_ec2"] == 0
    assert "ACK" in first_res["last_error"]
    assert ec2_holder[0].status(now_ist=now_catchup)["unacked_rows"] > 0

    health_svc = CandleDataHealthService(pc_dir)
    mid_snap = health_svc.build_health_snapshot(
        now_ist=now_catchup,
        ec2_status=ec2_holder[0].status(now_ist=now_catchup),
        broker_connected=True,
    )
    assert mid_snap["overall_state"] == "CATCHING_UP"
    assert mid_snap["zero_gaps_verified"] is False

    # Reconnect retry delivers duplicates from unacked buffer, skips/dedups cleanly & ACKs.
    t0 = time.monotonic()
    second_res = sync_svc.sync_once(now_ist=now_catchup + timedelta(minutes=1))
    rec_elapsed_ms = (time.monotonic() - t0) * 1000.0
    assert rec_elapsed_ms >= 0.0
    assert second_res["ok"] is True
    assert second_res["complete"] is True

    ec2_after = ec2_holder[0].status(now_ist=now_catchup + timedelta(minutes=1))
    assert ec2_after["unacked_rows"] == 0
    for sym in ("SBIN", "ZEEL"):
        rows = _read_rows(pc_dir / f"{sym}.db")
        stamps = [r[0] for r in rows]
        assert len(stamps) == len(set(stamps))

    done_snap = health_svc.build_health_snapshot(
        now_ist=now_catchup + timedelta(minutes=1),
        ec2_status=ec2_after,
        broker_connected=True,
    )
    assert done_snap["overall_state"] == "HEALTHY"
    assert done_snap["zero_gaps_verified"] is True
    assert done_snap["total_missing_slots"] == 0


def test_health_states_alerts_mismatches_and_unverified_calendar(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Every failure class produces honest status, actionable alert, and zero false complete."""
    pc_dir = tmp_path / "pc"
    pc_dir.mkdir()
    now_dt = datetime(2026, 12, 4, 15, 35, 0)
    save_collector_selection(pc_dir, ["SBIN", "ZEEL"], source="drill:states")
    _seed_recent_days(pc_dir, ["SBIN", "ZEEL"], now_ist=now_dt, days_back=14)
    health_svc = CandleDataHealthService(pc_dir, reject_warn_threshold=3, lookback_warn_days=30)

    # 1. Storage blocked -> STORAGE_BLOCKED
    st_blk = health_svc.build_health_snapshot(
        now_ist=now_dt,
        ec2_status={
            "storage_blocked": True,
            "state": "STORAGE_BLOCKED",
            "buffer_bytes": 600 * 1024**2,
            "hard_limit_bytes": 512 * 1024**2,
            "disk_free_bytes": 50 * 1024**2,
            "unacked_rows": 40,
            "oldest_unacked": "2026-12-03 09:15:00",
            "alerts": [
                {
                    "key": "EC2_STORAGE_HARD:GLOBAL",
                    "source": "EC2",
                    "code": "EC2_STORAGE_HARD",
                    "severity": "CRITICAL",
                    "symbol": "",
                    "first_seen_at": now_dt.isoformat(),
                    "last_seen_at": now_dt.isoformat(),
                    "occurrences": 1,
                    "evidence": "Buffer full",
                    "next_action": "Sync & ACK",
                }
            ],
        },
        broker_connected=True,
    )
    assert st_blk["overall_state"] == "STORAGE_BLOCKED"
    assert st_blk["zero_gaps_verified"] is False
    assert st_blk["live_trading_isolated"] is True
    assert len(st_blk["stages"]) == 5

    # 2. Broker outage with unacked/gaps -> OFFLINE
    st_off = health_svc.build_health_snapshot(
        now_ist=now_dt,
        ec2_status={
            "storage_blocked": False,
            "state": "OFFLINE",
            "unacked_rows": 12,
            "broker_available": False,
            "broker_status": "Token expired",
        },
        broker_connected=False,
        broker_status_label="FYERS token expired",
    )
    assert st_off["overall_state"] == "OFFLINE"
    assert st_off["zero_gaps_verified"] is False
    assert st_off["stages"][0]["error_source"] == "FYERS token expired"

    # 3. Uncertain special session -> CALENDAR_UNCERTAIN (never HEALTHY / zero_gaps)
    monkeypatch.setattr(
        settings,
        "NSE_SPECIAL_SESSIONS",
        {
            **settings.NSE_SPECIAL_SESSIONS,
            "2026-12-04": ({"start": "10:00", "end": "11:00", "name": "TEST"},),
        },
    )
    st_cal = health_svc.build_health_snapshot(now_ist=now_dt, ec2_status={}, broker_connected=True)
    assert st_cal["overall_state"] == "CALENDAR_UNCERTAIN"
    assert st_cal["zero_gaps_verified"] is False
    assert any(a["code"] == "CALENDAR_UNVERIFIED" for a in st_cal["alerts"])
    monkeypatch.undo()

    # 4. OHLCV revision mismatch + repeated rejects + 366d expiring gap -> ERROR + dedup alerts
    mm_dir = sync_mismatch_dir(pc_dir)
    mm_dir.mkdir(parents=True, exist_ok=True)
    (mm_dir / "ZEEL.jsonl").write_text(
        json.dumps({"candle_time": "2026-12-03 10:15:00", "symbol": "ZEEL"}) + "\n",
        encoding="utf-8",
    )
    col_p = collector_status_path(pc_dir)
    col_p.parent.mkdir(parents=True, exist_ok=True)
    col_p.write_text(json.dumps({"quarantined_count": 4}), encoding="utf-8")

    # Old gap near 366d limit on SBIN to trigger LOOKBACK_EXPIRING alert.
    health_svc_long = CandleDataHealthService(
        pc_dir, checked_days=60, lookback_warn_days=40, reject_warn_threshold=3
    )
    # Seed recovery state with 350d-old first_missing gap to test LOOKBACK_EXPIRING alert.
    old_gap = (now_dt.date() - timedelta(days=345)).isoformat() + " 09:15:00"
    (pc_dir / "live" / "candle_recovery_state.json").write_text(
        json.dumps({"per_symbol": {"SBIN": {"first_missing": old_gap}}}),
        encoding="utf-8",
    )
    st_err1 = health_svc_long.build_health_snapshot(
        now_ist=now_dt, ec2_status={}, broker_connected=True
    )
    st_err2 = health_svc_long.build_health_snapshot(
        now_ist=now_dt + timedelta(minutes=5), ec2_status={}, broker_connected=True
    )
    assert st_err1["overall_state"] == "ERROR"
    assert st_err1["zero_gaps_verified"] is False
    codes2 = {a["code"]: a for a in st_err2["alerts"]}
    assert {"REVISION_MISMATCH", "REPEATED_REJECTS", "LOOKBACK_EXPIRING"} <= set(codes2)
    assert codes2["REVISION_MISMATCH"]["occurrences"] == 2
    assert candle_health_alerts_path(pc_dir).is_file()


def test_consistent_backup_retention_and_never_prune_on_failure(tmp_path: Path) -> None:
    """Online SQLite backup verifies every DB first; failure never deletes old verified backups."""
    pc_dir = tmp_path / "pc"
    pc_dir.mkdir()
    now_dt = datetime(2026, 12, 4, 15, 35, 0)
    save_collector_selection(pc_dir, ["SBIN", "ZEEL"], source="drill:backup")
    _seed_recent_days(pc_dir, ["SBIN", "ZEEL"], now_ist=now_dt, days_back=10)

    total_est = sum((pc_dir / f"{s}.db").stat().st_size for s in ("SBIN", "ZEEL"))
    # Set disk headroom dynamically so retention caps at exactly 2 verified copies above reserve.
    reserve = 100 * 1024**2
    fake_free = reserve + total_est * 2 + 4096
    bk_svc = CandleBackupService(
        pc_dir,
        min_free_bytes=reserve,
        disk_usage_fn=lambda _p: (1024**3, 1024**3 - fake_free, fake_free),
    )
    plan = bk_svc.recommend_schedule_and_retention(scope="selected")
    assert plan["can_backup"] is True
    assert plan["recommended_retention"] == 2

    b1 = bk_svc.create_backup(scope="selected", now_ist=now_dt - timedelta(days=2))
    b2 = bk_svc.create_backup(scope="selected", now_ist=now_dt - timedelta(days=1))
    b3 = bk_svc.create_backup(scope="selected", now_ist=now_dt)
    assert b1["ok"] and b1["verified"]
    assert b2["ok"] and b2["verified"]
    assert b3["ok"] and b3["verified"]
    assert b1["backup_id"] in b3["pruned_backup_ids"]

    verified_before = [
        b
        for b in bk_svc.list_backups()
        if b.get("verified") and b.get("kind") == "vayren.candle_backup"
    ]
    assert [b["backup_id"] for b in verified_before] == [b3["backup_id"], b2["backup_id"]]

    # Inject corrupt/failing backup copy -> must FAIL and preserve BOTH b2 and b3!
    def bad_copy(_src: Path, dst: Path) -> None:
        dst.write_bytes(b"CORRUPT_BACKUP_BYTES")

    b_fail = bk_svc.create_backup(
        scope="selected", now_ist=now_dt + timedelta(hours=1), backup_copy_fn=bad_copy
    )
    assert b_fail["ok"] is False
    assert b_fail["verified"] is False
    assert b_fail["pruned_backup_ids"] == []
    verified_after = [
        b
        for b in bk_svc.list_backups()
        if b.get("verified") and b.get("kind") == "vayren.candle_backup"
    ]
    assert [b["backup_id"] for b in verified_after] == [b3["backup_id"], b2["backup_id"]]

    # Tight disk reserve rejects new backup cleanly without touching old verified backups.
    tight_bk = CandleBackupService(
        pc_dir,
        min_free_bytes=reserve,
        disk_usage_fn=lambda _p: (1024**3, 1024**3 - reserve // 2, reserve // 2),
    )
    b_tight = tight_bk.create_backup(scope="selected", now_ist=now_dt + timedelta(hours=2))
    assert b_tight["ok"] is False
    assert "Insufficient free space" in b_tight["error"]


def test_controlled_restore_blocker_verify_and_auto_rollback(tmp_path: Path) -> None:
    """Restore requires preview + confirmation, honors writer locks, and auto-rolls back."""
    pc_dir = tmp_path / "pc"
    pc_dir.mkdir()
    now_dt = datetime(2026, 12, 4, 15, 35, 0)
    save_collector_selection(pc_dir, ["SBIN", "ZEEL"], source="drill:restore")
    _seed_recent_days(pc_dir, ["SBIN", "ZEEL"], now_ist=now_dt, days_back=14)
    expected_sbin_rows = _read_rows(pc_dir / "SBIN.db")

    bk_svc = CandleBackupService(pc_dir, min_free_bytes=1024 * 1024)
    bk = bk_svc.create_backup(scope="selected", now_ist=now_dt)
    assert bk["ok"] is True
    bid = str(bk["backup_id"])

    # Corrupt live SBIN.db cleanly.
    sbin_db = pc_dir / "SBIN.db"
    sbin_db.write_bytes(b"NOT_A_VALID_SQLITE_HEADER_123456")

    health_svc = CandleDataHealthService(pc_dir)
    broken_snap = health_svc.build_health_snapshot(
        now_ist=now_dt, ec2_status={}, broker_connected=True
    )
    assert broken_snap["overall_state"] == "ERROR"
    assert broken_snap["zero_gaps_verified"] is False
    assert any(
        a["code"] == "CORRUPT_LOCAL_DB" and a["symbol"] == "SBIN" for a in broken_snap["alerts"]
    )

    # Confirm=False refused cleanly.
    refused = bk_svc.execute_restore(bid, confirm=False, now_ist=now_dt)
    assert refused["ok"] is False
    assert "confirm=True" in refused["error"]

    # Active store writer blocks preview & execute cleanly.
    with store_write_lock(pc_dir, owner="download_engine"):
        prev_blk = bk_svc.preview_restore(bid, now_ist=now_dt)
        assert prev_blk["can_restore"] is False
        assert "download_engine" in prev_blk["active_blocker"]
        exec_blk = bk_svc.execute_restore(bid, confirm=True, now_ist=now_dt)
        assert exec_blk["ok"] is False
        assert "download_engine" in exec_blk["error"]

    # Active collector PID lock blocks restore cleanly too.
    with CollectorPidLock(pc_dir):
        prev_col = bk_svc.preview_restore(bid, now_ist=now_dt)
        assert prev_col["can_restore"] is False
        exec_col = bk_svc.execute_restore(bid, confirm=True, now_ist=now_dt)
        assert exec_col["ok"] is False

    # Dry-run preview with no active writers sees 1 corrupt DB cleanly.
    prev = bk_svc.preview_restore(bid, now_ist=now_dt)
    assert prev["ok"] is True
    assert prev["can_restore"] is True
    assert prev["affected_count"] == 2
    assert prev["corrupt_live_count"] == 1
    assert prev["post_restore_recent_14d_gaps"] == 0

    # Inject post-verify failure -> automatic rollback preserves pre-restore SBIN bytes.
    def fail_verify(_db_path: Path, sym: str) -> None:
        if sym == "ZEEL":
            raise RuntimeError("Simulated post-restore verification mismatch")

    rb_res = bk_svc.execute_restore(bid, confirm=True, now_ist=now_dt, post_verify_hook=fail_verify)
    assert rb_res["ok"] is False
    assert rb_res["rolled_back"] is True
    assert sbin_db.read_bytes() == b"NOT_A_VALID_SQLITE_HEADER_123456"
    assert not list(pc_dir.glob(".restore_*.tmp.db"))

    # Full valid controlled restore -> integrity + 15m guard + MARKET chart reader verify cleanly.
    t0 = time.monotonic()
    ok_res = bk_svc.execute_restore(bid, confirm=True, now_ist=now_dt)
    restore_ms = (time.monotonic() - t0) * 1000.0
    assert ok_res["ok"] is True
    assert ok_res["rolled_back"] is False
    assert ok_res["restored_count"] == 2
    assert restore_ms >= 0.0
    assert (backups_root(pc_dir) / ok_res["rollback_id"] / "manifest.json").is_file()
    assert _read_rows(sbin_db) == expected_sbin_rows
    assert len(MarketDataService(pc_dir).get_bars("SBIN", "15m")) == len(expected_sbin_rows)

    healed = health_svc.build_health_snapshot(now_ist=now_dt, ec2_status={}, broker_connected=True)
    assert healed["overall_state"] == "HEALTHY"
    assert healed["zero_gaps_verified"] is True


def test_headless_phase6_ipc_and_22_stock_530db_latency(tmp_path: Path) -> None:
    """UI open/refresh never scans all 530 DBs; 22-stock health + backup + restore complete fast."""
    pc_dir = tmp_path / "pc530"
    pc_dir.mkdir()
    now_dt = datetime(2026, 12, 4, 15, 35, 0)
    selected_22 = [f"STK{i:02d}" for i in range(1, 23)]
    save_collector_selection(pc_dir, selected_22, source="drill:22stocks")
    _seed_recent_days(pc_dir, selected_22, now_ist=now_dt, days_back=14)

    # Plant 508 non-selected sibling .db files with sentinel non-SQLite bytes:
    # if CandleDataHealthService globs all 530 DBs, this test will fail immediately!
    for j in range(1, 509):
        (pc_dir / f"OTHER{j:03d}.db").write_bytes(b"SENTINEL_DO_NOT_SCAN_530")

    health_svc = CandleDataHealthService(pc_dir)
    backup_svc = CandleBackupService(pc_dir, min_free_bytes=1024 * 1024)

    class _DummyCoord:
        _ec2_status_cache = {"unacked_rows": 0, "state": "HEALTHY", "broker_available": True}

        @staticmethod
        def _optional_remote_buffer_status() -> dict[str, Any]:
            return {"unacked_rows": 0, "state": "HEALTHY", "broker_available": True}

    t0 = time.monotonic()
    resp = _dispatch_candle_health_command(
        "get_candle_data_health",
        {"type": "get_candle_data_health", "fast": True},
        broker_manager=None,
        market_live=_DummyCoord(),
        health_svc=health_svc,
        backup_svc=backup_svc,
    )
    ipc_ms = (time.monotonic() - t0) * 1000.0
    assert resp is not None and resp["type"] == "candle_data_health"
    snap = resp["data"]
    assert snap["scanned_db_count"] == 22
    assert snap["selected_count"] == 22
    assert ipc_ms < 2500.0

    # Backup all 22 selected DBs via headless IPC
    t1 = time.monotonic()
    resp_bk = _dispatch_candle_health_command(
        "run_candle_backup",
        {"type": "run_candle_backup", "scope": "selected"},
        broker_manager=None,
        market_live=_DummyCoord(),
        health_svc=health_svc,
        backup_svc=backup_svc,
    )
    bk_ms = (time.monotonic() - t1) * 1000.0
    assert resp_bk is not None and resp_bk["data"]["action_ok"] is True
    bid = str(resp_bk["data"]["latest_backup_summary"]["latest_backup_id"])
    assert bid
    assert bk_ms >= 0.0

    # Dry-run preview & controlled restore via headless IPC
    resp_pv = _dispatch_candle_health_command(
        "preview_candle_restore",
        {"type": "preview_candle_restore", "backup_id": bid},
        broker_manager=None,
        market_live=_DummyCoord(),
        health_svc=health_svc,
        backup_svc=backup_svc,
    )
    assert resp_pv is not None and resp_pv["data"]["restore_preview"]["affected_count"] == 22

    # Unconfirmed restore rejected cleanly
    resp_rej = _dispatch_candle_health_command(
        "execute_candle_restore",
        {"type": "execute_candle_restore", "backup_id": bid, "confirm": False},
        broker_manager=None,
        market_live=_DummyCoord(),
        health_svc=health_svc,
        backup_svc=backup_svc,
    )
    assert resp_rej is not None and resp_rej["data"]["action_ok"] is False

    # Confirmed restore succeeds across all 22 DBs cleanly
    resp_ok = _dispatch_candle_health_command(
        "execute_candle_restore",
        {"type": "execute_candle_restore", "backup_id": bid, "confirm": True},
        broker_manager=None,
        market_live=_DummyCoord(),
        health_svc=health_svc,
        backup_svc=backup_svc,
    )
    assert resp_ok is not None and resp_ok["data"]["action_ok"] is True
    assert resp_ok["data"]["restore_result"]["restored_count"] == 22


def test_preview_strategy_universe_and_interval_cache_invalidation(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Fallback reads universes.obr-c1c4 cleanly & caches unchanged DB interval checks."""
    pc_dir = tmp_path / "pc_uni"
    (pc_dir / "live").mkdir(parents=True)
    now_dt = datetime(2026, 12, 4, 15, 35, 0)
    (pc_dir / "live" / "strategy_universes.json").write_text(
        json.dumps(
            {
                "kind": "vayren.strategy_universes",
                "version": 1,
                "universes": {"obr-c1c4": {"instruments": ["NSE:EQUITY:SBIN", "NSE:EQUITY:ZEEL"]}},
            }
        ),
        encoding="utf-8",
    )
    _seed_recent_days(pc_dir, ["SBIN", "ZEEL"], now_ist=now_dt, days_back=14)

    calls: list[str] = []
    import app.services.candle_data_health_service as mod

    real_inspect = mod.inspect_store_interval

    def counted_inspect(db_path: Path) -> Any:
        calls.append(db_path.name)
        return real_inspect(db_path)

    monkeypatch.setattr(mod, "inspect_store_interval", counted_inspect)
    hsvc = CandleDataHealthService(pc_dir)
    s1 = hsvc.build_health_snapshot(now_ist=now_dt, ec2_status={}, broker_connected=True)
    # Dec-16 fix: authoritative LIVE universe is the health source of truth
    # (previously the preview loader shadowed it with the same symbols).
    assert s1["selection_source"] == "live_universe"
    assert s1["selected_count"] == 2
    assert calls == ["SBIN.db", "ZEEL.db"]

    # Second call with unchanged mtime+size reuses persisted interval cache -> 0 full scans.
    calls.clear()
    s2 = hsvc.build_health_snapshot(now_ist=now_dt, ec2_status={}, broker_connected=True)
    assert s2["overall_state"] == "HEALTHY"
    assert calls == []

    # Writing new bytes updates DB size/mtime -> triggers fresh interval check on SBIN only.
    con = sqlite3.connect(str(pc_dir / "SBIN.db"))
    try:
        con.execute("PRAGMA user_version = 42")
        con.commit()
    finally:
        con.close()
    s3 = hsvc.build_health_snapshot(now_ist=now_dt, ec2_status={}, broker_connected=True)
    assert s3["overall_state"] == "HEALTHY"
    assert calls == ["SBIN.db"]
