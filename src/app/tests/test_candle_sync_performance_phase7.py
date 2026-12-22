"""Phase 7 regression tests: sync performance, batch ACK, and LIVE vs legacy split."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from app.services.candle_data_health_service import CandleDataHealthService
from app.services.candle_sync_client_service import (
    CandleCollectorSyncService,
    build_recovery_health_snapshot,
)
from app.services.ec2_candle_buffer_service import EC2CandleBufferService


def _write_universes(data_dir: Path, symbols: list[str]) -> None:
    live = data_dir / "live"
    live.mkdir(parents=True, exist_ok=True)
    payload = {
        "kind": "vayren.strategy_universes",
        "version": 2,
        "universes": {
            "test": {
                "instruments": [f"NSE:EQ:{s}" for s in symbols],
                "symbols": [f"NSE:{s}" for s in symbols],
                "unresolved": [],
                "updated_at": "2026-12-15T00:00:00+05:30",
            }
        },
    }
    (live / "strategy_universes.json").write_text(json.dumps(payload), encoding="utf-8")


def _insert_rows(
    svc: EC2CandleBufferService,
    rows: list[tuple[Any, ...]],
) -> None:
    con = sqlite3.connect(str(svc._db_path))
    try:
        with con:
            con.executemany(
                "INSERT INTO candle_buffer (symbol, candle_time, interval, open, high, "
                "low, close, volume, source, collected_at, ack_at, ack_token) "
                "VALUES (?,?,'15m',100.0,101.0,99.0,100.5,1000,'fyers',?,?,?)",
                rows,
            )
    finally:
        con.close()


class _RecordingBufferClient:
    def __init__(self, svc: EC2CandleBufferService) -> None:
        self._svc = svc
        self.status_calls = 0
        self.pull_include_status: list[bool] = []
        self.ack_include_status: list[bool] = []

    def status(self) -> dict[str, Any]:
        self.status_calls += 1
        return {"ok": True, "status": self._svc.status()}

    def pull_candles(
        self,
        *,
        symbols: list[str] | None = None,
        since_by_symbol: dict[str, str] | None = None,
        limit: int = 1500,
        include_status: bool = True,
    ) -> dict[str, Any]:
        self.pull_include_status.append(bool(include_status))
        return self._svc.pull_candles(
            symbols=symbols,
            since_by_symbol=since_by_symbol,
            limit=limit,
            include_status=include_status,
        )

    def ack_candles(
        self,
        items: list[tuple[str, str]],
        *,
        ack_token: str = "",
        include_status: bool = True,
    ) -> dict[str, Any]:
        self.ack_include_status.append(bool(include_status))
        return self._svc.ack_candles(items, ack_token=ack_token, include_status=include_status)


def test_legacy_nonlive_rows_do_not_trigger_live_stall_and_are_never_auto_deleted(
    tmp_path: Path,
) -> None:
    ec2_dir = tmp_path / "ec2"
    svc = EC2CandleBufferService(
        ec2_dir,
        broker_status_fn=lambda: (True, "fyers"),
        disk_usage_fn=lambda _p: (10 * 1024**3, 1 * 1024**3, 9 * 1024**3),
        sync_stall_minutes=120,
        retry_delay_s=0.0,
    )
    svc.set_subscription(["KEC", "IFCI"], source="test")
    svc.ingest_closed_15m_bars(
        "KEC",
        [("2026-12-15 09:15:00", 500.0, 505.0, 499.0, 503.0, 100)],
        now_ist=datetime(2026, 12, 15, 9, 31),
    )
    svc.ingest_closed_15m_bars(
        "OLD1",  # removed/non-LIVE symbol from an earlier universe
        [("2026-12-08 09:15:00", 100.0, 101.0, 99.0, 100.5, 50)],
        now_ist=datetime(2026, 12, 8, 9, 31),
    )

    # Live row is fresh (29m); legacy row is ~7d old. Legacy must NOT trigger live stall.
    st_fresh = svc.status(now_ist=datetime(2026, 12, 15, 10, 0))
    codes = {a["code"] for a in st_fresh["alerts"]}
    assert st_fresh["live_unacked_rows"] == 1
    assert st_fresh["legacy_unacked_rows"] == 1
    assert st_fresh["unacked_rows"] == 2
    assert st_fresh["oldest_live_unacked"] == "2026-12-15 09:15:00"
    assert st_fresh["oldest_legacy_unacked"] == "2026-12-08 09:15:00"
    assert st_fresh["sync_lag_seconds"] is not None
    assert st_fresh["sync_lag_seconds"] < 120 * 60
    assert st_fresh["legacy_sync_lag_seconds"] is not None
    assert st_fresh["legacy_sync_lag_seconds"] > 24 * 3600
    assert "EC2_SYNC_STALLED" not in codes
    assert "EC2_LEGACY_BACKLOG" in codes
    legacy_alert = next(a for a in st_fresh["alerts"] if a["code"] == "EC2_LEGACY_BACKLOG")
    assert "non-LIVE" in legacy_alert["evidence"]
    assert "NEVER auto-deleted" in legacy_alert["next_action"]

    # Live row aging past the stall threshold DOES trigger live stall honestly.
    st_stalled = svc.status(now_ist=datetime(2026, 12, 15, 12, 30))
    stalled = next((a for a in st_stalled["alerts"] if a["code"] == "EC2_SYNC_STALLED"), None)
    assert stalled is not None
    assert "1 LIVE unacked rows" in stalled["evidence"]

    # Pull/ACK lightweight contract: no status payload; legacy row stays untouched.
    pulled = svc.pull_candles(symbols=["KEC"], include_status=False)
    assert "status" not in pulled
    assert [c["symbol"] for c in pulled["candles"]] == ["KEC"]
    ack = svc.ack_candles(
        [("KEC", "2026-12-15 09:15:00")],
        ack_token="tok-live",
        now_ist=datetime(2026, 12, 15, 10, 1),
        include_status=False,
    )
    assert "status" not in ack
    assert ack["acked_count"] == 1
    assert ack["remaining_unacked"] == 1

    st_after = svc.status(now_ist=datetime(2026, 12, 15, 10, 2))
    assert st_after["live_unacked_rows"] == 0
    assert st_after["legacy_unacked_rows"] == 1
    assert st_after["sync_lag_seconds"] == 0
    assert st_after["last_ack_at"] == "2026-12-15T10:01:00"
    assert not any(a["code"] == "EC2_SYNC_STALLED" for a in st_after["alerts"])

    audit = svc.audit_backlog(now_ist=datetime(2026, 12, 15, 10, 2))
    assert audit["live_unacked_rows"] == 0
    assert audit["nonlive_unacked_rows"] == 1
    assert audit["live_acked_rows"] == 1
    assert audit["oldest_nonlive_unacked_day"] == "2026-12-08"

    # Storage pressure is DRY-RUN ONLY: existing ACKed and legacy unacked rows
    # are both preserved; deletion requires separate explicit authorization.
    con = sqlite3.connect(str(svc._db_path))
    try:
        legacy_before = con.execute(
            "SELECT ack_at FROM candle_buffer WHERE symbol='OLD1'"
        ).fetchone()
    finally:
        con.close()
    assert legacy_before == (None,)
    pressure = EC2CandleBufferService(
        ec2_dir,
        broker_status_fn=lambda: (True, "fyers"),
        disk_usage_fn=lambda _p: (10 * 1024**3, 1 * 1024**3, 1 * 1024**3),
        soft_limit_bytes=1024,
        hard_limit_bytes=2048,
        min_free_disk_bytes=2 * 1024**3,
        ack_retention_hours=0,
        retry_delay_s=0.0,
    )
    st_pressure = pressure.status(now_ist=datetime(2026, 12, 15, 10, 3))
    assert st_pressure["storage_blocked"] is True
    assert st_pressure["pruned_acked_rows"] == 0
    assert st_pressure["retention_dry_run"] is True
    assert st_pressure["retention_deletion_enabled"] is False
    assert st_pressure["retention_candidate_rows"] == 1
    assert st_pressure["live_unacked_rows"] == 0
    assert st_pressure["legacy_unacked_rows"] == 1
    con = sqlite3.connect(str(svc._db_path))
    try:
        remaining = con.execute(
            "SELECT symbol, ack_at FROM candle_buffer ORDER BY symbol"
        ).fetchall()
    finally:
        con.close()
    assert [r[0] for r in remaining] == ["KEC", "OLD1"]
    assert remaining[0][1] is not None
    assert remaining[1] == ("OLD1", None)


def test_batch_ack_updates_all_rows_and_lightweight_calls_skip_guard(
    tmp_path: Path, monkeypatch: Any
) -> None:
    svc = EC2CandleBufferService(
        tmp_path / "buf",
        broker_status_fn=lambda: (True, "fyers"),
        disk_usage_fn=lambda _p: (10 * 1024**3, 1 * 1024**3, 9 * 1024**3),
        retry_delay_s=0.0,
    )
    svc.set_subscription(["AAA", "BBB"], source="test")
    slots = [f"2026-12-15 {9 + (15 * i) // 60:02d}:{(15 * i) % 60:02d}:00" for i in range(25)]
    rows = [
        (sym, slot, "2026-12-15T15:35:00", None, "") for sym in ("AAA", "BBB") for slot in slots
    ]
    _insert_rows(svc, rows)

    # Lightweight paths must not run the full storage guard.
    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("full guard must be skipped on lightweight path")

    monkeypatch.setattr(svc, "_enforce_storage_guard", _boom)
    pulled = svc.pull_candles(limit=20, include_status=False)
    assert "status" not in pulled
    assert len(pulled["candles"]) == 20
    assert pulled["has_more"] is True
    pairs = [(c["symbol"], c["candle_time"]) for c in pulled["candles"]]
    ack1 = svc.ack_candles(
        pairs,
        ack_token="batch-1",
        now_ist=datetime(2026, 12, 15, 16, 0),
        include_status=False,
    )
    assert "status" not in ack1
    assert ack1["acked_count"] == 20
    assert ack1["remaining_unacked"] == 30
    ack_dup = svc.ack_candles(
        pairs,
        ack_token="batch-1",
        now_ist=datetime(2026, 12, 15, 16, 1),
        include_status=False,
    )
    assert ack_dup["acked_count"] == 0
    assert ack_dup["remaining_unacked"] == 30
    monkeypatch.undo()

    st_mid = svc.status(now_ist=datetime(2026, 12, 15, 16, 2))
    assert st_mid["total_rows"] == 50
    assert st_mid["acked_rows"] == 20
    assert st_mid["unacked_rows"] == 30
    assert st_mid["live_unacked_rows"] == 30

    rest = svc.pull_candles(limit=1500, include_status=False)["candles"]
    assert len(rest) == 30
    rest_pairs = [(c["symbol"], c["candle_time"]) for c in rest]
    ack2 = svc.ack_candles(
        rest_pairs,
        ack_token="batch-2",
        now_ist=datetime(2026, 12, 15, 16, 3),
        include_status=True,
    )
    assert ack2["acked_count"] == 30
    assert ack2["remaining_unacked"] == 0
    assert ack2["status"]["unacked_rows"] == 0
    assert ack2["status"]["acked_rows"] == 50

    con = sqlite3.connect(str(svc._db_path))
    try:
        counts = con.execute(
            "SELECT COUNT(*), SUM(ack_at IS NULL), SUM(ack_at IS NOT NULL) FROM candle_buffer"
        ).fetchone()
        dups = con.execute(
            "SELECT COUNT(*) FROM (SELECT symbol, candle_time, interval, COUNT(*) c "
            "FROM candle_buffer GROUP BY 1,2,3 HAVING c > 1)"
        ).fetchone()[0]
        integrity = con.execute("PRAGMA integrity_check").fetchone()[0]
        tokens = con.execute(
            "SELECT DISTINCT ack_token FROM candle_buffer ORDER BY ack_token"
        ).fetchall()
    finally:
        con.close()
    assert counts == (50, 0, 50)
    assert dups == 0
    assert integrity == "ok"
    assert tokens == [("batch-1",), ("batch-2",)]


def test_health_snapshot_uses_live_unacked_and_reports_legacy_separately(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "data"
    _write_universes(data_dir, ["KEC"])
    health = CandleDataHealthService(data_dir)

    legacy_only = {
        "state": "HEALTHY",
        "storage_blocked": False,
        "unacked_rows": 5,
        "live_unacked_rows": 0,
        "legacy_unacked_rows": 5,
        "oldest_unacked": "2026-12-08 09:15:00",
        "oldest_live_unacked": None,
        "oldest_legacy_unacked": "2026-12-08 09:15:00",
        "sync_lag_seconds": 0,
        "legacy_sync_lag_seconds": 500000,
        "broker_available": True,
        "alerts": [],
    }
    snap_legacy = health.build_health_snapshot(
        now_ist=datetime(2026, 12, 15, 16, 0),
        ec2_status=legacy_only,
        broker_connected=True,
    )
    assert snap_legacy["ec2_unacked_rows"] == 0
    assert snap_legacy["ec2_live_unacked_rows"] == 0
    assert snap_legacy["ec2_legacy_unacked_rows"] == 5
    assert snap_legacy["ec2_total_unacked_rows"] == 5
    assert snap_legacy["oldest_unacked"] == ""
    assert snap_legacy["oldest_legacy_unacked"] == "2026-12-08 09:15:00"
    assert snap_legacy["overall_state"] != "CATCHING_UP"
    assert "Legacy: 5" in snap_legacy["ec2_buffer_summary"]
    assert snap_legacy["stages"][1]["legacy_pending"] == 5

    live_and_legacy = {
        **legacy_only,
        "unacked_rows": 8,
        "live_unacked_rows": 3,
        "oldest_live_unacked": "2026-12-15 09:15:00",
        "sync_lag_seconds": 600,
    }
    snap_live = health.build_health_snapshot(
        now_ist=datetime(2026, 12, 15, 16, 0),
        ec2_status=live_and_legacy,
        broker_connected=True,
    )
    assert snap_live["ec2_unacked_rows"] == 3
    assert snap_live["ec2_live_unacked_rows"] == 3
    assert snap_live["ec2_legacy_unacked_rows"] == 5
    assert snap_live["ec2_total_unacked_rows"] == 8
    assert snap_live["oldest_unacked"] == "2026-12-15 09:15:00"
    assert snap_live["overall_state"] == "CATCHING_UP"
    assert snap_live["zero_gaps_verified"] is False

    recovery = build_recovery_health_snapshot(
        data_dir, ec2_status=live_and_legacy, collector_status={}
    )
    assert recovery["ec2_live_unacked_rows"] == 3
    assert recovery["ec2_legacy_unacked_rows"] == 5
    assert recovery["oldest_unacked_candle"] == "2026-12-15 09:15:00"


def test_sync_client_uses_lightweight_pull_ack_and_one_final_status_refresh(
    tmp_path: Path,
) -> None:
    ec2_dir = tmp_path / "ec2"
    pc_dir = tmp_path / "pc"
    pc_dir.mkdir()
    ec2 = EC2CandleBufferService(
        ec2_dir,
        broker_status_fn=lambda: (True, "fyers"),
        disk_usage_fn=lambda _p: (10 * 1024**3, 1 * 1024**3, 9 * 1024**3),
        retry_delay_s=0.0,
    )
    ec2.set_subscription(["KEC"], source="test")
    ec2.ingest_closed_15m_bars(
        "KEC",
        [
            ("2026-12-15 09:15:00", 500.0, 505.0, 499.0, 503.0, 100),
            ("2026-12-15 09:30:00", 503.0, 506.0, 501.0, 504.0, 120),
            ("2026-12-15 09:45:00", 504.0, 507.0, 502.0, 505.0, 130),
        ],
        now_ist=datetime(2026, 12, 15, 10, 0),
    )
    client = _RecordingBufferClient(ec2)
    sync_svc = CandleCollectorSyncService(
        pc_dir, buffer_client=client, backfill_lookback_days=1, retry_delay_s=0.0
    )
    res = sync_svc.recover_symbols(["KEC"], now_ist=datetime(2026, 12, 15, 16, 0))
    assert res["written_local"] == 3
    assert res["acked_to_ec2"] == 3
    assert client.pull_include_status == [False]
    assert client.ack_include_status == [False]
    # Initial status + single post-drain refresh (instead of status on every batch).
    assert client.status_calls == 2
    assert ec2.status()["unacked_rows"] == 0
    assert res["ec2_buffer_health"]["unacked_rows"] == 0

    con = sqlite3.connect(str(pc_dir / "KEC.db"))
    try:
        local_count = con.execute("SELECT COUNT(*) FROM ohlcv").fetchone()[0]
    finally:
        con.close()
    assert local_count == 3


def test_buffer_schema_migrates_old_unacked_index(tmp_path: Path) -> None:
    buf_dir = tmp_path / "buf"
    buf_dir.mkdir()
    con = sqlite3.connect(str(buf_dir / "candle_buffer.db"))
    try:
        con.executescript(
            "CREATE TABLE candle_buffer ("
            "symbol TEXT NOT NULL, candle_time TEXT NOT NULL, "
            "interval TEXT NOT NULL DEFAULT '15m', open REAL NOT NULL, "
            "high REAL NOT NULL, low REAL NOT NULL, close REAL NOT NULL, "
            "volume INTEGER NOT NULL, source TEXT NOT NULL DEFAULT 'fyers', "
            "collected_at TEXT NOT NULL, ack_at TEXT, "
            "ack_token TEXT NOT NULL DEFAULT '', "
            "PRIMARY KEY (symbol, candle_time, interval));"
            "CREATE INDEX idx_buf_unacked ON candle_buffer (ack_at, symbol, candle_time);"
        )
        con.commit()
    finally:
        con.close()

    EC2CandleBufferService(buf_dir)
    con = sqlite3.connect(str(buf_dir / "candle_buffer.db"))
    try:
        indexes = {
            str(r[0])
            for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='candle_buffer'"
            ).fetchall()
        }
    finally:
        con.close()
    assert "idx_buf_unacked" not in indexes
    assert "idx_buf_unacked_v2" in indexes
    assert "idx_buf_unacked_order" in indexes
