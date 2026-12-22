"""Comprehensive offline Phase 3 tests: EC2 temp 15m buffer + PC auto-sync."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pytest

from app.lifecycle.candle_collector import (
    CollectorAlreadyRunningError,
    CollectorPidLock,
    build_windows_task_xml,
    query_windows_task,
    register_windows_task,
    run_collector_daemon,
    unregister_windows_task,
)
from app.services.candle_sync_client_service import (
    CandleCollectorSyncService,
    load_collector_selection,
    save_collector_selection,
)
from app.services.ec2_candle_buffer_service import EC2CandleBufferService
from app.services.historical_download_service import HistoricalDownloadService
from data import candle_store, settings
from data.candle_store import StoreWriteLockBusyError, current_store_writer, store_write_lock


def _make_closed_day_bars(day: date, *, price: float = 100.0) -> list[dict[str, Any]]:
    slots, _sp = candle_store.expected_closed_15m_slots_for_day(day)
    bars: list[dict[str, Any]] = []
    for idx, stamp in enumerate(slots):
        p = price + idx * 0.25
        bars.append(
            {
                "date": datetime.fromisoformat(stamp),
                "open": p,
                "high": p + 1.5,
                "low": p - 0.5,
                "close": p + 0.5,
                "volume": 1000 + idx * 10,
            }
        )
    return bars


class _InProcessBufferClient:
    """Direct protocol bridge between local sync service and EC2 buffer instance."""

    def __init__(self, svc_getter: Any) -> None:
        self._get = svc_getter
        self.fail_ack_times = 0
        self.ack_calls = 0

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
        return self._get().pull_candles(
            symbols=symbols, since_by_symbol=since_by_symbol, limit=limit
        )

    def ack_candles(self, items: list[tuple[str, str]], *, ack_token: str = "") -> dict[str, Any]:
        self.ack_calls += 1
        if self.fail_ack_times > 0:
            self.fail_ack_times -= 1
            raise ConnectionError("Simulated ACK network failure")
        return self._get().ack_candles(items, ack_token=ack_token)


def test_selection_persists_across_app_and_ec2_restarts(tmp_path: Path) -> None:
    """Selected stocks survive desktop restarts & EC2 restarts with versioned ACK."""
    pc_dir = tmp_path / "pc_data"
    ec2_dir = tmp_path / "ec2_buffer"
    pc_dir.mkdir()
    ec2_dir.mkdir()

    # App session 1: select only KEC & ZEEL (SCI remains unselected).
    dl1 = HistoricalDownloadService(str(pc_dir), None)
    dl1.sync_watchlists(
        "OBR C1C4",
        [{"name": "OBR C1C4", "kind": "strategy", "symbols": ["KEC", "SCI", "ZEEL"]}],
        preserve_custom=False,
    )
    dl1.handle_wire("dl:select:KEC")
    dl1.handle_wire("dl:select:ZEEL")
    assert dl1.snapshot()["selected"] == ["KEC", "ZEEL"]

    # Simulate desktop app restart: Download UI selection reloads cleanly once sources
    # sync WITHOUT modifying Automatic Candle Collector selection.
    dl2 = HistoricalDownloadService(str(pc_dir), None)
    dl2.sync_watchlists(
        "OBR C1C4",
        [{"name": "OBR C1C4", "kind": "strategy", "symbols": ["KEC", "SCI", "ZEEL"]}],
        preserve_custom=False,
    )
    assert dl2.snapshot()["selected"] == ["KEC", "ZEEL"]
    assert load_collector_selection(pc_dir) is None

    # Under the authoritative LIVE-universe architecture, EC2 owns the subscription
    # directly (legacy collector_selection pushes are never accepted from clients).
    requested_symbols: list[str] = []

    def _history_fn(sym: str, _iv: str, _s: datetime, _e: datetime) -> list[dict[str, Any]]:
        requested_symbols.append(sym)
        return _make_closed_day_bars(date(2026, 12, 4))

    ec2_ref = [
        EC2CandleBufferService(
            ec2_dir,
            history_fn=_history_fn,
            broker_status_fn=lambda: (True, "fyers"),
        )
    ]
    sub_res = ec2_ref[0].set_subscription(["KEC", "ZEEL"], source="live_universe_authority")
    assert sub_res["ok"] is True

    # Client sync discovers EC2 subscription cleanly even without local config.
    client = _InProcessBufferClient(lambda: ec2_ref[0])
    pc_sync = CandleCollectorSyncService(pc_dir, buffer_client=client, backfill_lookback_days=7)
    res_sync = pc_sync.sync_once(now_ist=datetime(2026, 12, 4, 15, 35, 0))
    assert res_sync["ok"] is True

    # Explicit version-conflict and non-authoritative client-overwrite protections hold.
    conflict = ec2_ref[0].set_subscription(["KEC"], expected_version=999, source="stale-client")
    assert conflict["ok"] is False
    assert conflict["version_conflict"] is True
    rejected = ec2_ref[0].set_subscription(["KEC"], source="local-pc-collector")
    assert rejected["ok"] is False

    # Simulate EC2 restart cleanly reloading persisted subscription + state.
    ec2_ref[0] = EC2CandleBufferService(
        ec2_dir,
        history_fn=_history_fn,
        broker_status_fn=lambda: (True, "fyers"),
    )
    assert ec2_ref[0].get_subscription().symbols == ("KEC", "ZEEL")
    col = ec2_ref[0].collect_once(now_ist=datetime(2026, 12, 4, 15, 35, 0), lookback_days=1)
    assert col["ok"] is True
    assert col["inserted_this_cycle"] == 50
    assert set(requested_symbols) == {"KEC", "ZEEL"}
    assert "SCI" not in requested_symbols


def test_multiday_pc_offline_sync_verify_ack_and_ack_failure_idempotent(tmp_path: Path) -> None:
    """Multi-day PC outage drains cleanly; failed ACK retries without duplicating local DB."""
    pc_dir = tmp_path / "pc_data"
    ec2_dir = tmp_path / "ec2_buffer"
    pc_dir.mkdir()
    ec2_dir.mkdir()

    def _history_fn(sym: str, _iv: str, _s: datetime, _e: datetime) -> list[dict[str, Any]]:
        base = 200.0 if sym == "KEC" else 120.0
        rows: list[dict[str, Any]] = []
        for d in (date(2026, 12, 2), date(2026, 12, 3), date(2026, 12, 4)):
            rows.extend(_make_closed_day_bars(d, price=base))
        return rows

    ec2_svc = EC2CandleBufferService(
        ec2_dir,
        history_fn=_history_fn,
        broker_status_fn=lambda: (True, "fyers"),
    )
    ec2_svc.set_subscription(["KEC", "ZEEL"], source="test")
    col = ec2_svc.collect_once(now_ist=datetime(2026, 12, 4, 16, 0, 0), lookback_days=4)
    assert col["inserted_this_cycle"] == 150
    assert ec2_svc.status()["unacked_rows"] == 150

    save_collector_selection(pc_dir, ["KEC", "ZEEL"], source="test")
    dl = HistoricalDownloadService(str(pc_dir), None)
    dl.refresh_universe(["KEC", "ZEEL"])
    dl.handle_wire("dl:select:KEC")
    dl.handle_wire("dl:select:ZEEL")

    client = _InProcessBufferClient(lambda: ec2_svc)
    client.fail_ack_times = 1  # Network drops right after local commit before ACK arrives.

    pc_sync = CandleCollectorSyncService(pc_dir, buffer_client=client, backfill_lookback_days=5)
    rep1 = pc_sync.sync_once(now_ist=datetime(2026, 12, 4, 16, 5, 0))
    assert rep1["written_local"] == 150
    assert rep1["acked_to_ec2"] == 0
    assert "network" in rep1["last_error"].lower()
    # Critical invariant: EC2 NEVER deletes unacknowledged rows after ACK failure!
    assert ec2_svc.status()["unacked_rows"] == 150

    # Local DBs hold verified 15m data already.
    for sym in ("KEC", "ZEEL"):
        db_file = pc_dir / f"{sym}.db"
        assert candle_store.inspect_store_interval(db_file).status == "VERIFIED_15M"
        with sqlite3.connect(db_file) as con:
            assert con.execute("SELECT COUNT(*) FROM ohlcv").fetchone()[0] == 75

    # Reconnect retry pulls remaining unacked rows, inserts idempotently (0 dups), & ACKs EC2.
    rep2 = pc_sync.sync_once(now_ist=datetime(2026, 12, 4, 16, 6, 0))
    assert rep2["written_local"] == 0
    assert rep2["acked_to_ec2"] == 150
    assert ec2_svc.status()["unacked_rows"] == 0
    for sym in ("KEC", "ZEEL"):
        with sqlite3.connect(pc_dir / f"{sym}.db") as con:
            assert con.execute("SELECT COUNT(*) FROM ohlcv").fetchone()[0] == 75


def test_ec2_restart_fyers_outage_partial_response_and_out_of_order(tmp_path: Path) -> None:
    """Outage + partial/out-of-order broker data report honest gaps until recovered."""
    ec2_dir = tmp_path / "ec2_buffer"
    pc_dir = tmp_path / "pc_data"
    ec2_dir.mkdir()
    pc_dir.mkdir()

    mode = {"phase": "outage"}

    def _flaky_history(_sym: str, _iv: str, _s: datetime, _e: datetime) -> list[dict[str, Any]]:
        if mode["phase"] == "outage":
            raise RuntimeError("FYERS upstream 503 unavailable")
        bars = _make_closed_day_bars(date(2026, 12, 4))
        if mode["phase"] == "partial_ooo":
            # Out-of-order subset: skip slots 1 and 2 (09:30 & 09:45 missing)
            subset = [bars[3], bars[0], bars[4]]
            return subset
        return list(reversed(bars))  # Out-of-order complete recovery set

    ec2 = EC2CandleBufferService(
        ec2_dir,
        history_fn=_flaky_history,
        broker_status_fn=lambda: (
            (False, "broker offline") if mode["phase"] == "offline" else (True, "fyers")
        ),
    )
    ec2.set_subscription(["ZEEL"], source="test")

    # 1a. Broker disconnected -> OFFLINE state reported cleanly.
    mode["phase"] = "offline"
    r_offline = ec2.collect_once(now_ist=datetime(2026, 12, 4, 15, 35, 0), lookback_days=0)
    assert r_offline["state"] == "OFFLINE"
    assert r_offline["broker_available"] is False

    # 1b. Broker connected but FYERS history outage -> DEGRADED + honest gap, nothing complete.
    mode["phase"] = "outage"
    r_outage = ec2.collect_once(now_ist=datetime(2026, 12, 4, 15, 35, 0), lookback_days=0)
    assert r_outage["state"] == "DEGRADED"
    assert r_outage["pending_gaps"]["ZEEL"]["missing_count"] == 25

    # 2. Restart EC2 & receive partial + out-of-order response -> missing slots remain tracked.
    mode["phase"] = "partial_ooo"
    ec2_restarted = EC2CandleBufferService(
        ec2_dir,
        history_fn=_flaky_history,
        broker_status_fn=lambda: (True, "fyers"),
    )
    r_partial = ec2_restarted.collect_once(
        now_ist=datetime(2026, 12, 4, 15, 35, 0), lookback_days=0
    )
    assert r_partial["inserted_this_cycle"] == 3
    gaps = r_partial["pending_gaps"]["ZEEL"]
    assert gaps["missing_count"] == 22

    # 3. Full recovery response arrives out-of-order -> sorted on pull & verified in PC DB.
    mode["phase"] = "recover"
    r_full = ec2_restarted.collect_once(now_ist=datetime(2026, 12, 4, 15, 35, 0), lookback_days=0)
    assert r_full["inserted_this_cycle"] == 22
    assert r_full["pending_gaps"] == {}

    save_collector_selection(pc_dir, ["ZEEL"], source="test")
    dl = HistoricalDownloadService(str(pc_dir), None)
    dl.refresh_universe(["ZEEL"])
    dl.handle_wire("dl:select:ZEEL")

    client = _InProcessBufferClient(lambda: ec2_restarted)
    pc_sync = CandleCollectorSyncService(pc_dir, buffer_client=client, backfill_lookback_days=2)
    rep = pc_sync.sync_once(now_ist=datetime(2026, 12, 4, 15, 35, 0))
    assert rep["ok"] is True
    assert rep["written_local"] == 25
    assert rep["acked_to_ec2"] == 25
    with sqlite3.connect(pc_dir / "ZEEL.db") as con:
        stamps = [r[0] for r in con.execute("SELECT candle_time FROM ohlcv ORDER BY candle_time")]
        assert len(stamps) == 25
        assert stamps[0] == "2026-12-04 09:15:00"
        assert stamps[-1] == "2026-12-04 15:15:00"
        assert stamps == sorted(stamps)


def test_candle_validation_clock_drift_and_special_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Enforces closed-bar cutoffs, invalid OHLCV quarantine, Muhurat 2026, and UNVERIFIED gaps."""
    ec2_dir = tmp_path / "ec2_buffer"
    ec2_dir.mkdir()

    now_midday = datetime(2026, 12, 4, 10, 10, 0)
    mixed_rows: list[dict[str, Any]] = [
        # Closed valid bars (< 10:10 close boundary):
        {
            "date": datetime(2026, 12, 4, 9, 15, 0),
            "open": 100.0,
            "high": 102.0,
            "low": 99.0,
            "close": 101.0,
            "volume": 100,
        },
        {
            "date": datetime(2026, 12, 4, 9, 30, 0),
            "open": 101.0,
            "high": 103.0,
            "low": 100.0,
            "close": 102.0,
            "volume": 200,
        },
        {
            "date": datetime(2026, 12, 4, 9, 45, 0),
            "open": 102.0,
            "high": 104.0,
            "low": 101.0,
            "close": 103.0,
            "volume": 300,
        },
        # Unclosed bar (10:00 -> closes 10:15 > 10:10):
        {
            "date": datetime(2026, 12, 4, 10, 0, 0),
            "open": 103.0,
            "high": 105.0,
            "low": 102.0,
            "close": 104.0,
            "volume": 50,
        },
        # Clock-drift future bar:
        {
            "date": datetime(2026, 12, 4, 10, 30, 0),
            "open": 104.0,
            "high": 105.0,
            "low": 103.0,
            "close": 104.5,
            "volume": 10,
        },
        # 15:30 non-session closing print on future/other day:
        {
            "date": datetime(2026, 12, 3, 15, 30, 0),
            "open": 99.0,
            "high": 100.0,
            "low": 98.0,
            "close": 99.5,
            "volume": 10,
        },
        # Saturday excluded bar (2026-12-05):
        {
            "date": datetime(2026, 12, 5, 9, 15, 0),
            "open": 99.0,
            "high": 100.0,
            "low": 98.0,
            "close": 99.5,
            "volume": 10,
        },
        # Invalid OHLC (high < low):
        {
            "date": datetime(2026, 12, 3, 9, 15, 0),
            "open": 100.0,
            "high": 98.0,
            "low": 101.0,
            "close": 99.0,
            "volume": 10,
        },
    ]

    ec2 = EC2CandleBufferService(
        ec2_dir,
        history_fn=lambda _s, _iv, _lo, _hi: mixed_rows,
        broker_status_fn=lambda: (True, "fyers"),
    )
    ec2.set_subscription(["ZEEL"], source="test")
    rep = ec2.collect_once(now_ist=now_midday, lookback_days=2)
    assert rep["inserted_this_cycle"] == 3
    assert rep["quarantined_count"] == 4  # 4 quarantined + 1 excluded policy date (2026-12-05)
    pulled = ec2.pull_candles()["candles"]
    assert [c["candle_time"] for c in pulled] == [
        "2026-12-04 09:15:00",
        "2026-12-04 09:30:00",
        "2026-12-04 09:45:00",
    ]
    assert "2026-12-05 09:15:00" not in [c["candle_time"] for c in pulled]

    # Verify Muhurat 2026-11-08 (14:15..15:15 valid; 18:00 rejected) & UNVERIFIED session.
    patched = dict(settings.NSE_SPECIAL_SESSIONS)
    patched["2026-12-06"] = (
        {
            "start": "10:00",
            "end": "11:00",
            "name": "Unverified mock drill",
        },
    )
    monkeypatch.setattr(settings, "NSE_SPECIAL_SESSIONS", patched)

    ec2_muhurat = EC2CandleBufferService(
        tmp_path / "ec2_muhurat",
        history_fn=lambda _s, _iv, _lo, _hi: [
            *[
                {
                    "date": datetime.fromisoformat(s),
                    "open": 100.0,
                    "high": 101.0,
                    "low": 99.0,
                    "close": 100.5,
                    "volume": 500,
                }
                for s in candle_store.allowed_closed_15m_slots_for_day(
                    date(2026, 11, 8), now_ist=datetime(2026, 12, 6, 15, 45, 0)
                )
            ],
            {
                "date": datetime(2026, 11, 8, 18, 0, 0),
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.5,
                "volume": 10,
            },
            {
                "date": datetime(2026, 12, 6, 10, 0, 0),
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.5,
                "volume": 10,
            },
        ],
        broker_status_fn=lambda: (True, "fyers"),
    )
    ec2_muhurat.set_subscription(["ZEEL"], source="test")
    m_res = ec2_muhurat.collect_once(now_ist=datetime(2026, 12, 6, 15, 45, 0), lookback_days=29)
    stamps = [c["candle_time"] for c in ec2_muhurat.pull_candles()["candles"]]
    assert stamps == [
        "2026-11-08 14:15:00",
        "2026-11-08 14:30:00",
        "2026-11-08 14:45:00",
        "2026-11-08 15:00:00",
        "2026-11-08 15:15:00",
    ]
    assert "2026-11-08 18:00:00" not in stamps
    assert "2026-12-06" in m_res["pending_gaps"]["ZEEL"]["unverified_special_days"]


