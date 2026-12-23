"""Tests for REPEATED_REJECTS:GLOBAL lifecycle, recovery verification, and persistence.

Strictly isolated in tmp_path with deterministic IST clocks and zero broker,
EC2, or production D:\\ZerodhaTradingData writes.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from app.services.candle_data_health_service import (
    CandleDataHealthService,
    candle_health_alerts_path,
)
from app.services.candle_sync_client_service import collector_quarantine_path
from app.services.live_market_candle_service import _to_epoch_rows
from data import candle_store
from data.candle_store import write_candles

_RECOVERED_11 = (
    ("AVANTIFEED", 781.55, 804.0, 780.55, 802.4, 2283252),
    ("CRAMC", 220.13, 222.7, 219.92, 220.68, 25934),
    ("DAMCAPITAL", 151.28, 152.5, 151.28, 151.72, 5226),
    ("DCW", 53.59, 53.59, 52.81, 52.87, 400967),
    ("DREDGECORP", 788.75, 789.95, 785.25, 789.4, 2774),
    ("IFCI", 54.36, 54.46, 54.3, 54.34, 280635),
    ("JINDWORLD", 35.32, 35.39, 35.14, 35.21, 14296),
    ("JSWCEMENT", 125.08, 125.25, 124.6, 124.78, 49237),
    ("KAYNES", 2679.5, 2680.0, 2675.1, 2679.6, 13136),
    ("KEC", 309.8, 309.9, 304.55, 305.0, 169283),
    ("LXCHEM", 153.1, 153.25, 152.72, 152.72, 5439),
)


def _write_universe(root: Path, symbols: list[str]) -> None:
    live = root / "live"
    live.mkdir(parents=True, exist_ok=True)
    payload = {
        "kind": "vayren.strategy_universes",
        "version": 2,
        "universes": {
            "obr-c1c4": {
                "instruments": [f"NSE:EQ:{s}" for s in symbols],
                "symbols": [f"NSE:{s}" for s in symbols],
                "unresolved": [],
                "updated_at": "2026-12-15T00:00:00+05:30",
            }
        },
    }
    (live / "strategy_universes.json").write_text(json.dumps(payload), encoding="utf-8")


def _bars_for_day(
    day: date, *, base_price: float = 200.0
) -> list[tuple[str, float, float, float, float, int]]:
    slots, _ = candle_store.expected_closed_15m_slots_for_day(day)
    rows: list[tuple[str, float, float, float, float, int]] = []
    for idx, stamp in enumerate(slots):
        p = base_price + idx * 0.5
        rows.append((stamp, p, p + 1.5, p - 0.5, p + 0.5, 500 + idx * 10))
    return rows


def _seed_healthy_db(
    data_dir: Path, symbols: list[str], *, now_ist: datetime, days_back: int = 14
) -> None:
    for sym in symbols:
        rows: list[tuple[str, float, float, float, float, int]] = []
        for delta in range(days_back, -1, -1):
            day = now_ist.date() - timedelta(days=delta)
            for row in _bars_for_day(day):
                dt = datetime.fromisoformat(row[0])
                if dt + timedelta(minutes=15) <= now_ist:
                    rows.append(row)
        rep = write_candles(data_dir, sym, _to_epoch_rows(rows), interval="15m")
        assert rep.rejected == 0


def _write_single_bar_db(
    data_dir: Path,
    sym: str,
    stamp: str,
    o: float,
    h: float,
    low: float,
    c: float,
    vol: int,
) -> None:
    rep = write_candles(data_dir, sym, _to_epoch_rows([(stamp, o, h, low, c, vol)]), interval="15m")
    assert rep.rejected == 0


def _qrec(
    sym: str,
    raw_stamp: str,
    recorded_at: str,
    *,
    reason: str = "unclosed_or_future_bar",
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "recorded_at": recorded_at,
        "symbol": sym,
        "raw_stamp": raw_stamp,
        "reason": reason,
        "payload": payload
        if payload is not None
        else {
            "symbol": sym,
            "candle_time": raw_stamp,
            "interval": "15m",
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.5,
            "volume": 1000,
            "source": "fyers",
        },
    }


def _write_quarantine(root: Path, lines: list[str]) -> Path:
    qpath = collector_quarantine_path(root)
    qpath.parent.mkdir(parents=True, exist_ok=True)
    qpath.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return qpath


def _read_alerts(root: Path) -> dict[str, Any]:
    return json.loads(candle_health_alerts_path(root).read_text(encoding="utf-8"))


def _recovered_11_records() -> list[dict[str, Any]]:
    return [
        _qrec(
            sym,
            "2026-12-14 09:45:00",
            "2026-12-14T10:00:06.555348+05:30",
            reason="unclosed_or_future_bar",
            payload={
                "symbol": sym,
                "candle_time": "2026-12-14 09:45:00",
                "interval": "15m",
                "open": o,
                "high": h,
                "low": low,
                "close": c,
                "volume": vol,
                "source": "fyers",
            },
        )
        for sym, o, h, low, c, vol in _RECOVERED_11
    ]


def _unresolved_2_records() -> list[dict[str, Any]]:
    return [
        _qrec(
            "DALBHARAT",
            "2026-10-01 09:15:00",
            "2026-12-15T08:51:38.450178+05:30",
            reason="invalid_ohlcv_or_grid",
            payload={
                "date": "2026-10-01 09:15:00",
                "open": 1672.0,
                "high": 1662.1,
                "low": 1640.2,
                "close": 1648.2,
                "volume": 1725,
            },
        ),
        _qrec(
            "GENUSPOWER",
            "2026-10-19 09:15:00",
            "2026-12-15T09:01:16.477553+05:30",
            reason="invalid_ohlcv_or_grid",
            payload={
                "date": "2026-10-19 09:15:00",
                "open": 291.7,
                "high": 289.9,
                "low": 285.0,
                "close": 286.0,
                "volume": 75652,
            },
        ),
    ]


def test_same_rejection_100x_counts_once_and_skips_alert_rewrites(
    tmp_path: Path, monkeypatch: Any
) -> None:
    data_dir = tmp_path / "data"
    _write_universe(data_dir, ["KEC"])
    rec_base = datetime(2026, 12, 15, 9, 0, 0)
    # Append the exact same rejection 100 times with increasing recorded_at stamps.
    recs = [
        _qrec(
            "KEC",
            "2026-12-15 08:45:00",
            (rec_base + timedelta(minutes=15 * i)).isoformat() + "+05:30",
            reason="invalid_ohlcv_or_grid",
        )
        for i in range(100)
    ]
    _write_quarantine(data_dir, [json.dumps(r) for r in recs])

    # Default threshold=5 -> 1 unique event does not fire alert.
    svc_default = CandleDataHealthService(data_dir)
    snap0 = svc_default.build_health_snapshot(
        now_ist=datetime(2026, 12, 22, 14, 0), ec2_status={}, broker_connected=True
    )
    assert snap0["quarantine_recent_count"] == 1
    assert snap0["quarantine_diagnostics"]["duplicate_events_collapsed"] == 99
    assert all(a["code"] != "REPEATED_REJECTS" for a in snap0["alerts"])

    # With threshold=1, evaluate 100 health checks: occurrences stays 1, last_seen_at
    # stays anchored to the first event timestamp, and alert JSON is written only once.
    import app.services.candle_data_health_service as mod

    writes = 0
    real_write = mod.atomic_write_json

    def counted_write(path: Path, payload: Any) -> None:
        nonlocal writes
        if path.name == "candle_health_alerts.json":
            writes += 1
        real_write(path, payload)

    monkeypatch.setattr(mod, "atomic_write_json", counted_write)
    svc = CandleDataHealthService(data_dir, reject_warn_threshold=1)
    now0 = datetime(2026, 12, 22, 14, 0)
    snap: dict[str, Any] = {}
    for i in range(100):
        snap = svc.build_health_snapshot(
            now_ist=now0 + timedelta(minutes=i), ec2_status={}, broker_connected=True
        )
    alert = next(a for a in snap["alerts"] if a["code"] == "REPEATED_REJECTS")
    assert alert["occurrences"] == 1
    assert alert["last_seen_at"] == rec_base.isoformat()
    assert alert["first_seen_at"] == rec_base.isoformat()
    assert writes == 1
    assert snap["quarantine_new_count"] == 0
    assert snap["quarantine_last_event_at"] == rec_base.isoformat()


def test_one_genuinely_new_rejection_bumps_occurrences_to_event_time(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _write_universe(data_dir, ["KEC"])
    initial = [
        _qrec(
            "KEC",
            f"2026-12-15 09:{15 if i < 1 else 30}:00",
            f"2026-12-15T10:{i:02d}:00+05:30",
            reason=f"invalid_{i}",
        )
        for i in range(5)
    ]
    _write_quarantine(data_dir, [json.dumps(r) for r in initial])
    svc = CandleDataHealthService(data_dir)
    s1 = svc.build_health_snapshot(
        now_ist=datetime(2026, 12, 22, 14, 0), ec2_status={}, broker_connected=True
    )
    a1 = next(a for a in s1["alerts"] if a["code"] == "REPEATED_REJECTS")
    assert a1["occurrences"] == 1
    assert a1["last_seen_at"] == "2026-12-15T10:04:00"
    assert s1["quarantine_new_count"] == 5

    # Repeating health check without new rejection does not bump.
    s2 = svc.build_health_snapshot(
        now_ist=datetime(2026, 12, 22, 14, 15), ec2_status={}, broker_connected=True
    )
    a2 = next(a for a in s2["alerts"] if a["code"] == "REPEATED_REJECTS")
    assert a2["occurrences"] == 1
    assert a2["last_seen_at"] == "2026-12-15T10:04:00"
    assert s2["quarantine_new_count"] == 0

    # Append 1 genuinely new rejection recorded at 14:17:00 while poll runs at 14:30:00.
    extra = _qrec(
        "KEC",
        "2026-12-22 14:00:00",
        "2026-12-22T14:17:00+05:30",
        reason="invalid_ohlcv_or_grid",
    )
    _write_quarantine(data_dir, [json.dumps(r) for r in [*initial, extra]])
    s3 = svc.build_health_snapshot(
        now_ist=datetime(2026, 12, 22, 14, 30), ec2_status={}, broker_connected=True
    )
    a3 = next(a for a in s3["alerts"] if a["code"] == "REPEATED_REJECTS")
    assert a3["occurrences"] == 2
    assert a3["last_seen_at"] == "2026-12-22T14:17:00"
    assert s3["quarantine_recent_count"] == 6
    assert s3["quarantine_new_count"] == 1


def test_eleven_recovered_candles_clear_active_error(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _write_universe(data_dir, [sym for sym, *_ in _RECOVERED_11 if sym != "JINDWORLD"])
    for sym, o, h, low, c, vol in _RECOVERED_11:
        _write_single_bar_db(data_dir, sym, "2026-12-14 09:45:00", o, h, low, c, vol)
    _write_quarantine(data_dir, [json.dumps(r) for r in _recovered_11_records()])

    snap = CandleDataHealthService(data_dir).build_health_snapshot(
        now_ist=datetime(2026, 12, 22, 14, 0), ec2_status={}, broker_connected=True
    )
    assert snap["quarantine_recovered_count"] == 11
    assert snap["quarantine_recent_count"] == 0
    assert snap["quarantine_historical_count"] == 0
    assert snap["overall_state"] != "ERROR"
    assert all(a["code"] != "REPEATED_REJECTS" for a in snap["alerts"])


def test_two_unresolved_historical_candles_stay_visible_without_alerting(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _write_universe(data_dir, ["KEC"])
    qpath = _write_quarantine(data_dir, [json.dumps(r) for r in _unresolved_2_records()])
    raw_before = qpath.read_bytes()

    svc = CandleDataHealthService(data_dir)
    s1 = svc.build_health_snapshot(
        now_ist=datetime(2026, 12, 22, 14, 0), ec2_status={}, broker_connected=True
    )
    s2 = svc.build_health_snapshot(
        now_ist=datetime(2026, 12, 22, 14, 30), ec2_status={}, broker_connected=True
    )
    assert s1["quarantine_recent_count"] == 2
    assert s1["quarantine_recovered_count"] == 0
    assert s1["quarantine_new_count"] == 0
    assert all(a["code"] != "REPEATED_REJECTS" for a in s1["alerts"])
    samples = s2["quarantine_diagnostics"]["unresolved_samples"]
    assert [(x["symbol"], x["raw_stamp"]) for x in samples] == [
        ("DALBHARAT", "2026-10-01 09:15:00"),
        ("GENUSPOWER", "2026-10-19 09:15:00"),
    ]
    assert qpath.read_bytes() == raw_before


def test_mixed_recovered_and_unresolved_scenarios(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _write_universe(data_dir, ["KEC"])
    for sym, o, h, low, c, vol in _RECOVERED_11:
        _write_single_bar_db(data_dir, sym, "2026-12-14 09:45:00", o, h, low, c, vol)
    mixed_13 = [*_recovered_11_records(), *_unresolved_2_records()]
    qpath = _write_quarantine(data_dir, [json.dumps(r) for r in mixed_13])
    raw_before = qpath.read_bytes()

    # Seed legacy active alert with 68 occurrences; 11 recovered + 2 unresolved -> resolves.
    alerts_p = candle_health_alerts_path(data_dir)
    alerts_p.parent.mkdir(parents=True, exist_ok=True)
    alerts_p.write_text(
        json.dumps(
            {
                "kind": "vayren.candle_health_alerts",
                "version": 1,
                "records": {
                    "REPEATED_REJECTS:GLOBAL": {
                        "key": "REPEATED_REJECTS:GLOBAL",
                        "source": "LOCAL_PC",
                        "code": "REPEATED_REJECTS",
                        "severity": "WARNING",
                        "symbol": "",
                        "first_seen_at": "2026-12-14T10:21:45.863390",
                        "last_seen_at": "2026-12-22T13:58:41.671892",
                        "occurrences": 68,
                        "evidence": "13 recent rejected/quarantined 15m bars",
                        "next_action": "Review quarantine JSONL.",
                        "active": True,
                        "resolved_at": "",
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    svc = CandleDataHealthService(data_dir)
    s_resolved = svc.build_health_snapshot(
        now_ist=datetime(2026, 12, 22, 14, 0), ec2_status={}, broker_connected=True
    )
    assert s_resolved["quarantine_recovered_count"] == 11
    assert s_resolved["quarantine_recent_count"] == 2
    assert all(a["code"] != "REPEATED_REJECTS" for a in s_resolved["alerts"])
    persisted = _read_alerts(data_dir)["records"]["REPEATED_REJECTS:GLOBAL"]
    assert persisted["active"] is False
    assert persisted["resolved_at"] == "2026-12-22T14:00:00"
    assert persisted["occurrences"] == 68
    assert qpath.read_bytes() == raw_before

    # Mixed with >= 5 still unresolved stays active with accurate counts.
    extra_unresolved = [
        _qrec(f"BAD{i}", "2026-12-20 09:15:00", "2026-12-20T09:31:00+05:30", reason="invalid")
        for i in range(3)
    ]
    _write_quarantine(data_dir, [json.dumps(r) for r in [*mixed_13, *extra_unresolved]])
    s_active = svc.build_health_snapshot(
        now_ist=datetime(2026, 12, 22, 14, 5), ec2_status={}, broker_connected=True
    )
    assert s_active["quarantine_recovered_count"] == 11
    assert s_active["quarantine_recent_count"] == 5
    alert = next(a for a in s_active["alerts"] if a["code"] == "REPEATED_REJECTS")
    assert alert["occurrences"] == 1
    assert "5 active unresolved" in alert["evidence"]
    assert "11 recovered" in alert["evidence"]


def test_expired_14d_window_ages_out_and_auto_resolves(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _write_universe(data_dir, ["KEC"])
    recs = [
        _qrec(
            "KEC",
            f"2026-12-01 09:{15 + (i % 2) * 15}:00",
            f"2026-12-01T10:{i:02d}:00+05:30",
            reason=f"bad_{i}",
        )
        for i in range(6)
    ]
    _write_quarantine(data_dir, [json.dumps(r) for r in recs])

    svc = CandleDataHealthService(data_dir)
    # Within 14d window -> active alert.
    s_in = svc.build_health_snapshot(
        now_ist=datetime(2026, 12, 10, 12, 0), ec2_status={}, broker_connected=True
    )
    assert any(a["code"] == "REPEATED_REJECTS" for a in s_in["alerts"])
    assert s_in["quarantine_recent_count"] == 6
    assert s_in["quarantine_historical_count"] == 0

    # Past 14d window -> moves to historical, auto-resolves, remains visible in diagnostics.
    s_out = svc.build_health_snapshot(
        now_ist=datetime(2026, 12, 16, 12, 0), ec2_status={}, broker_connected=True
    )
    assert all(a["code"] != "REPEATED_REJECTS" for a in s_out["alerts"])
    assert s_out["quarantine_recent_count"] == 0
    assert s_out["quarantine_historical_count"] == 6
    assert s_out["quarantine_diagnostics"]["unresolved_historical"] == 6
    rec = _read_alerts(data_dir)["records"]["REPEATED_REJECTS:GLOBAL"]
    assert rec["active"] is False
    assert rec["resolved_at"] == "2026-12-16T12:00:00"


def test_new_rejection_after_auto_resolution_reopens_cleanly(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _write_universe(data_dir, ["KEC"])
    first_burst = [
        _qrec(
            f"SYM{i}",
            "2026-12-01 09:15:00",
            "2026-12-01T10:00:00+05:30",
            reason="invalid_ohlcv_or_grid",
        )
        for i in range(5)
    ]
    _write_quarantine(data_dir, [json.dumps(r) for r in first_burst])
    svc = CandleDataHealthService(data_dir)
    s1 = svc.build_health_snapshot(
        now_ist=datetime(2026, 12, 5, 12, 0), ec2_status={}, broker_connected=True
    )
    assert any(a["code"] == "REPEATED_REJECTS" for a in s1["alerts"])

    # Resolve all 5 via valid DB rows.
    for i in range(5):
        _write_single_bar_db(
            data_dir, f"SYM{i}", "2026-12-01 09:15:00", 100.0, 102.0, 99.0, 101.0, 500
        )
    s2 = svc.build_health_snapshot(
        now_ist=datetime(2026, 12, 5, 12, 15), ec2_status={}, broker_connected=True
    )
    assert all(a["code"] != "REPEATED_REJECTS" for a in s2["alerts"])
    assert _read_alerts(data_dir)["records"]["REPEATED_REJECTS:GLOBAL"]["active"] is False

    # New burst opens a brand-new active episode with occurrences=1 and resolved_at="".
    second_burst = [
        _qrec(
            f"NEW{i}",
            "2026-12-06 09:15:00",
            f"2026-12-06T09:3{i}:00+05:30",
            reason="invalid_ohlcv_or_grid",
        )
        for i in range(5)
    ]
    _write_quarantine(data_dir, [json.dumps(r) for r in [*first_burst, *second_burst]])
    s3 = svc.build_health_snapshot(
        now_ist=datetime(2026, 12, 6, 10, 0), ec2_status={}, broker_connected=True
    )
    alert = next(a for a in s3["alerts"] if a["code"] == "REPEATED_REJECTS")
    assert alert["occurrences"] == 1
    assert alert["first_seen_at"] == "2026-12-06T09:30:00"
    assert alert["last_seen_at"] == "2026-12-06T09:34:00"
    assert _read_alerts(data_dir)["records"]["REPEATED_REJECTS:GLOBAL"]["resolved_at"] == ""


def test_restart_persistence_and_legacy_v1_compatibility(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _write_universe(data_dir, ["KEC"])
    unresolved_5 = [
        _qrec(
            f"ERR{i}",
            "2026-12-20 09:15:00",
            "2026-12-20T09:31:00+05:30",
            reason="invalid_ohlcv_or_grid",
        )
        for i in range(5)
    ]
    _write_quarantine(data_dir, [json.dumps(r) for r in unresolved_5])

    # Pre-seed legacy v1 record lacking seen_event_keys/last_event_at/c_stat_quarantined_count.
    alerts_p = candle_health_alerts_path(data_dir)
    alerts_p.parent.mkdir(parents=True, exist_ok=True)
    alerts_p.write_text(
        json.dumps(
            {
                "kind": "vayren.candle_health_alerts",
                "version": 1,
                "records": {
                    "REPEATED_REJECTS:GLOBAL": {
                        "key": "REPEATED_REJECTS:GLOBAL",
                        "source": "LOCAL_PC",
                        "code": "REPEATED_REJECTS",
                        "severity": "WARNING",
                        "symbol": "",
                        "first_seen_at": "2026-12-14T10:21:45.863390",
                        "last_seen_at": "2026-12-22T13:58:41.671892",
                        "occurrences": 68,
                        "evidence": "legacy",
                        "next_action": "Review.",
                        "active": True,
                        "resolved_at": "",
                    },
                    "SYNC_STALLED:GLOBAL": {
                        "key": "SYNC_STALLED:GLOBAL",
                        "source": "LOCAL_PC",
                        "code": "SYNC_STALLED",
                        "severity": "WARNING",
                        "symbol": "",
                        "first_seen_at": "2026-12-21T17:31:01",
                        "last_seen_at": "2026-12-21T17:31:01",
                        "occurrences": 1,
                        "evidence": "old stall",
                        "next_action": "Sync.",
                        "active": False,
                        "resolved_at": "2026-12-21T18:25:11",
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    # First instance adopts keys without bumping occurrences or overwriting last_seen_at.
    svc1 = CandleDataHealthService(data_dir)
    s1 = svc1.build_health_snapshot(
        now_ist=datetime(2026, 12, 22, 14, 0), ec2_status={}, broker_connected=True
    )
    a1 = next(a for a in s1["alerts"] if a["code"] == "REPEATED_REJECTS")
    assert a1["occurrences"] == 68
    assert a1["last_seen_at"] == "2026-12-22T13:58:41.671892"
    # Existing resolved history preserved.
    assert "SYNC_STALLED:GLOBAL" in _read_alerts(data_dir)["records"]

    # Simulated restart: brand-new service instance reloads state without bumping.
    svc2 = CandleDataHealthService(data_dir)
    mtime_before = alerts_p.stat().st_mtime_ns
    s2 = svc2.build_health_snapshot(
        now_ist=datetime(2026, 12, 22, 15, 0), ec2_status={}, broker_connected=True
    )
    a2 = next(a for a in s2["alerts"] if a["code"] == "REPEATED_REJECTS")
    assert a2["occurrences"] == 68
    assert a2["last_seen_at"] == "2026-12-22T13:58:41.671892"
    assert alerts_p.stat().st_mtime_ns == mtime_before


def test_healthy_system_with_historical_and_recovered_records(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    now_dt = datetime(2026, 12, 22, 15, 35)
    _write_universe(data_dir, ["KEC"])
    _seed_healthy_db(data_dir, ["KEC"], now_ist=now_dt, days_back=14)
    for sym, o, h, low, c, vol in _RECOVERED_11:
        if sym != "KEC":
            _write_single_bar_db(data_dir, sym, "2026-12-14 09:45:00", o, h, low, c, vol)
    historical = [
        _qrec(
            "HIST",
            f"2026-10-01 09:{15 + (i % 2) * 15}:00",
            "2026-10-01T10:00:00+05:30",
            reason=f"old_{i}",
        )
        for i in range(6)
    ]
    _write_quarantine(data_dir, [json.dumps(r) for r in [*_recovered_11_records(), *historical]])

    snap = CandleDataHealthService(data_dir).build_health_snapshot(
        now_ist=now_dt, ec2_status={"unacked_rows": 0}, broker_connected=True
    )
    assert snap["overall_state"] == "HEALTHY"
    assert snap["zero_gaps_verified"] is True
    assert snap["alerts"] == []
    assert snap["quarantine_recent_count"] == 0
    assert snap["quarantine_recovered_count"] == 11
    assert snap["quarantine_historical_count"] == 6


def test_fail_closed_unparseable_and_invalid_db_plus_cache_invalidation(
    tmp_path: Path, monkeypatch: Any
) -> None:
    data_dir = tmp_path / "data"
    _write_universe(data_dir, ["KEC"])
    rec = _qrec(
        "DALBHARAT",
        "2026-10-01 09:15:00",
        "2026-12-15T08:51:38+05:30",
        reason="invalid_ohlcv_or_grid",
    )
    # Write a DB row with INVALID OHLCV (open > high) -> must NOT count as recovered.
    bad_db = data_dir / "DALBHARAT.db"
    con = sqlite3.connect(str(bad_db))
    try:
        con.execute(
            "CREATE TABLE ohlcv (candle_time TEXT PRIMARY KEY, open REAL, high REAL, "
            "low REAL, close REAL, volume INTEGER)"
        )
        con.execute(
            "INSERT INTO ohlcv VALUES (?, ?, ?, ?, ?, ?)",
            ("2026-10-01 09:15:00", 1672.0, 1662.1, 1640.2, 1648.2, 1725),
        )
        con.commit()
    finally:
        con.close()

    _write_quarantine(
        data_dir,
        [
            json.dumps(rec),
            "{NOT_VALID_JSON",
            json.dumps(_qrec("MISS", "2026-12-15 09:15:00", "2026-12-15T09:31:00+05:30")),
        ],
    )

    import app.services.candle_data_health_service as mod

    db_checks = 0
    real_check = mod._read_verified_15m_candle_dt_ro

    def counted_check(d: Path, s: str, ts: str) -> datetime | None:
        nonlocal db_checks
        db_checks += 1
        return real_check(d, s, ts)

    monkeypatch.setattr(mod, "_read_verified_15m_candle_dt_ro", counted_check)
    svc = CandleDataHealthService(data_dir)
    s1 = svc.build_health_snapshot(
        now_ist=datetime(2026, 12, 22, 14, 0), ec2_status={}, broker_connected=True
    )
    assert s1["quarantine_recent_count"] == 3
    assert s1["quarantine_recovered_count"] == 0
    first_checks = db_checks
    assert first_checks == 2

    # Unchanged JSONL + unchanged DB stats -> zero re-queries.
    s2 = svc.build_health_snapshot(
        now_ist=datetime(2026, 12, 22, 14, 5), ec2_status={}, broker_connected=True
    )
    assert s2["quarantine_recovered_count"] == 0
    assert db_checks == first_checks

    # Repair DALBHARAT row in DB -> stat changes -> cache invalidates -> recovered=1.
    con2 = sqlite3.connect(str(bad_db))
    try:
        con2.execute("UPDATE ohlcv SET high = 1675.0 WHERE candle_time = '2026-10-01 09:15:00'")
        con2.commit()
    finally:
        con2.close()
    s3 = svc.build_health_snapshot(
        now_ist=datetime(2026, 12, 22, 14, 10), ec2_status={}, broker_connected=True
    )
    assert s3["quarantine_recovered_count"] == 1
    assert s3["quarantine_recent_count"] == 2
    assert db_checks == first_checks + 1
