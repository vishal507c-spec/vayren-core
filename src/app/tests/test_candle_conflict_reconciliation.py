"""Comprehensive conflict reconciliation, atomic repair, and rollback safety tests.

All tests run strictly inside temporary directories with synthetic/fake adapters
(zero production D:\\ZerodhaTradingData writes, zero live broker calls, zero LIVE
order/strategy mutations).

Covers:
1. Mid-interval app start (cumulative_day even from volume=0, never persists partial)
2. Incomplete / invalid candle rejection
3. Mismatch auto-correction + audit trail + Health ERROR -> HEALTHY transition
4. FYERS partial / invalid / inconsistent history response aborting repair
5. Active writer lock / CollectorPidLock blocking unsafe concurrent writes
6. Rollback on post-write verification failure + critical ERROR on rollback failure
7. Duplicate retry idempotency (zero duplicate DB writes or JSONL/alert spam)
8. Broker later revision beyond policy + UNVERIFIED special session + open/active slot
9. Derived 30m aggregation integrity after single-row 15m repair
10. EC2 ACK loss recovery & coordinator reconnect conflict re-check
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from app.lifecycle.candle_collector import CollectorPidLock  # noqa: E402
from app.services.candle_data_health_service import (  # noqa: E402
    CandleDataHealthService,
    candle_health_alerts_path,
)
from app.services.candle_reconciliation_service import (  # noqa: E402
    ConflictResolutionPolicy,
    guarded_replace_15m_candle,
    reconcile_pending_symbol_conflicts,
    record_live_tick_written_stamp,
    summarize_unresolved_mismatches,
)
from app.services.candle_sync_client_service import (  # noqa: E402
    CandleCollectorSyncService,
    load_recovery_state,
    save_collector_selection,
    sync_mismatch_dir,
)
from app.services.ec2_candle_buffer_service import EC2CandleBufferService  # noqa: E402
from app.services.live_market_candle_service import (  # noqa: E402
    LiveMarketCandleService,
    MarketLiveCoordinator,
    _to_epoch_rows,
)
from app.services.market_data_service import MarketDataService  # noqa: E402
from data import candle_store, settings  # noqa: E402
from data.candle_store import store_write_lock, write_candles  # noqa: E402


def _seed_rows(
    data_dir: Path, symbol: str, rows: list[tuple[str, float, float, float, float, int]]
) -> None:
    rep = write_candles(data_dir, symbol, _to_epoch_rows(rows), interval="15m")
    assert rep.rejected == 0


def _read_db_rows(data_dir: Path, symbol: str) -> dict[str, tuple[float, float, float, float, int]]:
    con = sqlite3.connect(str(data_dir / f"{symbol}.db"))
    try:
        return {
            str(r[0]): (float(r[1]), float(r[2]), float(r[3]), float(r[4]), int(r[5]))
            for r in con.execute(
                "SELECT candle_time, open, high, low, close, volume FROM ohlcv ORDER BY candle_time"
            ).fetchall()
        }
    finally:
        con.close()


def _outside_sha(db_path: Path, excluded_stamp: str) -> str:
    con = sqlite3.connect(str(db_path))
    try:
        h = hashlib.sha256()
        for r in con.execute(
            "SELECT candle_time, open, high, low, close, volume FROM ohlcv "
            "WHERE candle_time != ? ORDER BY candle_time",
            (excluded_stamp,),
        ):
            h.update(f"{r[0]}|{r[1]}|{r[2]}|{r[3]}|{r[4]}|{r[5]}\n".encode())
        return h.hexdigest()
    finally:
        con.close()


def _bars_for_day(day: date, *, base_price: float = 100.0) -> list[dict[str, Any]]:
    slots, _ = candle_store.expected_closed_15m_slots_for_day(day)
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


def _seed_clean_days(
    data_dir: Path, symbols: list[str], *, now_ist: datetime, days: int = 3
) -> None:
    rows: list[tuple[str, float, float, float, float, int]] = []
    for delta in range(days, -1, -1):
        day = now_ist.date() - timedelta(days=delta)
        for bar in _bars_for_day(day, base_price=200.0):
            dt_b = bar["date"]
            if dt_b + timedelta(minutes=15) <= now_ist:
                rows.append(
                    (
                        dt_b.strftime("%Y-%m-%d %H:%M:%S"),
                        float(bar["open"]),
                        float(bar["high"]),
                        float(bar["low"]),
                        float(bar["close"]),
                        int(bar["volume"]),
                    )
                )
    ep = _to_epoch_rows(rows)
    for sym in symbols:
        write_candles(data_dir, sym, ep, interval="15m")


def test_mid_interval_app_start_zero_cum_vol_never_persists_partial(tmp_path: Path) -> None:
    """Scenario 1: Mid-interval cumulative start (even volume=0) stays provisional, never DB."""
    _seed_rows(
        tmp_path,
        "KEC",
        [("2026-12-04 15:15:00", 283.55, 284.2, 283.0, 283.6, 154575)],
    )
    fyers_bar = {
        "symbol": "KEC",
        "interval": "15m",
        "date": datetime(2026, 12, 7, 9, 15, 0),
        "open": 284.35,
        "high": 288.05,
        "low": 283.5,
        "close": 286.2,
        "volume": 206986,
    }
    svc = LiveMarketCandleService(tmp_path, history_fn=lambda *_a: [fyers_bar])
    svc.select_series("KEC", "15m", now_ist=datetime(2026, 12, 7, 9, 16, 3))
    svc.ingest_ticks(
        [
            {
                "symbol": "NSE:KEC-EQ",
                "price": 285.9,
                "timestamp": "2026-12-07T09:16:03+05:30",
                "volume": 0.0,
                "volume_kind": "cumulative_day",
                "raw_ltp_present": True,
            },
            {
                "symbol": "NSE:KEC-EQ",
                "price": 286.4,
                "timestamp": "2026-12-07T09:29:50+05:30",
                "volume": 177616.0,
                "volume_kind": "cumulative_day",
                "raw_ltp_present": True,
            },
        ],
        now_ist=datetime(2026, 12, 7, 9, 29, 50),
    )
    mid = svc.build_market_delta("KEC", "15m", now_ist=datetime(2026, 12, 7, 9, 29, 50))
    assert mid["provisional_bar"] is not None
    assert mid["provisional_bar"]["volume"] == 177616

    # Roll past 09:30 -> partial candle is rejected from DB and queued for history fill.
    svc.ingest_ticks(
        [
            {
                "symbol": "NSE:KEC-EQ",
                "price": 286.4,
                "timestamp": "2026-12-07T09:30:02+05:30",
                "volume": 178000.0,
                "volume_kind": "cumulative_day",
                "raw_ltp_present": True,
            }
        ],
        now_ist=datetime(2026, 12, 7, 9, 30, 2),
    )
    assert "2026-12-07 09:15:00" not in _read_db_rows(tmp_path, "KEC")
    rec = svc.reconcile_history("KEC", now_ist=datetime(2026, 12, 7, 9, 30, 5), lookback_days=0)
    assert rec["written_new"] == 1
    assert _read_db_rows(tmp_path, "KEC")["2026-12-07 09:15:00"] == (
        284.35,
        288.05,
        283.5,
        286.2,
        206986,
    )


def test_incomplete_and_invalid_candle_rejection(tmp_path: Path, monkeypatch: Any) -> None:
    """Scenario 2: Unverified volume, stream interruption, invalid OHLCV & unclosed rejected."""
    _seed_rows(
        tmp_path,
        "KEC",
        [("2026-12-04 15:15:00", 283.55, 284.2, 283.0, 283.6, 154575)],
    )
    svc = LiveMarketCandleService(tmp_path)
    svc.select_series("KEC", "15m", now_ist=datetime(2026, 12, 7, 9, 15, 2))
    svc.ingest_ticks(
        [
            {
                "symbol": "KEC",
                "price": 285.0,
                "timestamp": "2026-12-07 09:15:05",
                "raw_ltp_present": True,  # No volume -> unverified
            }
        ],
        now_ist=datetime(2026, 12, 7, 9, 30, 5),
    )
    svc.build_market_delta("KEC", "15m", now_ist=datetime(2026, 12, 7, 9, 30, 5))
    assert "2026-12-07 09:15:00" not in _read_db_rows(tmp_path, "KEC")

    # Corrupted OHLCV / active interval / UNVERIFIED special session all refuse direct repair.
    bad_hl = guarded_replace_15m_candle(
        tmp_path,
        "KEC",
        "2026-12-04 15:15:00",
        (285.0, 282.0, 286.0, 284.0, 100),  # high < low
        now_ist=datetime(2026, 12, 7, 16, 0, 0),
    )
    assert bad_hl["ok"] is False
    bad_open = guarded_replace_15m_candle(
        tmp_path,
        "KEC",
        "2026-12-07 15:15:00",
        (285.0, 286.0, 284.0, 285.5, 100),
        now_ist=datetime(2026, 12, 7, 15, 20, 0),  # active open bar
    )
    assert bad_open["ok"] is False and bad_open["action"] == "MANUAL_REVIEW_REQUIRED"

    monkeypatch.setitem(
        settings.NSE_SPECIAL_SESSIONS,
        "2026-12-04",
        ({"start": "09:15", "end": "15:30", "name": "UNVERIFIED_TEST"},),
    )
    bad_unv = guarded_replace_15m_candle(
        tmp_path,
        "KEC",
        "2026-12-04 15:15:00",
        (283.55, 284.2, 283.0, 283.6, 155000),
        now_ist=datetime(2026, 12, 7, 16, 0, 0),
        explicit_operator_repair=True,
    )
    assert bad_unv["ok"] is False and "UNVERIFIED" in bad_unv["error"]


def test_kec_mismatch_correction_and_health_recovery(tmp_path: Path) -> None:
    """Scenario 3 & 9: Incomplete KEC bar repaired atomically -> 30m updated & Health HEALTHY."""
    now_dt = datetime(2026, 12, 7, 15, 45, 0)
    save_collector_selection(tmp_path, ["KEC"], source="test")
    _seed_clean_days(tmp_path, ["KEC"], now_ist=now_dt, days=3)

    # Seed Dec 7 completely, intentionally corrupting ONLY 09:15:00 with incomplete tick bar!
    dec7_clean = _bars_for_day(date(2026, 12, 7), base_price=285.0)
    dec7_clean[0] = {
        "date": datetime(2026, 12, 7, 9, 15, 0),
        "open": 284.35,
        "high": 288.05,
        "low": 283.5,
        "close": 286.2,
        "volume": 206986,
    }
    dec7_clean[1] = {
        "date": datetime(2026, 12, 7, 9, 30, 0),
        "open": 286.4,
        "high": 286.9,
        "low": 285.8,
        "close": 286.15,
        "volume": 53319,
    }
    corrupted_seed = [
        (
            b["date"].strftime("%Y-%m-%d %H:%M:%S"),
            285.9 if idx == 0 else float(b["open"]),
            287.95 if idx == 0 else float(b["high"]),
            285.8 if idx == 0 else float(b["low"]),
            286.4 if idx == 0 else float(b["close"]),
            177616 if idx == 0 else int(b["volume"]),
        )
        for idx, b in enumerate(dec7_clean)
    ]
    _seed_rows(tmp_path, "KEC", corrupted_seed)

    # Simulate pending mismatch from 09:31 AM.
    mm_dir = sync_mismatch_dir(tmp_path)
    mm_dir.mkdir(parents=True, exist_ok=True)
    (mm_dir / "KEC.jsonl").write_text(
        json.dumps(
            {
                "detected_at": "2026-12-07T09:31:15+05:30",
                "symbol": "KEC",
                "candle_time": "2026-12-07 09:15:00",
                "source": "ec2_buffer",
                "action": "CONFLICT_KEPT_LOCAL",
                "local": {"o": 285.9, "h": 287.95, "l": 285.8, "c": 286.4, "v": 177616},
                "incoming": {"o": 284.35, "h": 288.05, "l": 283.5, "c": 286.2, "v": 206986},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    health_svc = CandleDataHealthService(tmp_path, checked_days=3)
    ec2_ok = {"state": "HEALTHY", "unacked_rows": 0, "broker_available": True}
    before_h = health_svc.build_health_snapshot(
        now_ist=now_dt, ec2_status=ec2_ok, broker_connected=True
    )
    assert before_h["overall_state"] == "ERROR"
    assert any(a["code"] == "REVISION_MISMATCH" for a in before_h["alerts"])

    outside_before = _outside_sha(tmp_path / "KEC.db", "2026-12-07 09:15:00")

    def _hist_fn(sym: str, iv: str, _lo: datetime, _hi: datetime) -> list[dict[str, Any]]:
        assert sym == "KEC" and iv == "15m"
        return dec7_clean

    # Restart/reconnect conflict re-check repairs ONLY 09:15:00 with full verification!
    reconciled = reconcile_pending_symbol_conflicts(
        tmp_path, "KEC", history_fn=_hist_fn, now_ist=now_dt
    )
    assert reconciled["ok"] is True
    assert reconciled["repaired"] == 1
    assert reconciled["remaining"] == 0
    assert _outside_sha(tmp_path / "KEC.db", "2026-12-07 09:15:00") == outside_before
    assert _read_db_rows(tmp_path, "KEC")["2026-12-07 09:15:00"] == (
        284.35,
        288.05,
        283.5,
        286.2,
        206986,
    )

    # Scenario 9: Derived 30m reflects 09:15 + 09:30 without creating _30m.db.
    assert not (tmp_path / "KEC_30m.db").exists()
    mds = MarketDataService(tmp_path)
    bars_30m = [
        b
        for b in mds.get_bars("KEC", "30m", start="2026-12-07", end="2026-12-07")
        if b.timestamp == "2026-12-07 09:15:00"
    ]
    assert len(bars_30m) == 1
    assert (
        bars_30m[0].open,
        bars_30m[0].high,
        bars_30m[0].low,
        bars_30m[0].close,
        bars_30m[0].volume,
    ) == (
        284.35,
        288.05,
        283.5,
        286.15,
        260305,
    )
    live_svc = LiveMarketCandleService(tmp_path)
    live_svc.select_series("KEC", "30m", now_ist=now_dt)
    live_30 = live_svc.build_market_delta("KEC", "30m", now_ist=now_dt)
    assert live_30["gap_status"] == ""

    # Health transitions ERROR -> HEALTHY cleanly once KEC mismatch resolved & zero gaps!
    after_h = health_svc.build_health_snapshot(
        now_ist=now_dt + timedelta(minutes=1), ec2_status=ec2_ok, broker_connected=True
    )
    assert after_h["overall_state"] == "HEALTHY"
    assert after_h["zero_gaps_verified"] is True
    assert after_h["alerts"] == []
    assert load_recovery_state(tmp_path)["per_symbol"]["KEC"]["mismatch_count"] == 0


def test_fyers_partial_and_inconsistent_response_aborts_repair(tmp_path: Path) -> None:
    """Scenario 4: Partial, wrong-symbol, wrong-interval, conflicting duplicate aborts safely."""
    now_dt = datetime(2026, 12, 7, 15, 45, 0)
    save_collector_selection(tmp_path, ["KEC"], source="test")
    _seed_rows(
        tmp_path,
        "KEC",
        [("2026-12-07 09:15:00", 285.9, 287.95, 285.8, 286.4, 177616)],
    )
    mm_dir = sync_mismatch_dir(tmp_path)
    mm_dir.mkdir(parents=True, exist_ok=True)
    (mm_dir / "KEC.jsonl").write_text(
        json.dumps({"candle_time": "2026-12-07 09:15:00", "action": "CONFLICT_KEPT_LOCAL"}) + "\n",
        encoding="utf-8",
    )

    bad_responses = [
        [],  # empty response
        [
            {
                "symbol": "ZEEL",  # wrong symbol!
                "date": datetime(2026, 12, 7, 9, 15, 0),
                "open": 284.35,
                "high": 288.05,
                "low": 283.5,
                "close": 286.2,
                "volume": 206986,
            }
        ],
        [
            {
                "symbol": "KEC",
                "interval": "30m",  # wrong interval!
                "date": datetime(2026, 12, 7, 9, 15, 0),
                "open": 284.35,
                "high": 288.05,
                "low": 283.5,
                "close": 286.2,
                "volume": 206986,
            }
        ],
        [
            {
                "date": datetime(2026, 12, 7, 9, 15, 0),
                "open": 284.35,
                "high": 288.05,
                "low": 283.5,
                "close": 286.2,
                "volume": 206986,
            },
            {
                "date": datetime(2026, 12, 7, 9, 15, 0),  # conflicting dup!
                "open": 284.35,
                "high": 288.05,
                "low": 283.5,
                "close": 286.9,
                "volume": 209000,
            },
        ],
    ]
    for resp in bad_responses:
        res = reconcile_pending_symbol_conflicts(
            tmp_path,
            "KEC",
            history_fn=lambda *_a, r=resp: r,
            now_ist=now_dt,
        )
        assert res["ok"] is False
        assert res["repaired"] == 0
        assert res["remaining"] == 1
        assert _read_db_rows(tmp_path, "KEC")["2026-12-07 09:15:00"] == (
            285.9,
            287.95,
            285.8,
            286.4,
            177616,
        )


def test_active_writer_lock_blocks_repair_until_released(tmp_path: Path) -> None:
    """Scenario 5: Active CollectorPidLock / store_write_lock prevents unsafe DB overwrite."""
    now_dt = datetime(2026, 12, 7, 15, 45, 0)
    _seed_rows(
        tmp_path,
        "KEC",
        [("2026-12-07 09:15:00", 285.9, 287.95, 285.8, 286.4, 177616)],
    )
    # 5a: Active CollectorPidLock blocks repair cleanly.
    with CollectorPidLock(tmp_path):
        blocked = guarded_replace_15m_candle(
            tmp_path,
            "KEC",
            "2026-12-07 09:15:00",
            (284.35, 288.05, 283.5, 286.2, 206986),
            now_ist=now_dt,
            check_external_blocker=True,
        )
        assert blocked["ok"] is False
        assert "collector" in blocked["error"].lower()

    # 5b: Active store_write_lock from another thread blocks repair via StoreWriteLockBusyError.
    import threading

    entered = threading.Event()
    release = threading.Event()

    def _hold_lock() -> None:
        with store_write_lock(tmp_path, owner="other-writer", timeout_s=1.0):
            entered.set()
            release.wait(timeout=5.0)

    t = threading.Thread(target=_hold_lock)
    t.start()
    try:
        assert entered.wait(timeout=2.0)
        busy = guarded_replace_15m_candle(
            tmp_path,
            "KEC",
            "2026-12-07 09:15:00",
            (284.35, 288.05, 283.5, 286.2, 206986),
            now_ist=now_dt,
            check_external_blocker=False,
        )
        assert busy["ok"] is False
        assert "busy" in busy["error"].lower() or "writer" in busy["error"].lower()
    finally:
        release.set()
        t.join(timeout=2.0)

    # Once released, repair succeeds cleanly.
    done = guarded_replace_15m_candle(
        tmp_path,
        "KEC",
        "2026-12-07 09:15:00",
        (284.35, 288.05, 283.5, 286.2, 206986),
        now_ist=now_dt,
        check_external_blocker=True,
    )
    assert done["ok"] is True and done["changed"] is True


def test_post_verify_rollback_and_rollback_failure_surface_error(tmp_path: Path) -> None:
    """Scenario 6: Verify failure triggers rollback; rollback failure triggers CRITICAL ERROR."""
    now_dt = datetime(2026, 12, 7, 15, 45, 0)
    save_collector_selection(tmp_path, ["KEC"], source="test")
    _seed_clean_days(tmp_path, ["KEC"], now_ist=now_dt, days=1)
    write_candles(
        tmp_path,
        "KEC",
        _to_epoch_rows([("2026-12-07 09:15:00", 285.9, 287.95, 285.8, 286.4, 177616)]),
    )

    # 6a: Post-write verification fails -> rolls back automatically to exact pre-repair OHLCV.
    def _fail_verify(_p: Path, _s: str, _t: str) -> None:
        raise RuntimeError("Simulated post-write corruption")

    rb = guarded_replace_15m_candle(
        tmp_path,
        "KEC",
        "2026-12-07 09:15:00",
        (284.35, 288.05, 283.5, 286.2, 206986),
        now_ist=now_dt,
        create_rollback_copy=True,
        post_write_verify_hook=_fail_verify,
    )
    assert rb["ok"] is False
    assert rb["rolled_back"] is True
    assert rb["rollback_failed"] is False
    assert _read_db_rows(tmp_path, "KEC")["2026-12-07 09:15:00"] == (
        285.9,
        287.95,
        285.8,
        286.4,
        177616,
    )

    health = CandleDataHealthService(tmp_path, checked_days=2).build_health_snapshot(
        now_ist=now_dt, ec2_status={"state": "HEALTHY", "unacked_rows": 0}, broker_connected=True
    )
    assert health["overall_state"] == "ERROR"
    assert health["zero_gaps_verified"] is False

    # 6b: Rollback itself also fails -> MUST report rollback_failed=True and keep Health=ERROR.
    def _fail_rollback(_p: Path, _t: str) -> None:
        raise OSError("Simulated disk I/O error during rollback")

    rb_fail = guarded_replace_15m_candle(
        tmp_path,
        "KEC",
        "2026-12-07 09:15:00",
        (284.35, 288.05, 283.5, 286.2, 206986),
        now_ist=now_dt,
        create_rollback_copy=False,
        post_write_verify_hook=_fail_verify,
        rollback_hook=_fail_rollback,
    )
    assert rb_fail["ok"] is False
    assert rb_fail["rolled_back"] is False
    assert rb_fail["rollback_failed"] is True
    assert candle_health_alerts_path(tmp_path).is_file()
    h_err = CandleDataHealthService(tmp_path, checked_days=2).build_health_snapshot(
        now_ist=now_dt, ec2_status={"state": "HEALTHY", "unacked_rows": 0}, broker_connected=True
    )
    assert h_err["overall_state"] == "ERROR"


def test_duplicate_retry_idempotent_no_duplicate_writes_or_alerts(tmp_path: Path) -> None:
    """Scenario 7: Re-running repair & sync cycles never duplicates JSONL rows or overwrites."""
    now_dt = datetime(2026, 12, 7, 15, 45, 0)
    save_collector_selection(tmp_path, ["KEC"], source="test")
    _seed_clean_days(tmp_path, ["KEC"], now_ist=now_dt, days=1)
    write_candles(
        tmp_path,
        "KEC",
        _to_epoch_rows([("2026-12-07 09:15:00", 285.9, 287.95, 285.8, 286.4, 177616)]),
    )
    clean_bar = (284.35, 288.05, 283.5, 286.2, 206986)

    r1 = guarded_replace_15m_candle(
        tmp_path, "KEC", "2026-12-07 09:15:00", clean_bar, now_ist=now_dt
    )
    assert r1["ok"] is True and r1["changed"] is True

    mm_file = sync_mismatch_dir(tmp_path) / "KEC.jsonl"
    rev_file = tmp_path / "live" / "candle_revisions" / "KEC.jsonl"
    mm_count_1 = len(mm_file.read_text(encoding="utf-8").splitlines())
    rev_count_1 = len(rev_file.read_text(encoding="utf-8").splitlines())

    r2 = guarded_replace_15m_candle(
        tmp_path, "KEC", "2026-12-07 09:15:00", clean_bar, now_ist=now_dt
    )
    r3 = guarded_replace_15m_candle(
        tmp_path, "KEC", "2026-12-07 09:15:00", clean_bar, now_ist=now_dt
    )
    assert r2["ok"] and r2["idempotent"] and not r2["changed"]
    assert r3["ok"] and r3["idempotent"] and not r3["changed"]
    assert len(mm_file.read_text(encoding="utf-8").splitlines()) == mm_count_1
    assert len(rev_file.read_text(encoding="utf-8").splitlines()) == rev_count_1
    assert summarize_unresolved_mismatches(sync_mismatch_dir(tmp_path), "KEC")[0] == 0


def test_broker_later_revision_and_ambiguous_source_forbidden(tmp_path: Path) -> None:
    """Scenario 8: Settled row later revision & ambiguous source keep local + manual review."""
    now_dt = datetime(2026, 12, 7, 15, 45, 0)
    save_collector_selection(tmp_path, ["KEC"], source="test")
    _seed_clean_days(tmp_path, ["KEC"], now_ist=now_dt, days=3)

    # Settled bar with higher volume than broker's revised bar (NOT partial-tick signature,
    # NOT live-tick-written) + older age > policy -> MUST NOT auto-overwrite!
    old_stamp = "2026-12-04 09:15:00"
    _seed_rows(
        tmp_path,
        "KEC",
        [(old_stamp, 280.0, 285.0, 279.0, 284.0, 500000)],
    )
    res_settled = guarded_replace_15m_candle(
        tmp_path,
        "KEC",
        old_stamp,
        (280.0, 284.5, 279.5, 283.0, 420000),
        source_label="ec2_buffer",
        now_ist=now_dt,
        policy=ConflictResolutionPolicy(max_auto_correct_age_s=86400.0),
    )
    assert res_settled["ok"] is False
    assert res_settled["manual_review_required"] is True
    assert _read_db_rows(tmp_path, "KEC")[old_stamp] == (280.0, 285.0, 279.0, 284.0, 500000)

    # Ambiguous source also forbidden!
    ambig_src = guarded_replace_15m_candle(
        tmp_path,
        "KEC",
        "2026-12-07 09:15:00",
        (200.0, 202.0, 199.0, 201.0, 999999),
        source_label="ambiguous",
        now_ist=now_dt,
    )
    assert ambig_src["ok"] is False
    assert ambig_src["action"] == "MANUAL_REVIEW_REQUIRED"


def test_ec2_ack_loss_and_reconnect_conflict_reconciliation(tmp_path: Path) -> None:
    """Scenario 10: EC2 ACK loss recovers idempotently & live-tick conflict repairs."""
    ec2_dir = tmp_path / "ec2"
    pc_dir = tmp_path / "pc"
    ec2_dir.mkdir()
    pc_dir.mkdir()

    day = date(2026, 12, 7)
    now_dt = datetime(2026, 12, 7, 15, 45, 0)
    save_collector_selection(pc_dir, ["KEC"], source="test")
    day_bars = _bars_for_day(day, base_price=285.0)
    # Seed day_bars EXCEPT override 09:15:00 locally as a persisted LIVE_TICK written candle!
    _seed_rows(
        pc_dir,
        "KEC",
        [
            (
                day_bars[0]["date"].strftime("%Y-%m-%d %H:%M:%S"),
                285.9,
                287.95,
                285.8,
                286.4,
                177616,
            )
        ],
    )
    record_live_tick_written_stamp(pc_dir, "KEC", "2026-12-07 09:15:00")

    class _AckFailBufferClient:
        def __init__(self, ec2_svc: EC2CandleBufferService) -> None:
            self._svc = ec2_svc
            self.fail_acks = 1

        def status(self) -> dict[str, Any]:
            return {"ok": True, "status": self._svc.status()}

        def set_subscription(
            self, symbols: list[str], *, expected_version: int | None = None, source: str = "pc"
        ) -> dict[str, Any]:
            return self._svc.set_subscription(
                symbols, expected_version=expected_version, source=source
            )

        def pull_candles(
            self,
            *,
            symbols: list[str] | None = None,
            since_by_symbol: Any = None,
            limit: int = 1500,
        ) -> dict[str, Any]:
            return self._svc.pull_candles(
                symbols=symbols, since_by_symbol=since_by_symbol, limit=limit
            )

        def ack_candles(
            self, items: list[tuple[str, str]], *, ack_token: str = ""
        ) -> dict[str, Any]:
            if self.fail_acks > 0:
                self.fail_acks -= 1
                raise ConnectionError("Simulated ACK network drop")
            return self._svc.ack_candles(items, ack_token=ack_token)

    def _hist_fn(sym: str, iv: str, _lo: datetime, _hi: datetime) -> list[dict[str, Any]]:
        assert sym == "KEC" and iv == "15m"
        return day_bars

    ec2_svc = EC2CandleBufferService(
        ec2_dir,
        history_fn=_hist_fn,
        broker_status_fn=lambda: (True, "fyers:connected"),
        retry_delay_s=0.0,
    )
    ec2_svc.set_subscription(["KEC"], source="test")
    ec2_svc.collect_once(now_ist=now_dt, lookback_days=0)
    assert ec2_svc.status()["unacked_rows"] == 25

    buf_client = _AckFailBufferClient(ec2_svc)
    sync_svc = CandleCollectorSyncService(
        pc_dir, buffer_client=buf_client, direct_history_fn=_hist_fn, backfill_lookback_days=2
    )
    r1 = sync_svc.sync_once(now_ist=now_dt)
    # ACK failed once -> EC2 still keeps 25 unacked rows, yet local 09:15:00 is repaired cleanly!
    assert ec2_svc.status()["unacked_rows"] == 25
    assert "ACK" in r1["last_error"]
    assert _read_db_rows(pc_dir, "KEC")["2026-12-07 09:15:00"] == (
        float(day_bars[0]["open"]),
        float(day_bars[0]["high"]),
        float(day_bars[0]["low"]),
        float(day_bars[0]["close"]),
        int(day_bars[0]["volume"]),
    )

    # Reconnect cycle re-pulls cleanly without duplicating rows/mismatches and ACKs EC2!
    r2 = sync_svc.sync_once(now_ist=now_dt + timedelta(seconds=30))
    assert r2["ok"] is True
    assert r2["collector_health"] == "HEALTHY"
    assert ec2_svc.status()["unacked_rows"] == 0
    assert summarize_unresolved_mismatches(sync_mismatch_dir(pc_dir), "KEC")[0] == 0

    # Coordinator marks reconnect (broker_ready False -> True) due for immediate reconcile!
    coord = MarketLiveCoordinator(pc_dir, enable_background=False)
    coord.select_series("KEC", "15m")
    coord._reconcile_due_symbols.clear()
    coord._last_reconcile_mono["KEC"] = 1e12  # not periodic due
    coord._maybe_reconcile("KEC", broker_ready=False)
    calls: list[str] = []
    coord.service.reconcile_history = lambda s, **_kw: calls.append(s) or {"ok": True}  # type: ignore[method-assign]
    coord._maybe_reconcile("KEC", broker_ready=True)
    assert calls == ["KEC"]