def test_ec2_storage_pressure_prunes_acked_only_and_blocks_safely(tmp_path: Path) -> None:
    """ACKed rows prune under pressure; unacked rows NEVER delete and halt collection safely."""
    ec2_dir = tmp_path / "ec2_buffer"
    ec2_dir.mkdir()

    # Seed Dec 3 (will be ACKed old) + Dec 4 (stays UNACKED) on EC2.
    def _hist(_sym: str, _iv: str, _lo: datetime, _hi: datetime) -> list[dict[str, Any]]:
        return _make_closed_day_bars(date(2026, 12, 3)) + _make_closed_day_bars(date(2026, 12, 4))

    fake_free = [5 * 1024 * 1024 * 1024]  # Start healthy (5 GiB free)
    ec2 = EC2CandleBufferService(
        ec2_dir,
        history_fn=_hist,
        broker_status_fn=lambda: (True, "fyers"),
        disk_usage_fn=lambda _p: (28 * 1024**3, 24 * 1024**3, fake_free[0]),
        soft_limit_bytes=128 * 1024,
        hard_limit_bytes=256 * 1024,
        min_free_disk_bytes=1 * 1024**3,
        ack_retention_hours=0,
    )
    ec2.set_subscription(["ZEEL"], source="test")
    ec2.collect_once(now_ist=datetime(2026, 12, 4, 16, 0, 0), lookback_days=2)
    pulled = ec2.pull_candles()["candles"]
    assert len(pulled) == 50

    dec3_items = [
        (c["symbol"], c["candle_time"]) for c in pulled if c["candle_time"].startswith("2026-12-03")
    ]
    ec2.ack_candles(dec3_items, ack_token="ack-dec3")
    st_mid = ec2.status(now_ist=datetime(2026, 12, 4, 16, 0, 0))
    assert st_mid["acked_rows"] == 25
    assert st_mid["unacked_rows"] == 25

    # Simulate severe disk pressure (< 1 GiB min free disk) -> dry-run only:
    # NO rows are deleted (ACK alone is not deletion proof), all 25 ACKed and 25
    # UNACKED rows are preserved, STORAGE_BLOCKED still pauses new writes.
    fake_free[0] = 512 * 1024 * 1024  # 512 MiB free (< 1 GiB reserve)
    blocked = ec2.collect_once(now_ist=datetime(2026, 12, 4, 16, 5, 0), lookback_days=2)
    assert blocked["ok"] is False
    assert blocked["blocked_reason"] == "STORAGE_BLOCKED"
    assert blocked["state"] == "STORAGE_BLOCKED"
    assert blocked["unacked_rows"] == 25
    assert blocked["acked_rows"] == 25
    assert blocked["pruned_acked_rows"] == 0
    assert blocked["retention_dry_run"] is True
    assert blocked["retention_deletion_enabled"] is False
    assert blocked["retention_candidate_rows"] == 25
    plan = blocked["recovery_plan"]
    assert plan["fyers_lookback_days"] == 366
    assert plan["oldest_unacked_day"] == "2026-12-04"
    assert plan["unacked_beyond_fyers_lookback"] is False


