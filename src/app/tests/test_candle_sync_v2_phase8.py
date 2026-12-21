"""Phase 6/8 offline tests for event-driven EC2->local candle sync v2.

All tests use isolated temporary directories and in-process mocked services;
no production DB, EC2, broker, network, or UI is touched.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from app.services.candle_sync_retention import (
    RetentionDeletionDisabled,
    evaluate_retention_dry_run,
    execute_retention_deletion,
)
from app.services.candle_sync_v2_service import CandleSyncV2Service
from app.services.candle_sync_v2_state import (
    CandleSyncV2State,
    candle_sync_v2_enabled,
    sync_worker_lock,
    try_acquire_sync_worker_lock,
)
from app.services.candle_sync_v2_writer import CandleSyncV2Writer
from app.services.ec2_candle_buffer_service import EC2CandleBufferService
from data.candle_store import store_path


def _write_universes(data_dir: Path, symbols: Sequence[str]) -> None:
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


def _bar(stamp: str, price: float = 100.0, vol: int = 1000) -> dict[str, Any]:
    return {
        "candle_time": stamp,
        "open": price,
        "high": price + 1.0,
        "low": price - 1.0,
        "close": price + 0.5,
        "volume": vol,
    }


def _ingest(
    svc: EC2CandleBufferService,
    symbol: str,
    rows: Sequence[dict[str, Any]],
    *,
    now: datetime,
) -> dict[str, Any]:
    return svc.ingest_closed_15m_bars(symbol, rows, now_ist=now)


class _InProcessV2Client:
    """Mock transport bridging v2 service to an in-process EC2 buffer service."""

    def __init__(self, svc_getter: Callable[[], EC2CandleBufferService]) -> None:
        self._get = svc_getter
        self.fail_ack_times = 0
        self.fail_ack_after_server = 0
        self.fail_pull_times = 0
        self.ack_calls = 0
        self.pull_calls = 0
        self.pull_payload_bytes = 0
        self.partial_ack_once = False
        self.partial_ack_reason = "stale_revision"
        self.reject_ack_permanently = False
        self.lease_busy_times = 0
        self.closed = False

    def status(self) -> dict[str, Any]:
        return {"ok": True, "status": self._get().status()}

    def delta_status(self) -> dict[str, Any]:
        return self._get().delta_status()

    def pull_delta(
        self,
        *,
        symbols: list[str] | None = None,
        cursors: dict[str, int] | None = None,
        limit: int = 1500,
        include_pending: bool = True,
        include_status: bool = True,
    ) -> dict[str, Any]:
        self.pull_calls += 1
        if self.fail_pull_times > 0:
            self.fail_pull_times -= 1
            raise ConnectionError("Simulated pull network failure")
        res = self._get().pull_delta(
            symbols=symbols,
            cursors=cursors,
            limit=limit,
            include_pending=include_pending,
            include_status=include_status,
        )
        self.pull_payload_bytes += len(
            json.dumps(res.get("candles") or [], separators=(",", ":")).encode("utf-8")
        )
        return res

    def pull_candles(self, **kwargs: Any) -> dict[str, Any]:
        return self._get().pull_candles(**kwargs)

    def ack_candles(self, pairs: Sequence[Any], **kwargs: Any) -> dict[str, Any]:
        return self._get().ack_candles(pairs, **kwargs)

    def reconcile_delta(
        self,
        *,
        symbols: list[str] | None = None,
        limit: int = 1500,
        include_status: bool = True,
    ) -> dict[str, Any]:
        return self._get().reconcile_delta(
            symbols=symbols, limit=limit, include_status=include_status
        )

    def ack_delta(
        self,
        *,
        batch_id: str,
        items: list[dict[str, Any]],
        digest: str = "",
        consumer_id: str = "",
        ack_token: str = "",
        include_status: bool = False,
    ) -> dict[str, Any]:
        self.ack_calls += 1
        if self.reject_ack_permanently:
            return {
                "ok": False,
                "rejected": True,
                "error": "permanent_rejection",
                "batch_id": batch_id,
                "acked_count": 0,
                "rejected_count": len(items),
            }
        if self.fail_ack_times > 0:
            self.fail_ack_times -= 1
            raise ConnectionError("Simulated ACK network failure")
        if self.partial_ack_once and len(items) >= 2:
            self.partial_ack_once = False
            accepted = items[:1]
            rejected = items[1:]
            res = self._get().ack_delta(
                batch_id=f"{batch_id}-accepted",
                items=accepted,
                digest="",
                consumer_id=consumer_id,
                ack_token=ack_token,
                include_status=False,
            )
            assert res["ok"] is True
            return {
                "ok": True,
                "batch_id": batch_id,
                "digest": "",
                "acked_count": res.get("acked_count", 0),
                "already_acked_count": res.get("already_acked_count", 0),
                "rejected_count": len(rejected),
                "rejected": [
                    {
                        "symbol": i["symbol"],
                        "candle_time": i["candle_time"],
                        "revision": i.get("revision", 1),
                        "reason": self.partial_ack_reason,
                    }
                    for i in rejected
                ],
                "remaining_unacked": res.get("remaining_unacked", 0),
            }
        res = self._get().ack_delta(
            batch_id=batch_id,
            items=items,
            digest=digest,
            consumer_id=consumer_id,
            ack_token=ack_token,
            include_status=include_status,
        )
        if self.fail_ack_after_server > 0:
            self.fail_ack_after_server -= 1
            raise ConnectionError("Simulated lost ACK response after server commit")
        return res

    def wait_for_delta(
        self,
        *,
        symbols: list[str] | None = None,
        cursors: dict[str, int] | None = None,
        timeout_s: float = 5.0,
    ) -> dict[str, Any]:
        return self._get().wait_for_delta(symbols=symbols, cursors=cursors, timeout_s=timeout_s)

    def acquire_worker_lease(
        self, *, consumer_id: str, mode: str = "v2", lease_seconds: int = 90
    ) -> dict[str, Any]:
        if self.lease_busy_times > 0:
            self.lease_busy_times -= 1
            return {
                "ok": False,
                "acquired": False,
                "busy": True,
                "holder": {"consumer_id": "other", "mode": "old"},
            }
        return self._get().acquire_worker_lease(
            consumer_id=consumer_id, mode=mode, lease_seconds=lease_seconds
        )

    def release_worker_lease(self, *, consumer_id: str) -> dict[str, Any]:
        return self._get().release_worker_lease(consumer_id=consumer_id)

    def retention_dry_run(
        self, *, warmup_days: int = 30, retention_days: int = 7
    ) -> dict[str, Any]:
        return self._get().retention_dry_run(warmup_days=warmup_days, retention_days=retention_days)

    def close(self) -> None:
        self.closed = True


def _make_env(tmp_path: Path, symbols: Sequence[str]) -> tuple[Path, Path]:
    pc_dir = tmp_path / "pc"
    ec2_dir = tmp_path / "ec2"
    pc_dir.mkdir()
    ec2_dir.mkdir()
    _write_universes(pc_dir, symbols)
    return pc_dir, ec2_dir


def _local_rows(pc_dir: Path, symbol: str) -> list[tuple[Any, ...]]:
    db_path = store_path(pc_dir, symbol)
    if not db_path.is_file():
        return []
    con = sqlite3.connect(str(db_path))
    try:
        return con.execute(
            "SELECT candle_time, open, high, low, close, volume FROM ohlcv ORDER BY candle_time"
        ).fetchall()
    finally:
        con.close()


def _make_ec2(ec2_dir: Path, symbols: Sequence[str]) -> EC2CandleBufferService:
    svc = EC2CandleBufferService(
        ec2_dir,
        broker_status_fn=lambda: (True, "fyers"),
        disk_usage_fn=lambda _p: (10 * 1024**3, 1 * 1024**3, 9 * 1024**3),
        retry_delay_s=0.0,
    )
    svc.set_subscription(list(symbols), source="test")
    return svc


def test_feature_flag_default_off_and_shared_worker_lock(tmp_path: Path) -> None:
    assert candle_sync_v2_enabled({}) is False
    assert candle_sync_v2_enabled({"VAYREN_CANDLE_SYNC_V2": "0"}) is False
    assert candle_sync_v2_enabled({"VAYREN_CANDLE_SYNC_V2": "1"}) is True

    data_dir = tmp_path / "data"
    lock1 = try_acquire_sync_worker_lock(data_dir, owner="old")
    assert lock1 is not None
    try:
        assert try_acquire_sync_worker_lock(data_dir, owner="v2") is None
    finally:
        lock1.release()
    lock2 = try_acquire_sync_worker_lock(data_dir, owner="v2")
    assert lock2 is not None
    lock2.release()
    with sync_worker_lock(data_dir, owner="test"):
        assert try_acquire_sync_worker_lock(data_dir, owner="other") is None


def test_ec2_delta_events_revisions_conflicts_and_cursor_collapse(tmp_path: Path) -> None:
    ec2_dir = tmp_path / "ec2"
    svc = _make_ec2(ec2_dir, ["KEC"])
    now = datetime(2026, 12, 15, 10, 5)
    r1 = _ingest(svc, "KEC", [_bar("2026-12-15 09:15:00", 100.0)], now=now)
    assert r1["inserted"] == 1 and r1["events_created"] == 1
    # Identical re-ingest creates no duplicate row/event.
    r_same = _ingest(svc, "KEC", [_bar("2026-12-15 09:15:00", 100.0)], now=now)
    assert r_same["inserted"] == 0 and r_same["events_created"] == 0
    # Unacked revision updates row and emits revised event; pull collapses to latest.
    r2 = _ingest(svc, "KEC", [_bar("2026-12-15 09:15:00", 101.0)], now=now)
    assert r2["revised"] == 1 and r2["events_created"] == 1
    r3 = _ingest(svc, "KEC", [_bar("2026-12-15 09:15:00", 102.0)], now=now)
    assert r3["revised"] == 1 and r3["events_created"] == 1
    pulled = svc.pull_delta(symbols=["KEC"], cursors={"KEC": 0}, limit=100)
    assert len(pulled["candles"]) == 1
    row = pulled["candles"][0]
    assert row["revision"] == 3
    assert row["open"] == 102.0
    assert row["event_id"] == pulled["max_event_id_by_symbol"]["KEC"]
    assert pulled["has_more"] is False
    # Next pull from the new cursor returns nothing.
    pulled2 = svc.pull_delta(
        symbols=["KEC"],
        cursors=pulled["max_event_id_by_symbol"],
        limit=100,
        include_pending=False,
    )
    assert pulled2["candles"] == []
    # ACK revision 3; conflict after ACK is marked, never overwrites verified row.
    ack = svc.ack_delta(
        batch_id="b-rev3",
        items=[
            {
                "symbol": "KEC",
                "candle_time": "2026-12-15 09:15:00",
                "revision": 3,
                "event_id": row["event_id"],
            }
        ],
    )
    assert ack["ok"] is True and ack["acked_count"] == 1
    conflict = _ingest(svc, "KEC", [_bar("2026-12-15 09:15:00", 999.0)], now=now)
    assert conflict["revised"] == 0 and conflict["conflicts"] == 1
    st = svc.status()
    assert st["unacked_rows"] == 0
    con = sqlite3.connect(str(svc._db_path))
    try:
        stored = con.execute(
            "SELECT open FROM candle_buffer "
            "WHERE symbol='KEC' AND candle_time='2026-12-15 09:15:00'"
        ).fetchone()
        marks = con.execute("SELECT COUNT(*) FROM candle_conflict_marks").fetchone()[0]
    finally:
        con.close()
    assert stored == (102.0,)
    assert marks == 1


def test_ack_delta_idempotent_digest_and_stale_revision_rejection(tmp_path: Path) -> None:
    ec2_dir = tmp_path / "ec2"
    svc = _make_ec2(ec2_dir, ["KEC"])
    now = datetime(2026, 12, 15, 10, 5)
    _ingest(svc, "KEC", [_bar("2026-12-15 09:15:00")], now=now)
    pulled = svc.pull_delta(symbols=["KEC"], cursors={"KEC": 0})
    row = pulled["candles"][0]
    items = [
        {
            "symbol": "KEC",
            "candle_time": row["candle_time"],
            "revision": 1,
            "event_id": row["event_id"],
        }
    ]
    digest = svc._delta_batch_digest(items)
    bad = svc.ack_delta(batch_id="b1", items=items, digest="wrong")
    assert bad["ok"] is False and bad["error"] == "digest_mismatch"
    assert svc.status()["unacked_rows"] == 1
    stale = svc.ack_delta(
        batch_id="b-stale",
        items=[{**items[0], "revision": 0, "event_id": 0}],
    )
    assert stale["ok"] is True
    assert stale["acked_count"] == 0
    assert stale["rejected_count"] == 1
    assert stale["rejected"][0]["reason"] == "stale_revision"
    assert svc.status()["unacked_rows"] == 1
    first = svc.ack_delta(batch_id="b-ok", items=items, digest=digest)
    assert first["ok"] is True and first["acked_count"] == 1
    replay = svc.ack_delta(batch_id="b-ok", items=items, digest=digest)
    assert replay["ok"] is True and replay.get("idempotent_replay") is True
    assert replay["acked_count"] == 1
    conflict = svc.ack_delta(batch_id="b-ok", items=items, digest="different")
    assert conflict["ok"] is False
    assert conflict["error"] == "batch_id_conflict_digest_mismatch"
    assert svc.status()["unacked_rows"] == 0
    # Replaying same batch with different payload under same batch id is rejected.
    other = [
        {
            "symbol": "KEC",
            "candle_time": "2026-12-15 09:30:00",
            "revision": 1,
            "event_id": 1,
        }
    ]
    conflict2 = svc.ack_delta(batch_id="b-ok", items=other, digest=svc._delta_batch_digest(other))
    assert conflict2["ok"] is False


def test_wait_for_delta_wakes_on_new_event_and_times_out(tmp_path: Path) -> None:
    ec2_dir = tmp_path / "ec2"
    svc = _make_ec2(ec2_dir, ["KEC"])
    now = datetime(2026, 12, 15, 10, 5)
    result: dict[str, Any] = {}

    def _wait() -> None:
        result.update(svc.wait_for_delta(symbols=["KEC"], cursors={"KEC": 0}, timeout_s=3.0))

    th = threading.Thread(target=_wait)
    th.start()
    time.sleep(0.15)
    _ingest(svc, "KEC", [_bar("2026-12-15 09:15:00")], now=now)
    th.join(timeout=3.0)
    assert not th.is_alive()
    assert result.get("woke") is True
    # Cursor is now past the event -> timeout.
    cursor = svc.pull_delta(symbols=["KEC"], cursors={"KEC": 0})["max_event_id_by_symbol"]
    timed_out = svc.wait_for_delta(symbols=["KEC"], cursors=cursor, timeout_s=0.15)
    assert timed_out["ok"] is True and timed_out["woke"] is False


def test_worker_lease_single_active_and_restart_persistence(tmp_path: Path) -> None:
    ec2_dir = tmp_path / "ec2"
    svc = _make_ec2(ec2_dir, ["KEC"])
    t0 = datetime(2026, 12, 15, 10, 0)
    a = svc.acquire_worker_lease(consumer_id="pc-a", mode="v2", lease_seconds=60, now_ist=t0)
    assert a["acquired"] is True
    b = svc.acquire_worker_lease(consumer_id="pc-b", mode="old", lease_seconds=60, now_ist=t0)
    assert b["acquired"] is False and b["busy"] is True
    # Same consumer renews.
    a2 = svc.acquire_worker_lease(consumer_id="pc-a", mode="v2", lease_seconds=90, now_ist=t0)
    assert a2["acquired"] is True
    # Simulate EC2 restart: lease persists; release lets another worker acquire.
    svc2 = EC2CandleBufferService(ec2_dir, broker_status_fn=lambda: (True, "fyers"))
    still_busy = svc2.acquire_worker_lease(
        consumer_id="pc-b", mode="old", lease_seconds=60, now_ist=t0
    )
    assert still_busy["acquired"] is False
    assert svc2.release_worker_lease(consumer_id="pc-a")["released"] is True
    ok_b = svc2.acquire_worker_lease(consumer_id="pc-b", mode="old", lease_seconds=60, now_ist=t0)
    assert ok_b["acquired"] is True
    # Expired lease can be taken by another consumer later.
    later = t0.replace(minute=5)
    ok_c = svc2.acquire_worker_lease(consumer_id="pc-c", mode="v2", lease_seconds=60, now_ist=later)
    assert ok_c["acquired"] is True


def test_retention_dry_run_reports_and_never_deletes(tmp_path: Path) -> None:
    ec2_dir = tmp_path / "ec2"
    svc = _make_ec2(ec2_dir, ["KEC"])
    now = datetime(2026, 12, 15, 10, 5)
    _ingest(svc, "KEC", [_bar("2026-12-15 09:15:00")], now=now)
    _ingest(svc, "OLD1", [_bar("2026-12-08 09:15:00", 40.0)], now=now)
    _ingest(svc, "OLD2", [_bar("2026-12-08 09:15:00", 50.0)], now=now)
    _ingest(svc, "OLD3", [_bar("2026-12-08 09:15:00", 60.0)], now=now)

    def _pull_and_ack(sym: str, batch: str) -> None:
        pulled = svc.pull_delta(symbols=[sym], cursors={sym: 0})
        row = pulled["candles"][0]
        res = svc.ack_delta(
            batch_id=batch,
            items=[
                {
                    "symbol": sym,
                    "candle_time": row["candle_time"],
                    "revision": 1,
                    "event_id": row["event_id"],
                }
            ],
        )
        assert res["ok"] is True and res["acked_count"] == 1

    _pull_and_ack("KEC", "ret-ack-kec")
    _pull_and_ack("OLD1", "ret-ack-old1")
    _pull_and_ack("OLD2", "ret-ack-old2")
    # Revise already-ACKed OLD2 -> conflict mark (kept existing, revision pending).
    _ingest(svc, "OLD2", [_bar("2026-12-08 09:15:00", 55.0)], now=now)
    # Revise unacked OLD3 -> pending revised event/revision.
    _ingest(svc, "OLD3", [_bar("2026-12-08 09:15:00", 65.0)], now=now)
    before = (
        sqlite3.connect(str(svc._db_path))
        .execute("SELECT COUNT(*), SUM(ack_at IS NOT NULL) FROM candle_buffer")
        .fetchone()
    )
    report = evaluate_retention_dry_run(
        svc._db_path,
        live_symbols=["KEC"],
        now_ist=datetime(2026, 12, 16, 10, 0),
    )
    assert report["dry_run"] is True
    assert report["deletion_enabled"] is False
    assert report["deletion_performed"] is False
    assert report["total_rows"] == 4
    assert report["acked_rows"] == 3
    assert report["unacked_rows"] == 1
    assert report["existing_acked_protected_rows"] == 3
    assert report["protected_rows"] >= 3
    assert report["eligible_rows"] == 0
    assert report["potential_eligible_if_separately_authorized_rows"] >= 1
    assert report["conflict_mark_count"] >= 1
    assert report["pending_revision_count"] >= 1
    with pytest.raises(RetentionDeletionDisabled):
        execute_retention_deletion(svc._db_path)
    after = (
        sqlite3.connect(str(svc._db_path))
        .execute("SELECT COUNT(*), SUM(ack_at IS NOT NULL) FROM candle_buffer")
        .fetchone()
    )
    assert before == after == (4, 3)
    # Storage pressure also never deletes; reports candidates only.
    pressure = EC2CandleBufferService(
        ec2_dir,
        broker_status_fn=lambda: (True, "fyers"),
        disk_usage_fn=lambda _p: (10 * 1024**3, 1 * 1024**3, 512 * 1024**2),
        soft_limit_bytes=1024,
        hard_limit_bytes=2048,
        min_free_disk_bytes=2 * 1024**3,
        ack_retention_hours=0,
        retry_delay_s=0.0,
    )
    st = pressure.status(now_ist=datetime(2026, 12, 16, 10, 0))
    assert st["pruned_acked_rows"] == 0
    assert st["retention_deletion_enabled"] is False
    assert st["retention_candidate_rows"] == 3
    assert pressure.status()["total_rows"] == 4


def test_v2_sync_happy_path_verify_ack_and_zero_volume(tmp_path: Path) -> None:
    pc_dir, ec2_dir = _make_env(tmp_path, ["KEC"])
    ec2 = _make_ec2(ec2_dir, ["KEC"])
    now = datetime(2026, 12, 15, 10, 5)
    _ingest(
        ec2,
        "KEC",
        [
            _bar("2026-12-15 09:15:00", 100.0, 1000),
            _bar("2026-12-15 09:30:00", 101.0, 0),
        ],
        now=now,
    )
    client = _InProcessV2Client(lambda: ec2)
    svc = CandleSyncV2Service(pc_dir, buffer_client=client)
    rep = svc.sync_once(now_ist=now)
    assert rep["ok"] is True
    assert rep["collector_health"] == "HEALTHY"
    assert rep["complete"] is True
    assert rep["inserted_from_delta"] == 2
    assert rep["verified_rows"] == 2
    assert rep["acked_rows"] == 2
    rows = _local_rows(pc_dir, "KEC")
    assert len(rows) == 2
    assert rows[1][0] == "2026-12-15 09:30:00"
    assert rows[1][5] == 0  # zero-volume preserved exactly
    assert ec2.status()["unacked_rows"] == 0
    state = CandleSyncV2State(pc_dir)
    cp = state.get_checkpoint("KEC")
    assert cp["last_event_id"] > 0
    assert cp["identity_valid"] is True
    assert cp["db_identity"] != ""
    assert state.snapshot()["pending_by_state"].get("ACKED") == 2
    assert ec2.delta_status()["event_count"] == 2
    # Repeat sync: idempotent, no duplicate rows/events/ACKs.
    rep2 = svc.sync_once(now_ist=now)
    assert rep2["inserted_from_delta"] == 0
    assert rep2["acked_rows"] == 0
    assert len(_local_rows(pc_dir, "KEC")) == 2
    assert ec2.delta_status()["event_count"] == 2
    assert rep2["collector_health"] == "HEALTHY"
    svc.close()


def test_v2_offline_reconnect_drains_without_duplicates(tmp_path: Path) -> None:
    pc_dir, ec2_dir = _make_env(tmp_path, ["KEC", "ZEEL"])
    ec2 = _make_ec2(ec2_dir, ["KEC", "ZEEL"])
    now = datetime(2026, 12, 15, 10, 5)
    _ingest(ec2, "KEC", [_bar("2026-12-15 09:15:00", 100.0)], now=now)
    _ingest(ec2, "ZEEL", [_bar("2026-12-15 09:15:00", 200.0)], now=now)
    client = _InProcessV2Client(lambda: ec2)
    client.fail_pull_times = 1
    svc = CandleSyncV2Service(pc_dir, buffer_client=client)
    offline = svc.sync_once(now_ist=now)
    assert offline["collector_health"] in ("OFFLINE", "DEGRADED")
    assert ec2.status()["unacked_rows"] == 2
    # PC reconnects later after more candles were collected while offline.
    later = datetime(2026, 12, 15, 10, 20)
    _ingest(ec2, "KEC", [_bar("2026-12-15 09:30:00", 101.0)], now=later)
    _ingest(ec2, "ZEEL", [_bar("2026-12-15 09:30:00", 201.0)], now=later)
    rep = svc.sync_once(now_ist=later)
    assert rep["ok"] is True
    assert rep["complete"] is True
    assert rep["inserted_from_delta"] == 4
    assert rep["acked_rows"] == 4
    assert ec2.status()["unacked_rows"] == 0
    assert len(_local_rows(pc_dir, "KEC")) == 2
    assert len(_local_rows(pc_dir, "ZEEL")) == 2
    # Retry after complete drain does not duplicate.
    rep2 = svc.sync_once(now_ist=later)
    assert rep2["inserted_from_delta"] == 0
    assert rep2["acked_rows"] == 0
    assert len(_local_rows(pc_dir, "KEC")) == 2
    svc.close()


def test_v2_ack_lost_after_server_commit_retries_idempotently(tmp_path: Path) -> None:
    pc_dir, ec2_dir = _make_env(tmp_path, ["KEC"])
    ec2 = _make_ec2(ec2_dir, ["KEC"])
    now = datetime(2026, 12, 15, 10, 5)
    _ingest(ec2, "KEC", [_bar("2026-12-15 09:15:00")], now=now)
    client = _InProcessV2Client(lambda: ec2)
    client.fail_ack_after_server = 1
    svc = CandleSyncV2Service(pc_dir, buffer_client=client)
    rep1 = svc.sync_once(now_ist=now)
    assert rep1["inserted_from_delta"] == 1
    assert rep1["acked_rows"] == 0
    assert "lost ack" in rep1["last_error"].lower()
    # Server committed ACK before response was lost; local outbox still pending.
    assert ec2.status()["unacked_rows"] == 0
    state = CandleSyncV2State(pc_dir)
    assert state.snapshot()["ack_outbox_pending"] == 1
    pending = state.get_pending("KEC", "2026-12-15 09:15:00")
    assert pending is not None and pending["state"] == "VERIFIED"
    rep2 = svc.sync_once(now_ist=now)
    assert rep2["ok"] is True
    assert rep2["acked_rows"] == 1
    assert state.snapshot()["ack_outbox_pending"] == 0
    pending = state.get_pending("KEC", "2026-12-15 09:15:00")
    assert pending is not None and pending["state"] == "ACKED"
    assert len(_local_rows(pc_dir, "KEC")) == 1
    assert rep2["collector_health"] == "HEALTHY"
    svc.close()


def test_v2_crash_before_commit_does_not_ack_then_recovers(tmp_path: Path) -> None:
    pc_dir, ec2_dir = _make_env(tmp_path, ["KEC"])
    ec2 = _make_ec2(ec2_dir, ["KEC"])
    now = datetime(2026, 12, 15, 10, 5)
    _ingest(ec2, "KEC", [_bar("2026-12-15 09:15:00")], now=now)
    crash = {"armed": True}

    def hook(stage: str, _payload: Mapping[str, Any]) -> None:
        if stage == "before_commit" and crash["armed"]:
            raise RuntimeError("Simulated crash during DB commit")

    writer = CandleSyncV2Writer(pc_dir, fault_hook=hook)
    client = _InProcessV2Client(lambda: ec2)
    svc = CandleSyncV2Service(pc_dir, buffer_client=client, writer=writer)
    rep1 = svc.sync_once(now_ist=now)
    assert rep1["inserted_from_delta"] == 0
    assert rep1["acked_rows"] == 0
    assert _local_rows(pc_dir, "KEC") == []
    assert ec2.status()["unacked_rows"] == 1
    state = CandleSyncV2State(pc_dir)
    pending = state.get_pending("KEC", "2026-12-15 09:15:00")
    assert pending is not None and pending["state"] == "PENDING"
    crash["armed"] = False
    rep2 = svc.sync_once(now_ist=now)
    assert rep2["ok"] is True
    assert rep2["inserted_from_delta"] == 1
    assert rep2["acked_rows"] == 1
    assert ec2.status()["unacked_rows"] == 0
    assert len(_local_rows(pc_dir, "KEC")) == 1
    svc.close()


def test_v2_crash_after_commit_before_ack_verifies_and_acks_next_cycle(
    tmp_path: Path,
) -> None:
    pc_dir, ec2_dir = _make_env(tmp_path, ["KEC"])
    ec2 = _make_ec2(ec2_dir, ["KEC"])
    now = datetime(2026, 12, 15, 10, 5)
    _ingest(ec2, "KEC", [_bar("2026-12-15 09:15:00")], now=now)
    crash = {"armed": True}

    def hook(stage: str, _payload: Mapping[str, Any]) -> None:
        if stage == "after_commit" and crash["armed"]:
            raise RuntimeError("Simulated crash after commit before ACK")

    writer = CandleSyncV2Writer(pc_dir, fault_hook=hook)
    client = _InProcessV2Client(lambda: ec2)
    svc = CandleSyncV2Service(pc_dir, buffer_client=client, writer=writer)
    rep1 = svc.sync_once(now_ist=now)
    assert rep1["acked_rows"] == 0
    # Durable local row exists even though the cycle errored before ACK.
    assert len(_local_rows(pc_dir, "KEC")) == 1
    assert ec2.status()["unacked_rows"] == 1
    state = CandleSyncV2State(pc_dir)
    pending = state.get_pending("KEC", "2026-12-15 09:15:00")
    assert pending is not None and pending["state"] == "PENDING"
    crash["armed"] = False
    rep2 = svc.sync_once(now_ist=now)
    assert rep2["ok"] is True
    assert rep2["inserted_from_delta"] == 0
    assert rep2["verified_rows"] == 1
    assert rep2["acked_rows"] == 1
    assert ec2.status()["unacked_rows"] == 0
    assert len(_local_rows(pc_dir, "KEC")) == 1
    pending = state.get_pending("KEC", "2026-12-15 09:15:00")
    assert pending is not None and pending["state"] == "ACKED"
    svc.close()


def test_v2_partial_ack_marks_rejected_conflict_never_verified(tmp_path: Path) -> None:
    pc_dir, ec2_dir = _make_env(tmp_path, ["KEC"])
    ec2 = _make_ec2(ec2_dir, ["KEC"])
    now = datetime(2026, 12, 15, 10, 5)
    _ingest(
        ec2,
        "KEC",
        [
            _bar("2026-12-15 09:15:00", 100.0),
            _bar("2026-12-15 09:30:00", 101.0),
        ],
        now=now,
    )
    client = _InProcessV2Client(lambda: ec2)
    client.partial_ack_once = True
    svc = CandleSyncV2Service(pc_dir, buffer_client=client)
    rep = svc.sync_once(now_ist=now)
    assert rep["inserted_from_delta"] == 2
    assert rep["acked_rows"] == 1
    assert rep["ack_rejected_rows"] == 1
    assert rep["collector_health"] == "DEGRADED"
    state = CandleSyncV2State(pc_dir)
    states = {r["candle_time"]: r["state"] for r in state.list_pending(symbol="KEC")}
    assert states["2026-12-15 09:15:00"] == "ACKED"
    assert states["2026-12-15 09:30:00"] == "CONFLICT"
    assert ec2.status()["unacked_rows"] == 1
    # Rejected candle is never silently marked verified/acked and not re-ACKed.
    rep2 = svc.sync_once(now_ist=now)
    assert ec2.status()["unacked_rows"] == 1
    pending = state.get_pending("KEC", "2026-12-15 09:30:00")
    assert pending is not None and pending["state"] == "CONFLICT"
    assert rep2["conflict_rows"] == 0
    svc.close()


def test_v2_conflicting_local_candle_kept_and_never_acked(tmp_path: Path) -> None:
    pc_dir, ec2_dir = _make_env(tmp_path, ["KEC"])
    ec2 = _make_ec2(ec2_dir, ["KEC"])
    now = datetime(2026, 12, 15, 10, 5)
    _ingest(ec2, "KEC", [_bar("2026-12-15 09:15:00", 100.0)], now=now)
    # Pre-existing verified local candle differs: must be kept, not overwritten.
    local_db = store_path(pc_dir, "KEC")
    local_db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(local_db))
    try:
        con.execute(
            "CREATE TABLE IF NOT EXISTS ohlcv(candle_time TEXT PRIMARY KEY, open REAL, "
            "high REAL, low REAL, close REAL, volume INTEGER)"
        )
        con.execute(
            "CREATE TABLE IF NOT EXISTS history_boundaries ("
            "boundary_type TEXT PRIMARY KEY, boundary_date TEXT NOT NULL, "
            "verified INTEGER NOT NULL DEFAULT 1, verified_at TEXT NOT NULL)"
        )
        con.execute(
            "INSERT OR IGNORE INTO history_boundaries VALUES "
            "('CHECKPOINT_15m', 'base_15m', 1, '2026-12-14T15:30:00')"
        )
        con.execute(
            "INSERT INTO ohlcv VALUES ('2026-12-15 09:15:00', 555.0, 556.0, 554.0, 555.5, 7)"
        )
        con.commit()
    finally:
        con.close()
    client = _InProcessV2Client(lambda: ec2)
    svc = CandleSyncV2Service(pc_dir, buffer_client=client)
    rep = svc.sync_once(now_ist=now)
    assert rep["conflict_rows"] == 1
    assert rep["acked_rows"] == 0
    assert ec2.status()["unacked_rows"] == 1
    rows = _local_rows(pc_dir, "KEC")
    assert rows == [("2026-12-15 09:15:00", 555.0, 556.0, 554.0, 555.5, 7)]
    state = CandleSyncV2State(pc_dir)
    pending = state.get_pending("KEC", "2026-12-15 09:15:00")
    assert pending is not None and pending["state"] == "CONFLICT"
    # Repeated cycles keep conflict visible without overwriting or ACKing.
    svc.sync_once(now_ist=now)
    assert _local_rows(pc_dir, "KEC") == rows
    assert ec2.status()["unacked_rows"] == 1
    svc.close()


def test_v2_local_db_delete_invalidates_checkpoint_and_repairs(tmp_path: Path) -> None:
    pc_dir, ec2_dir = _make_env(tmp_path, ["KEC"])
    ec2 = _make_ec2(ec2_dir, ["KEC"])
    now = datetime(2026, 12, 15, 10, 5)
    _ingest(ec2, "KEC", [_bar("2026-12-15 09:15:00")], now=now)
    client = _InProcessV2Client(lambda: ec2)
    svc = CandleSyncV2Service(pc_dir, buffer_client=client)
    rep = svc.sync_once(now_ist=now)
    assert rep["acked_rows"] == 1
    state = CandleSyncV2State(pc_dir)
    cursor_before = state.get_checkpoint("KEC")["last_event_id"]
    assert cursor_before > 0
    # Simulate restored/modified DB: remove verified row behind sync's back.
    local_db = store_path(pc_dir, "KEC")
    con = sqlite3.connect(str(local_db))
    try:
        con.execute("DELETE FROM ohlcv")
        con.commit()
    finally:
        con.close()
    rep2 = svc.sync_once(now_ist=now)
    assert "KEC" in rep2["identity_invalidated_symbols"]
    assert len(_local_rows(pc_dir, "KEC")) == 1
    cp = state.get_checkpoint("KEC")
    assert cp["last_event_id"] > 0
    assert cp["identity_valid"] is True
    # Checkpoint was genuinely invalidated during the cycle.
    assert state.snapshot()["invalid_identity_checkpoints"] == 0
    svc.close()


def test_v2_locked_local_db_yields_then_recovers(tmp_path: Path) -> None:
    import subprocess
    import sys

    pc_dir, ec2_dir = _make_env(tmp_path, ["KEC"])
    ec2 = _make_ec2(ec2_dir, ["KEC"])
    now = datetime(2026, 12, 15, 10, 5)
    _ingest(ec2, "KEC", [_bar("2026-12-15 09:15:00")], now=now)
    client = _InProcessV2Client(lambda: ec2)
    svc = CandleSyncV2Service(pc_dir, buffer_client=client)
    src_root = Path(__file__).resolve().parents[2]
    ready_file = tmp_path / "v2_lock_ready.txt"
    release_file = tmp_path / "v2_lock_release.txt"
    holder_script = (
        "import sys, time\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(src_root)!r})\n"
        "from data.candle_store import store_write_lock\n"
        f"with store_write_lock({str(pc_dir)!r}, owner='historical-download', "
        "timeout_s=10.0, respect_engine_lock=False):\n"
        f"    Path({str(ready_file)!r}).write_text('held', encoding='utf-8')\n"
        f"    while not Path({str(release_file)!r}).exists():\n"
        "        time.sleep(0.05)\n"
    )
    proc = subprocess.Popen([sys.executable, "-c", holder_script])
    try:
        for _ in range(100):
            if ready_file.is_file():
                break
            time.sleep(0.05)
        assert ready_file.is_file()
        rep = svc.sync_once(now_ist=now)
        assert rep["inserted_from_delta"] == 0
        assert rep["acked_rows"] == 0
        assert _local_rows(pc_dir, "KEC") == []
        assert ec2.status()["unacked_rows"] == 1
    finally:
        release_file.write_text("release", encoding="utf-8")
        proc.wait(timeout=10)
    rep2 = svc.sync_once(now_ist=now)
    assert rep2["ok"] is True
    assert rep2["inserted_from_delta"] == 1
    assert rep2["acked_rows"] == 1
    assert len(_local_rows(pc_dir, "KEC")) == 1
    svc.close()


def test_v2_bad_symbol_isolated_from_healthy_symbols(tmp_path: Path) -> None:
    pc_dir, ec2_dir = _make_env(tmp_path, ["BAD", "GOOD"])
    ec2 = _make_ec2(ec2_dir, ["BAD", "GOOD"])
    now = datetime(2026, 12, 15, 10, 5)
    _ingest(ec2, "BAD", [_bar("2026-12-15 09:15:00", 50.0)], now=now)
    _ingest(ec2, "GOOD", [_bar("2026-12-15 09:15:00", 100.0)], now=now)

    def hook(stage: str, payload: Mapping[str, Any]) -> None:
        if stage == "before_commit" and payload.get("symbol") == "BAD":
            raise RuntimeError("Simulated bad symbol DB failure")

    writer = CandleSyncV2Writer(pc_dir, fault_hook=hook)
    client = _InProcessV2Client(lambda: ec2)
    svc = CandleSyncV2Service(pc_dir, buffer_client=client, writer=writer)
    rep = svc.sync_once(now_ist=now)
    assert rep["ok"] is True
    assert rep["inserted_from_delta"] == 1
    assert rep["acked_rows"] == 1
    assert "BAD" in rep["symbol_errors"]
    assert _local_rows(pc_dir, "BAD") == []
    assert len(_local_rows(pc_dir, "GOOD")) == 1
    st = ec2.status()
    assert st["unacked_rows"] == 1  # only BAD remains unacked
    con = sqlite3.connect(str(ec2._db_path))
    try:
        unacked = con.execute("SELECT symbol FROM candle_buffer WHERE ack_at IS NULL").fetchall()
    finally:
        con.close()
    assert unacked == [("BAD",)]
    svc.close()


def test_v2_subscription_changes_live_only_legacy_untouched(tmp_path: Path) -> None:
    pc_dir, ec2_dir = _make_env(tmp_path, ["KEC"])
    ec2 = _make_ec2(ec2_dir, ["KEC"])
    now = datetime(2026, 12, 15, 10, 5)
    _ingest(ec2, "KEC", [_bar("2026-12-15 09:15:00", 100.0)], now=now)
    _ingest(ec2, "OLD1", [_bar("2026-12-08 09:15:00", 50.0)], now=now)
    client = _InProcessV2Client(lambda: ec2)
    svc = CandleSyncV2Service(pc_dir, buffer_client=client)
    rep = svc.sync_once(now_ist=now)
    assert rep["inserted_from_delta"] == 1
    assert rep["acked_rows"] == 1
    assert len(_local_rows(pc_dir, "KEC")) == 1
    assert _local_rows(pc_dir, "OLD1") == []
    st = ec2.status()
    assert st["legacy_unacked_rows"] == 1
    assert st["unacked_rows"] == 1
    # New LIVE subscription symbol is picked up; legacy remains untouched.
    _write_universes(pc_dir, ["KEC", "NEW1"])
    ec2.set_subscription(["KEC", "NEW1"], source="live_universe_authority")
    _ingest(ec2, "NEW1", [_bar("2026-12-15 09:15:00", 300.0)], now=now)
    rep2 = svc.sync_once(now_ist=now)
    assert rep2["inserted_from_delta"] == 1
    assert rep2["acked_rows"] == 1
    assert len(_local_rows(pc_dir, "NEW1")) == 1
    assert _local_rows(pc_dir, "OLD1") == []
    st2 = ec2.status()
    assert st2["unacked_rows"] == 1
    assert st2["legacy_unacked_rows"] == 1
    svc.close()


def test_v2_legacy_rows_and_old_client_compatibility(tmp_path: Path) -> None:
    pc_dir, ec2_dir = _make_env(tmp_path, ["KEC"])
    ec2 = _make_ec2(ec2_dir, ["KEC"])
    # Legacy row inserted without revision/event metadata (pre-v2 schema).
    con = sqlite3.connect(str(ec2._db_path))
    try:
        con.execute(
            "INSERT INTO candle_buffer (symbol, candle_time, interval, open, high, low, "
            "close, volume, source, collected_at) VALUES "
            "('KEC','2026-12-15 09:15:00','15m',100.0,101.0,99.0,100.5,1000,'fyers',"
            "'2026-12-15T10:00:00')"
        )
        con.commit()
    finally:
        con.close()
    # Old client pull/ACK still works on the extended schema.
    pulled_old = ec2.pull_candles(symbols=["KEC"])
    assert len(pulled_old["candles"]) == 1
    now = datetime(2026, 12, 15, 10, 5)
    _ingest(ec2, "KEC", [_bar("2026-12-15 09:30:00", 101.0)], now=now)
    # v2 pulls legacy pending row (event_id 0) and new event row, writes and ACKs both.
    client = _InProcessV2Client(lambda: ec2)
    svc = CandleSyncV2Service(pc_dir, buffer_client=client)
    rep = svc.sync_once(now_ist=now)
    assert rep["inserted_from_delta"] == 2
    assert rep["acked_rows"] == 2
    assert len(_local_rows(pc_dir, "KEC")) == 2
    assert ec2.status()["unacked_rows"] == 0
    # Old ack endpoint remains callable and idempotent for compatibility.
    ack_old = ec2.ack_candles([("KEC", "2026-12-15 09:15:00")])
    assert ack_old["ok"] is True
    assert ack_old["acked_count"] == 0
    svc.close()


def test_gateway_new_candle_buffer_ops_and_retention_dry_run(tmp_path: Path) -> None:
    from remote.gateway import HeadlessGateway

    ec2_dir = tmp_path / "ec2"
    ec2 = _make_ec2(ec2_dir, ["KEC"])
    now = datetime(2026, 12, 15, 10, 5)
    _ingest(ec2, "KEC", [_bar("2026-12-15 09:15:00")], now=now)
    gw = object.__new__(HeadlessGateway)
    gw._get_candle_buffer_service = lambda: ec2  # type: ignore[method-assign]
    lease = gw._apply_candle_buffer(
        {"op": "acquire_worker_lease", "consumer_id": "gw-test", "mode": "v2"}
    )
    assert lease["acquired"] is True
    status = gw._apply_candle_buffer({"op": "delta_status"})
    assert status["ok"] is True and status["event_count"] == 1
    pulled = gw._apply_candle_buffer(
        {"op": "pull_delta", "symbols": ["KEC"], "cursors": {"KEC": 0}, "limit": 50}
    )
    assert pulled["ok"] is True and len(pulled["candles"]) == 1
    row = pulled["candles"][0]
    ack = gw._apply_candle_buffer(
        {
            "op": "ack_delta",
            "batch_id": "gw-batch",
            "items": [
                {
                    "symbol": "KEC",
                    "candle_time": row["candle_time"],
                    "revision": row["revision"],
                    "event_id": row["event_id"],
                }
            ],
            "digest": ec2._delta_batch_digest(
                [
                    {
                        "symbol": "KEC",
                        "candle_time": row["candle_time"],
                        "revision": row["revision"],
                        "event_id": row["event_id"],
                    }
                ]
            ),
            "consumer_id": "gw-test",
        }
    )
    assert ack["ok"] is True and ack["acked_count"] == 1
    dry = gw._apply_candle_buffer({"op": "retention_dry_run", "now_iso": "2026-12-16T10:00:00"})
    assert dry["ok"] is True and dry["dry_run"] is True
    assert dry["report"]["deletion_enabled"] is False
    rel = gw._apply_candle_buffer({"op": "release_worker_lease", "consumer_id": "gw-test"})
    assert rel["released"] is True


def test_v2_ec2_restart_mid_sync_persists_events_and_resumes(tmp_path: Path) -> None:
    pc_dir, ec2_dir = _make_env(tmp_path, ["KEC"])
    ec2_first = _make_ec2(ec2_dir, ["KEC"])
    now = datetime(2026, 12, 15, 10, 5)
    _ingest(ec2_first, "KEC", [_bar("2026-12-15 09:15:00", 100.0)], now=now)
    holder = {"ec2": ec2_first}
    client = _InProcessV2Client(lambda: holder["ec2"])
    svc = CandleSyncV2Service(pc_dir, buffer_client=client)
    rep1 = svc.sync_once(now_ist=now)
    assert rep1["inserted_from_delta"] == 1 and rep1["acked_rows"] == 1
    # Simulate an EC2 process restart: new service instance on the same buffer DB.
    ec2_restarted = _make_ec2(ec2_dir, ["KEC"])
    holder["ec2"] = ec2_restarted
    _ingest(
        ec2_restarted,
        "KEC",
        [
            _bar("2026-12-15 09:15:00", 100.0),  # identical re-ingest after restart
            _bar("2026-12-15 09:30:00", 101.0),
        ],
        now=now,
    )
    rep2 = svc.sync_once(now_ist=now)
    assert rep2["ok"] is True
    assert rep2["inserted_from_delta"] == 1
    assert rep2["acked_rows"] == 1
    rows = _local_rows(pc_dir, "KEC")
    assert [r[0] for r in rows] == ["2026-12-15 09:15:00", "2026-12-15 09:30:00"]
    assert ec2_restarted.status()["unacked_rows"] == 0
    ds = ec2_restarted.delta_status()
    assert ds["event_count"] == 2
    assert ds["ack_batch_count"] == 2
    svc.close()


def test_v2_permanent_ack_rejection_marks_rejected_without_retry_loop(
    tmp_path: Path,
) -> None:
    pc_dir, ec2_dir = _make_env(tmp_path, ["KEC"])
    ec2 = _make_ec2(ec2_dir, ["KEC"])
    now = datetime(2026, 12, 15, 10, 5)
    _ingest(ec2, "KEC", [_bar("2026-12-15 09:15:00", 100.0)], now=now)
    client = _InProcessV2Client(lambda: ec2)
    client.reject_ack_permanently = True
    svc = CandleSyncV2Service(pc_dir, buffer_client=client)
    rep1 = svc.sync_once(now_ist=now)
    assert rep1["inserted_from_delta"] == 1
    assert rep1["acked_rows"] == 0
    assert rep1["ack_rejected_rows"] == 1
    assert rep1["collector_health"] == "DEGRADED"
    state = CandleSyncV2State(pc_dir)
    pending = state.get_pending("KEC", "2026-12-15 09:15:00")
    assert pending is not None and pending["state"] == "REJECTED"
    assert state.snapshot()["ack_outbox_pending"] == 0
    assert ec2.status()["unacked_rows"] == 1
    calls_after_first = client.ack_calls
    # Rejected candle is never retried forever nor ACKed as verified.
    rep2 = svc.sync_once(now_ist=now)
    assert rep2["acked_rows"] == 0
    assert client.ack_calls == calls_after_first
    assert ec2.status()["unacked_rows"] == 1
    assert len(_local_rows(pc_dir, "KEC")) == 1
    pending = state.get_pending("KEC", "2026-12-15 09:15:00")
    assert pending is not None and pending["state"] == "REJECTED"
    svc.close()


def test_v2_crash_during_verify_does_not_ack_then_recovers(tmp_path: Path) -> None:
    pc_dir, ec2_dir = _make_env(tmp_path, ["KEC"])
    ec2 = _make_ec2(ec2_dir, ["KEC"])
    now = datetime(2026, 12, 15, 10, 5)
    _ingest(ec2, "KEC", [_bar("2026-12-15 09:15:00", 100.0)], now=now)
    crash = {"armed": True}

    def hook(stage: str, _payload: Mapping[str, Any]) -> None:
        if stage == "during_verify" and crash["armed"]:
            raise RuntimeError("Simulated crash during read-back verification")

    writer = CandleSyncV2Writer(pc_dir, fault_hook=hook)
    client = _InProcessV2Client(lambda: ec2)
    svc = CandleSyncV2Service(pc_dir, buffer_client=client, writer=writer)
    rep1 = svc.sync_once(now_ist=now)
    assert rep1["acked_rows"] == 0
    assert ec2.status()["unacked_rows"] == 1
    state = CandleSyncV2State(pc_dir)
    pending = state.get_pending("KEC", "2026-12-15 09:15:00")
    assert pending is not None and pending["state"] == "PENDING"
    crash["armed"] = False
    rep2 = svc.sync_once(now_ist=now)
    assert rep2["ok"] is True
    assert rep2["verified_rows"] == 1
    assert rep2["acked_rows"] == 1
    assert ec2.status()["unacked_rows"] == 0
    assert len(_local_rows(pc_dir, "KEC")) == 1
    pending = state.get_pending("KEC", "2026-12-15 09:15:00")
    assert pending is not None and pending["state"] == "ACKED"
    svc.close()


def test_legacy_sync_yields_while_v2_worker_lock_held(tmp_path: Path) -> None:
    from app.services.candle_sync_client_service import CandleCollectorSyncService

    pc_dir, ec2_dir = _make_env(tmp_path, ["KEC"])
    ec2 = _make_ec2(ec2_dir, ["KEC"])
    now = datetime(2026, 12, 15, 10, 5)
    _ingest(ec2, "KEC", [_bar("2026-12-15 09:15:00", 100.0)], now=now)
    legacy = CandleCollectorSyncService(pc_dir, buffer_client=_InProcessV2Client(lambda: ec2))
    lock = try_acquire_sync_worker_lock(pc_dir, owner="candle-sync-v2")
    assert lock is not None
    try:
        rep = legacy.sync_once(now_ist=now)
        assert rep["ok"] is False
        assert rep["collector_health"] == "YIELDED"
        assert _local_rows(pc_dir, "KEC") == []
        assert ec2.status()["unacked_rows"] == 1
    finally:
        lock.release()
    # Once the v2 worker releases, legacy sync can proceed again.
    rep2 = legacy.sync_once(now_ist=now)
    assert rep2.get("collector_health") != "YIELDED"
    assert len(_local_rows(pc_dir, "KEC")) == 1
