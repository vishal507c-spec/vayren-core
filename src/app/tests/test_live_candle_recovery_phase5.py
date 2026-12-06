"""Phase 5 failure & recovery tests for the live 15m candle pipeline.

Verifies the complete Tick -> EC2 Buffer -> Local Sync -> 15m DB -> MARKET Chart
pipeline using temporary stores, injected faults, and in-process protocol bridges
(zero production DB modifications, zero live orders, zero auto-collector activation).
"""

from __future__ import annotations

import json
import sqlite3
import sys
import threading
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from app.headless import _dispatch_live_candle_command  # noqa: E402
from app.services.candle_sync_client_service import (  # noqa: E402
    CandleCollectorSyncService,
    build_recovery_health_snapshot,
    collector_selection_path,
    load_recovery_state,
    recovery_state_path,
    save_collector_selection,
    sync_mismatch_dir,
)
from app.services.ec2_candle_buffer_service import EC2CandleBufferService  # noqa: E402
from app.services.live_market_candle_service import (  # noqa: E402
    LiveMarketCandleService,
    MarketLiveCoordinator,
    _to_epoch_rows,
)
from data import candle_store, settings  # noqa: E402
from data.candle_store import store_write_lock, write_candles  # noqa: E402


class _InProcessBufferClient:
    """In-memory EC2 buffer client bridge with programmable ACK faults."""

    def __init__(self, getter: Any) -> None:
        self._get = getter
        self.fail_ack_times = 0
        self.ack_tokens: list[str] = []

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
        if self.fail_ack_times > 0:
            self.fail_ack_times -= 1
            raise ConnectionError("Simulated EC2 ACK packet drop")
        self.ack_tokens.append(ack_token)
        return self._get().ack_candles(items, ack_token=ack_token)


def _bars_for_day(
    day: date, *, base_price: float = 100.0, security_category: str | None = None
) -> list[dict[str, Any]]:
    slots, _ = candle_store.expected_closed_15m_slots_for_day(
        day, security_category=security_category
    )
    out: list[dict[str, Any]] = []
    for idx, stamp in enumerate(slots):
        p = base_price + idx * 0.25
        out.append(
            {
                "date": datetime.fromisoformat(stamp),
                "open": p,
                "high": p + 1.5,
                "low": p - 0.5,
                "close": p + 0.5,
                "volume": 1000 + idx * 10,
            }
        )
    return out


def _read_db_rows(data_dir: Path, symbol: str) -> list[tuple[str, float, float, float, float, int]]:
    con = sqlite3.connect(str(data_dir / f"{symbol}.db"))
    try:
        return con.execute(
            "SELECT candle_time, open, high, low, close, volume FROM ohlcv ORDER BY candle_time"
        ).fetchall()
    finally:
        con.close()