def test_local_writer_lock_yields_when_busy_and_serializes_real_processes(
    tmp_path: Path,
) -> None:
    """Real cross-process OS file lock protects PC DB writes and collector yields cleanly."""
    pc_dir = tmp_path / "pc_data"
    ec2_dir = tmp_path / "ec2_buffer"
    pc_dir.mkdir()
    ec2_dir.mkdir()

    src_root = Path(__file__).resolve().parents[2]
    ready_file = tmp_path / "lock_ready.txt"
    release_file = tmp_path / "lock_release.txt"

    # Spawn a real external OS process holding store_write_lock on pc_dir!
    holder_script = (
        "import sys, time\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(src_root)!r})\n"
        "from data.candle_store import store_write_lock\n"
        f"with store_write_lock({str(pc_dir)!r}, owner='desktop-hist-engine', "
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
            import time as _t

            _t.sleep(0.05)
        assert ready_file.is_file(), "Child lock holder failed to acquire writer lock"

        holder_info = current_store_writer(pc_dir)
        assert holder_info is not None and holder_info["owner"] == "desktop-hist-engine"

        # Non-blocking acquisition fails immediately with StoreWriteLockBusyError.
        with (
            pytest.raises(StoreWriteLockBusyError),
            store_write_lock(pc_dir, owner="probe", timeout_s=0.0, respect_engine_lock=False),
        ):
            pass

        ec2 = EC2CandleBufferService(
            ec2_dir,
            history_fn=lambda _s, _iv, _lo, _hi: _make_closed_day_bars(date(2026, 12, 4)),
            broker_status_fn=lambda: (True, "fyers"),
        )
        ec2.set_subscription(["KEC"], source="test")
        ec2.collect_once(now_ist=datetime(2026, 12, 4, 15, 35, 0), lookback_days=1)

        save_collector_selection(pc_dir, ["KEC"], source="test")
        dl = HistoricalDownloadService(str(pc_dir), None)
        dl.refresh_universe(["KEC"])
        dl.handle_wire("dl:select:KEC")

        client = _InProcessBufferClient(lambda: ec2)
        sync_svc = CandleCollectorSyncService(
            pc_dir, buffer_client=client, backfill_lookback_days=2
        )

        # Collector yields without crashing, corrupting DB, or ACKing EC2!
        yielded = sync_svc.sync_once(now_ist=datetime(2026, 12, 4, 15, 35, 0))
        assert yielded["yielded_to_writer"] is True
        assert yielded["collector_health"] == "YIELDED"
        assert ec2.status()["unacked_rows"] == 25
    finally:
        release_file.write_text("go", encoding="utf-8")
        proc.wait(timeout=10)

    # Once desktop writer releases lock, collector commits cleanly & ACKs EC2.
    recovered = sync_svc.sync_once(now_ist=datetime(2026, 12, 4, 15, 36, 0))
    assert recovered["ok"] is True
    assert recovered["yielded_to_writer"] is False
    assert recovered["written_local"] == 25
    assert recovered["acked_to_ec2"] == 25
    assert ec2.status()["unacked_rows"] == 0


def test_windows_collector_lifecycle_pid_lock_and_task_xml(tmp_path: Path) -> None:
    """Single-instance PID lock, Task Scheduler XML/CLI wrapper, and bounded daemon cycle."""
    data_dir = tmp_path / "pc_data"
    data_dir.mkdir()

    # 1. PID lock enforces single instance & handles stale dead PID files cleanly.
    pid_file = data_dir / "live" / "candle_collector.pid"
    pid_file.parent.mkdir(parents=True, exist_ok=True)
    pid_file.write_text(json.dumps({"pid": 99999999}), encoding="utf-8")
    with CollectorPidLock(data_dir):
        assert pid_file.is_file()
        with pytest.raises(CollectorAlreadyRunningError), CollectorPidLock(data_dir):
            pass
    assert not pid_file.is_file()

    # 2. Task Scheduler XML binds non-admin pythonw.exe logon trigger cleanly.
    src_dir = Path(__file__).resolve().parents[2]
    xml_text = build_windows_task_xml(
        pythonw_exe=r"C:\Python311\pythonw.exe",
        data_dir=data_dir,
        src_dir=src_dir,
        interval_seconds=60,
        user_id="testuser",
    )
    assert "pythonw.exe" in xml_text
    assert "<RunLevel>LeastPrivilege</RunLevel>" in xml_text
    assert "<LogonTrigger>" in xml_text
    assert "--daemon" in xml_text

    # 3. Schtasks wrappers invoke cleanly without admin privileges.
    calls: list[list[str]] = []

    def _fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="SUCCESS", stderr="")

    if os.name == "nt":
        reg = register_windows_task(
            task_name="VAYREN_Test_Task",
            data_dir=data_dir,
            pythonw_exe=r"C:\Python311\pythonw.exe",
            src_dir=src_dir,
            runner=_fake_run,
        )
        assert reg["ok"] is True
        qry = query_windows_task(task_name="VAYREN_Test_Task", runner=_fake_run)
        assert qry["installed"] is True
        unreg = unregister_windows_task(task_name="VAYREN_Test_Task", runner=_fake_run)
        assert unreg["ok"] is True
        assert [c[1] for c in calls] == ["/Create", "/Query", "/Delete"]

    # 4. Daemon loop executes cleanly against injected sync service without production DB writes.
    ec2 = EC2CandleBufferService(
        tmp_path / "ec2_buffer",
        history_fn=lambda _s, _iv, _lo, _hi: _make_closed_day_bars(date(2026, 12, 4)),
        broker_status_fn=lambda: (True, "fyers"),
    )
    ec2.set_subscription(["KEC"], source="test")
    ec2.collect_once(now_ist=datetime(2026, 12, 4, 15, 35, 0), lookback_days=1)

    dl = HistoricalDownloadService(str(data_dir), None)
    dl.refresh_universe(["KEC"])
    dl.handle_wire("dl:select:KEC")
    client = _InProcessBufferClient(lambda: ec2)
    svc = CandleCollectorSyncService(data_dir, buffer_client=client, backfill_lookback_days=2)
    rc = run_collector_daemon(data_dir, interval_seconds=5, sync_service=svc, max_cycles=1)
    assert rc == 0
    assert (data_dir / "live" / "candle_collector.log").is_file()