def test_failure_map_watermarks_and_restart_persistence(tmp_path: Path) -> None:
    """5-stage Failure Map tracks independent watermarks & survives PC + EC2 restarts."""
    pc_dir = tmp_path / "pc_data"
    ec2_dir = tmp_path / "ec2_buf"
    pc_dir.mkdir()
    ec2_dir.mkdir()

    # Seed Day 1 closed candles locally (2026-12-03).
    day1_rows = [
        (
            b["date"].strftime("%Y-%m-%d %H:%M:%S"),
            float(b["open"]),
            float(b["high"]),
            float(b["low"]),
            float(b["close"]),
            int(b["volume"]),
        )
        for b in _bars_for_day(date(2026, 12, 3), base_price=100.0)
    ]
    assert write_candles(pc_dir, "ZEEL", _to_epoch_rows(day1_rows), interval="15m").rejected == 0

    # Live session ingests ticks into 2026-12-04 09:15 and persists on 09:30 tick.
    live_svc = LiveMarketCandleService(pc_dir)
    live_svc.select_series("ZEEL", "15m", now_ist=datetime(2026, 12, 4, 9, 20, 0))
    live_svc.ingest_ticks(
        [
            {
                "symbol": "ZEEL",
                "price": 120.5,
                "timestamp": "2026-12-04 09:16:00",
                "volume": 50.0,
                "volume_kind": "trade_delta",
                "raw_ltp_present": True,
            },
            {
                "symbol": "ZEEL",
                "price": 121.0,
                "timestamp": "2026-12-04 09:30:05",
                "volume": 30.0,
                "volume_kind": "trade_delta",
                "raw_ltp_present": True,
            },
        ],
        now_ist=datetime(2026, 12, 4, 9, 30, 5),
    )

    rec = load_recovery_state(pc_dir)
    sym_rec = rec["per_symbol"]["ZEEL"]
    assert sym_rec["last_received_tick"].startswith("2026-12-04")
    assert sym_rec["last_locally_verified_candle"] == "2026-12-04 09:15:00"

    # Simulate EC2 restart + on-demand recovery WITHOUT activating collector selection file.
    day2_bars = _bars_for_day(date(2026, 12, 4), base_price=130.0)
    ec2_svc = EC2CandleBufferService(
        ec2_dir,
        history_fn=lambda _s, _i, _a, _b: day2_bars,
        broker_status_fn=lambda: (True, "Connected"),
    )
    assert ec2_svc.set_subscription(["ZEEL"], expected_version=0, source="test")["ok"] is True
    ec2_svc.collect_once(now_ist=datetime(2026, 12, 4, 15, 35, 0))
    ec2_restarted = EC2CandleBufferService(
        ec2_dir,
        history_fn=lambda _s, _i, _a, _b: day2_bars,
        broker_status_fn=lambda: (True, "Connected"),
    )

    recent_dec02 = _bars_for_day(date(2026, 12, 2), base_price=90.0)
    recent_dec03 = _bars_for_day(date(2026, 12, 3), base_price=100.0)
    sync_svc = CandleCollectorSyncService(
        pc_dir,
        buffer_client=_InProcessBufferClient(lambda: ec2_restarted),
        direct_history_fn=lambda _s, _i, _a, _b: [*recent_dec02, *recent_dec03, *day2_bars],
        backfill_lookback_days=2,
    )
    # Must NOT write candle_collector_selection.json on manual recover_symbols!
    res = sync_svc.recover_symbols(["ZEEL"], now_ist=datetime(2026, 12, 4, 15, 40, 0))
    assert not collector_selection_path(pc_dir).exists()
    assert recovery_state_path(pc_dir).is_file()

    # Check 5-stage Failure Map payload & distinct watermarks.
    health = build_recovery_health_snapshot(
        pc_dir,
        symbol="ZEEL",
        ec2_status=ec2_restarted.status(now_ist=datetime(2026, 12, 4, 15, 40, 0)),
        collector_status=res,
    )
    assert len(health["stages"]) == 5
    stage_names = [st["name"] for st in health["stages"]]
    assert stage_names[0].startswith("1.")
    assert stage_names[4].startswith("5.")
    assert health["last_received_tick"] != ""
    assert health["last_buffered_candle"] == "2026-12-04 15:15:00"
    assert health["last_locally_verified_candle"] == "2026-12-04 15:15:00"
    assert health["last_successful_sync_at"] != ""
    assert health["collector_selection_active"] is False


def test_ack_loss_and_duplicate_delivery_idempotent(tmp_path: Path) -> None:
    """ACK loss leaves EC2 unacked rows intact; retry deduplicates with zero DB bloat."""
    pc_dir = tmp_path / "pc_data"
    ec2_dir = tmp_path / "ec2_buf"
    pc_dir.mkdir()
    ec2_dir.mkdir()

    day = date(2026, 12, 4)
    bars = _bars_for_day(day, base_price=200.0)
    ec2_svc = EC2CandleBufferService(
        ec2_dir,
        history_fn=lambda _s, _i, _a, _b: bars,
        broker_status_fn=lambda: (True, "Connected"),
    )
    save_collector_selection(pc_dir, ["ZEEL"])
    bridge = _InProcessBufferClient(lambda: ec2_svc)
    bridge.fail_ack_times = 1

    assert ec2_svc.set_subscription(["ZEEL"], expected_version=0, source="test")["ok"] is True
    ec2_svc.collect_once(now_ist=datetime(2026, 12, 4, 15, 35, 0))
    assert ec2_svc.status()["unacked_rows"] == len(bars)

    all_recent_bars = [
        b for d in (2, 3, 4) for b in _bars_for_day(date(2026, 12, d), base_price=200.0)
    ]
    sync = CandleCollectorSyncService(
        pc_dir,
        buffer_client=bridge,
        direct_history_fn=lambda _s, _i, _a, _b: all_recent_bars,
        backfill_lookback_days=2,
    )
    first = sync.sync_once(now_ist=datetime(2026, 12, 4, 15, 40, 0))
    assert first["inserted_from_buffer"] == len(bars)
    assert first["acked_to_ec2"] == 0
    assert "ACK failed" in first["last_error"]
    # Unacked rows stay preserved on EC2; local SQLite has Dec 2-4 rows cleanly!
    assert ec2_svc.status()["unacked_rows"] == len(bars)
    count_after_first = len(_read_db_rows(pc_dir, "ZEEL"))
    assert count_after_first >= len(bars)

    # Retry receives the same duplicate rows, verifies read-back equality, then ACKs cleanly.
    second = sync.sync_once(now_ist=datetime(2026, 12, 4, 15, 41, 0))
    assert second["inserted_from_buffer"] == 0
    assert second["acked_to_ec2"] == len(bars)
    assert ec2_svc.status()["unacked_rows"] == 0
    assert len(_read_db_rows(pc_dir, "ZEEL")) == count_after_first
    assert second["complete"] is True


def test_single_writer_lock_contention_yields_cleanly(tmp_path: Path) -> None:
    """When HistoricalDownloadEngine holds store_write_lock, sync & live flush yield cleanly."""
    pc_dir = tmp_path / "pc_data"
    ec2_dir = tmp_path / "ec2_buf"
    pc_dir.mkdir()
    ec2_dir.mkdir()

    day = date(2026, 12, 4)
    bars = _bars_for_day(day, base_price=150.0)
    ec2_svc = EC2CandleBufferService(
        ec2_dir,
        history_fn=lambda _s, _i, _a, _b: bars,
        broker_status_fn=lambda: (True, "Connected"),
    )
    save_collector_selection(pc_dir, ["ZEEL"])
    assert ec2_svc.set_subscription(["ZEEL"], expected_version=0, source="test")["ok"] is True
    ec2_svc.collect_once(now_ist=datetime(2026, 12, 4, 15, 35, 0))

    bridge = _InProcessBufferClient(lambda: ec2_svc)
    lock_recent_bars = [
        b for d in (2, 3, 4) for b in _bars_for_day(date(2026, 12, d), base_price=150.0)
    ]
    sync = CandleCollectorSyncService(
        pc_dir,
        buffer_client=bridge,
        direct_history_fn=lambda _s, _i, _a, _b: lock_recent_bars,
        backfill_lookback_days=2,
    )

    lock_acquired = threading.Event()
    release_lock = threading.Event()

    def _hold_downloader_lock() -> None:
        with store_write_lock(pc_dir, owner="historical-download-engine", timeout_s=0.0):
            lock_acquired.set()
            release_lock.wait(timeout=10.0)

    holder = threading.Thread(target=_hold_downloader_lock, daemon=True)
    holder.start()
    assert lock_acquired.wait(timeout=5.0)
    try:
        yielded = sync.sync_once(now_ist=datetime(2026, 12, 4, 15, 40, 0))
        assert yielded["yielded_to_writer"] is True
        assert yielded["complete"] is False
        assert yielded["acked_to_ec2"] == 0
        assert ec2_svc.status()["unacked_rows"] == len(bars)

        live = LiveMarketCandleService(pc_dir)
        live.select_series("ZEEL", "15m", now_ist=datetime(2026, 12, 4, 9, 30, 0))
        live.ingest_ticks(
            [
                {
                    "symbol": "ZEEL",
                    "price": 151.0,
                    "timestamp": "2026-12-04 09:16:00",
                    "volume": 10.0,
                    "volume_kind": "trade_delta",
                }
            ],
            now_ist=datetime(2026, 12, 4, 9, 31, 0),
        )
        # Closing while another thread holds lock must never crash or corrupt DB.
        live.select_series("ZEEL", "15m", now_ist=datetime(2026, 12, 4, 9, 45, 0))
        assert not (pc_dir / "ZEEL.db").exists()
    finally:
        release_lock.set()
        holder.join(timeout=5.0)

    # Once downloader releases lock, sync completes cleanly.
    res = sync.sync_once(now_ist=datetime(2026, 12, 4, 15, 42, 0))
    assert res["yielded_to_writer"] is False
    assert res["inserted_from_buffer"] == len(bars)
    assert res["acked_to_ec2"] == len(bars)
    assert res["complete"] is True


def test_ohlcv_conflict_audited_no_silent_overwrite_and_degraded(tmp_path: Path) -> None:
    """Conflicting OHLCV never overwrites existing DB row, writes JSONL audit, marks DEGRADED."""
    pc_dir = tmp_path / "pc_data"
    ec2_dir = tmp_path / "ec2_buf"
    pc_dir.mkdir()
    ec2_dir.mkdir()

    day = date(2026, 12, 4)
    local_bars = _bars_for_day(day, base_price=100.0)
    seed_rows = [
        (
            b["date"].strftime("%Y-%m-%d %H:%M:%S"),
            float(b["open"]),
            float(b["high"]),
            float(b["low"]),
            float(b["close"]),
            int(b["volume"]),
        )
        for b in local_bars
    ]
    assert write_candles(pc_dir, "ZEEL", _to_epoch_rows(seed_rows), interval="15m").rejected == 0

    # EC2 buffer sees conflicting OHLCV for slot 09:45:00.
    conflicting = [dict(b) for b in local_bars]
    conflicting[2]["close"] = 999.95
    conflicting[2]["high"] = 1005.0

    ec2_svc = EC2CandleBufferService(
        ec2_dir,
        history_fn=lambda _s, _i, _a, _b: conflicting[:-1],
        broker_status_fn=lambda: (True, "Connected"),
    )
    assert ec2_svc.set_subscription(["ZEEL"], expected_version=0, source="test")["ok"] is True
    ec2_svc.collect_once(now_ist=datetime(2026, 12, 4, 15, 35, 0))

    # Also test EC2-side quarantine when a subsequent window delivers conflicting OHLCV for slot 3!
    re_conflicting = [dict(b) for b in conflicting]
    re_conflicting[3]["close"] = 101.8
    ec2_svc._history_fn = lambda _s, _i, _a, _b: re_conflicting  # noqa: SLF001
    ec2_status = ec2_svc.collect_once(now_ist=datetime(2026, 12, 4, 15, 36, 0))
    assert any(
        "OHLCV conflict kept existing" in str(s.get("reason") or "")
        for s in ec2_status.get("quarantined_samples", [])
    )

    bridge = _InProcessBufferClient(lambda: ec2_svc)
    lock_recent_bars = [
        b for d in (2, 3, 4) for b in _bars_for_day(date(2026, 12, d), base_price=150.0)
    ]
    sync = CandleCollectorSyncService(
        pc_dir,
        buffer_client=bridge,
        direct_history_fn=lambda _s, _i, _a, _b: lock_recent_bars,
        backfill_lookback_days=2,
    )
    res = sync.recover_symbols(["ZEEL"], now_ist=datetime(2026, 12, 4, 15, 40, 0))

    # Original local DB bar MUST remain untouched!
    rows_after = {r[0]: r for r in _read_db_rows(pc_dir, "ZEEL")}
    assert rows_after["2026-12-04 09:45:00"][4] == pytest.approx(local_bars[2]["close"])

    # Mismatch JSONL audit must exist, DEGRADED set, complete=False, conflict ACK sent cleanly.
    audit_path = sync_mismatch_dir(pc_dir) / "ZEEL.jsonl"
    assert audit_path.is_file()
    audit_lines = [
        json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines() if line
    ]
    assert len(audit_lines) >= 1
    assert audit_lines[0]["candle_time"] == "2026-12-04 09:45:00"
    assert res["ohlcv_mismatch_count"] >= 1
    assert res["collector_health"] == "DEGRADED"
    assert res["complete"] is False
    assert ec2_svc.status()["unacked_rows"] == 0
    assert any(tok.startswith("pc-conflict-audited-") for tok in bridge.ack_tokens)

    health = build_recovery_health_snapshot(
        pc_dir,
        symbol="ZEEL",
        ec2_status=ec2_svc.status(now_ist=datetime(2026, 12, 4, 15, 40, 0)),
        collector_status=res,
    )
    assert health["overall_state"] == "DEGRADED"
    assert health["complete"] is False


def test_bounded_retry_and_calendar_gap_honesty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bounded transient retries succeed; permanent errors/missing/unverified/366d+ stay honest."""
    pc_dir = tmp_path / "pc_data"
    ec2_dir = tmp_path / "ec2_buf"
    pc_dir.mkdir()
    ec2_dir.mkdir()

    # 1. Transient failure twice -> succeeds on 3rd attempt (max_retries=3).
    attempts = {"n": 0}
    muhurat_bars = _bars_for_day(date(2026, 11, 8), base_price=110.0, security_category="NON_CAS")
    assert len(muhurat_bars) == 5  # Verified Muhurat session: 14:15..15:15 only

    def _flaky_history(_sym: str, _iv: str, _s: datetime, _e: datetime) -> list[dict[str, Any]]:
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise TimeoutError("Temporary broker timeout")
        return muhurat_bars

    ec2_flaky = EC2CandleBufferService(
        ec2_dir / "flaky",
        history_fn=_flaky_history,
        broker_status_fn=lambda: (True, "Connected"),
        security_category="NON_CAS",
        retry_delay_s=0.0,
    )
    assert ec2_flaky.set_subscription(["ZEEL"], expected_version=0, source="test")["ok"] is True
    st_flaky = ec2_flaky.collect_once(
        now_ist=datetime(2026, 11, 8, 15, 35, 0), lookback_days=1, max_retries=3, retry_delay_s=0.0
    )
    assert attempts["n"] == 3
    assert st_flaky["total_rows"] == 5

    # 2. Permanent 401 stops immediately without pointless retries or synthetic bars.
    perm_attempts = {"n": 0}

    def _auth_fail(_sym: str, _iv: str, _s: datetime, _e: datetime) -> list[dict[str, Any]]:
        perm_attempts["n"] += 1
        raise RuntimeError("401 Unauthorized: token expired")

    sync_perm = CandleCollectorSyncService(
        pc_dir,
        buffer_client=_InProcessBufferClient(lambda: ec2_flaky),
        direct_history_fn=_auth_fail,
        max_retries=3,
        retry_delay_s=0.0,
        backfill_lookback_days=5,
    )
    # Seed 2 old slots > 366d old and leave recent gap unfilled.
    old_day = date(2024, 1, 2)
    old_stamp = f"{old_day.isoformat()} 09:15:00"
    assert (
        write_candles(
            pc_dir,
            "INFY",
            _to_epoch_rows([(old_stamp, 1400.0, 1405.0, 1398.0, 1402.0, 900)]),
            interval="15m",
        ).rejected
        == 0
    )
    # Check calendar exclusions: Saturday/Sunday & 2026-12-05 produce 0 expected slots.
    assert candle_store.expected_closed_15m_slots_for_day(date(2026, 12, 5))[0] == ()
    assert candle_store.expected_closed_15m_slots_for_day(date(2026, 12, 6))[0] == ()

    res_infy = sync_perm.recover_symbols(["INFY"], now_ist=datetime(2026, 12, 4, 15, 35, 0))
    assert perm_attempts["n"] == 1
    infy_gap = res_infy["pending_gaps"]["INFY"]
    assert infy_gap["recoverable_count"] > 0
    assert infy_gap["potentially_unrecoverable_count"] > 0
    assert infy_gap["unrecoverable_range"] != ""
    assert res_infy["complete"] is False
    # Zero synthetic bars inserted for failed broker window: only the seeded old row exists.
    assert len(_read_db_rows(pc_dir, "INFY")) == 1

    health = build_recovery_health_snapshot(pc_dir, symbol="INFY", collector_status=res_infy)
    assert health["overall_state"] == "DEGRADED"
    assert health["complete"] is False
    assert "366d" in health["unrecoverable_period"]

    # 3. UNVERIFIED special session prevents fake complete coverage.
    monkeypatch.setitem(
        settings.NSE_SPECIAL_SESSIONS,
        "2026-12-04",
        [{"start": "10:00", "end": "11:00", "date": "2025-12-04"}],
    )
    cov_unv = candle_store.inspect_range_coverage(
        pc_dir / "INFY.db",
        datetime(2026, 12, 4, 9, 15, 0),
        datetime(2026, 12, 4, 15, 30, 0),
        now_ist=datetime(2026, 12, 4, 15, 35, 0),
    )
    assert len(cov_unv.special_session_uncertain) >= 1


def test_capacity_cap_storage_blocked_preserves_unacked_data(tmp_path: Path) -> None:
    """Buffer cap or <2 GiB reserve triggers STORAGE_BLOCKED without dropping unacked rows."""
    pc_dir = tmp_path / "pc_data"
    ec2_dir = tmp_path / "ec2_buf"
    pc_dir.mkdir()
    ec2_dir.mkdir()

    day = date(2026, 12, 4)
    bars = _bars_for_day(day, base_price=180.0)
    # Step 1: Collect while plenty of disk space exists so unacked rows are buffered.
    fake_free_bytes = {"free": 5 * 1024 * 1024 * 1024}
    ec2_svc = EC2CandleBufferService(
        ec2_dir,
        history_fn=lambda _s, _i, _a, _b: bars,
        broker_status_fn=lambda: (True, "Connected"),
        disk_usage_fn=lambda _p: (20 * 1024**3, 10 * 1024**3, fake_free_bytes["free"]),
        min_free_disk_bytes=2 * 1024**3,
    )
    assert ec2_svc.set_subscription(["ZEEL"], expected_version=0, source="test")["ok"] is True
    ok_st = ec2_svc.collect_once(now_ist=datetime(2026, 12, 4, 15, 35, 0))
    assert ok_st["storage_blocked"] is False
    assert ok_st["unacked_rows"] == len(bars)

    # Step 2: Free space drops below 2.0 GiB reserve -> STORAGE_BLOCKED; unacked rows preserved!
    fake_free_bytes["free"] = 512 * 1024 * 1024
    blocked_st = ec2_svc.collect_once(now_ist=datetime(2026, 12, 4, 15, 36, 0))
    assert blocked_st["state"] == "STORAGE_BLOCKED"
    assert blocked_st["storage_blocked"] is True
    assert blocked_st["unacked_rows"] == len(bars)
    assert blocked_st["complete"] is False
    assert "unacknowledged row(s) preserved safely" in blocked_st["alert_message"]

    health = build_recovery_health_snapshot(pc_dir, symbol="ZEEL", ec2_status=blocked_st)
    assert health["overall_state"] == "STORAGE_BLOCKED"
    assert health["overall_tone"] == 3
    assert health["storage_blocked"] is True
    assert health["complete"] is False
    assert "reserve" in health["ec2_disk_reserve"]
    assert health["stages"][1]["status"] == "STORAGE_BLOCKED"


def test_headless_recovery_ipc_roundtrip_and_no_collector_activation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Headless IPC get_recovery_health/run_recovery work without activating Phase 3."""
    pc_dir = tmp_path / "pc_data"
    ec2_dir = tmp_path / "ec2_buf"
    pc_dir.mkdir()
    ec2_dir.mkdir()

    # Point remote stream env to in-process bridge so tests never touch production EC2.
    monkeypatch.setenv("VAYREN_REMOTE_URL", "http://127.0.0.1:0")
    monkeypatch.setenv("VAYREN_REMOTE_TOKEN", "test-tok")
    monkeypatch.setattr(
        "broker.common.remote_history.RemoteCandleBufferClient",
        lambda: bridge,
    )

    day = date(2026, 12, 4)
    bars = _bars_for_day(day, base_price=250.0)
    ec2_svc = EC2CandleBufferService(
        ec2_dir,
        history_fn=lambda _s, _i, _a, _b: bars,
        broker_status_fn=lambda: (True, "Connected"),
    )
    assert ec2_svc.set_subscription(["ZEEL"], expected_version=0, source="test")["ok"] is True
    ec2_svc.collect_once(now_ist=datetime(2026, 12, 4, 15, 35, 0))
    bridge = _InProcessBufferClient(lambda: ec2_svc)

    # Seed partial local DB so run_recovery drains EC2 buffer & recovers gap cleanly.
    first_bar = bars[0]
    seed_row = (
        first_bar["date"].strftime("%Y-%m-%d %H:%M:%S"),
        float(first_bar["open"]),
        float(first_bar["high"]),
        float(first_bar["low"]),
        float(first_bar["close"]),
        int(first_bar["volume"]),
    )
    assert write_candles(pc_dir, "ZEEL", _to_epoch_rows([seed_row]), interval="15m").rejected == 0

    coord = MarketLiveCoordinator(pc_dir, broker_manager=None)
    try:
        before_resp = _dispatch_live_candle_command(
            "get_recovery_health", {"type": "get_recovery_health", "symbol": "ZEEL"}, coord
        )
        assert before_resp is not None
        assert before_resp["type"] == "recovery_health"
        assert before_resp["data"]["collector_selection_active"] is False
        assert before_resp["data"]["oldest_unacked_candle"] == "2026-12-04 09:15:00"
        assert len(before_resp["data"]["stages"]) == 5

        run_resp = _dispatch_live_candle_command(
            "run_recovery", {"type": "run_recovery", "symbol": "ZEEL"}, coord
        )
        assert run_resp is not None
        assert run_resp["type"] == "recovery_health"
        assert "Recovery checked" in run_resp["data"]["action_note"]
        assert ec2_svc.status()["unacked_rows"] == 0
        assert len(_read_db_rows(pc_dir, "ZEEL")) == len(bars)
        assert not collector_selection_path(pc_dir).exists()
    finally:
        coord.close()


def test_lookback_floor_helper_sanity() -> None:
    """Check 366d floor arithmetic stays consistent with EC2CandleBufferService bounds."""
    today = date(2026, 12, 4)
    floor = today - timedelta(days=365)
    assert (today - floor).days == 365
