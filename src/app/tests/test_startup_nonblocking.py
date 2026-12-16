"""Regression tests for non-blocking desktop startup and zero-probe guards.

Covers:
1. ``allow_network_probe=False`` makes strictly 0 EC2/broker network calls.
2. 22 selected stocks x 10-year MAX range never blocks ``get_market_snapshot`` or
   ``_download_snapshot(fast=True)`` on multi-year SQLite coverage scans.
3. EC2 slow / offline during startup never hangs or breaks startup snapshot.
4. Corrupt local SQLite DB never crashes or stalls startup snapshot.
5. Stale background coverage generation result is discarded without repainting
   newer selection state, while releasing ``_lock`` during DB scans.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from app.services.historical_download_service import HistoricalDownloadService  # noqa: E402
from broker.common import remote_history  # noqa: E402
from data import download_broker_adapter  # noqa: E402


def _seed_15m_db(path: Path, rows: list[tuple[str, float, float, float, float, int]]) -> None:
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS ohlcv (candle_time TEXT PRIMARY KEY, "
            "open REAL, high REAL, low REAL, close REAL, volume INTEGER)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS history_boundaries (boundary_type TEXT PRIMARY KEY, "
            "boundary_date TEXT NOT NULL, verified INTEGER NOT NULL DEFAULT 1, "
            "verified_at TEXT NOT NULL)"
        )
        conn.execute("CREATE TABLE IF NOT EXISTS non_trading (date_str TEXT, interval TEXT)")
        conn.executemany(
            "INSERT OR REPLACE INTO ohlcv(candle_time, open, high, low, close, volume) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            rows,
        )
        conn.commit()


def test_allow_network_probe_false_makes_zero_remote_calls(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Even with remote credentials present, allow_network_probe=False must do 0 RPCs."""
    monkeypatch.setenv("VAYREN_REMOTE_URL", "wss://example.invalid:8443/ws")
    monkeypatch.setenv("VAYREN_REMOTE_TOKEN", "test-token-value")
    monkeypatch.setattr(remote_history, "_SYNCED_SESSION", None)
    monkeypatch.setattr(remote_history, "_SYNCED_AT", 0.0)
    monkeypatch.setattr(remote_history, "_REMOTE_STATUS_CACHE", None)

    calls: list[str] = []

    def _forbid_status(*_args: Any, **_kwargs: Any) -> Any:
        calls.append("remote_broker_status")
        raise AssertionError("network status probe forbidden when allow_network_probe=False")

    class _ForbidAdapter:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            calls.append("RemoteBrokerHistoryAdapter")
            raise AssertionError("network history adapter forbidden when allow_network_probe=False")

    monkeypatch.setattr(download_broker_adapter, "remote_broker_status", _forbid_status)
    monkeypatch.setattr(download_broker_adapter, "RemoteBrokerHistoryAdapter", _ForbidAdapter)
    monkeypatch.setattr(remote_history, "remote_broker_status", _forbid_status)

    cap = download_broker_adapter.resolve_broker_history_capability(
        None,
        "fyers",
        "15m",
        session_snapshot=None,
        adapter=None,
        requested_from=datetime(2016, 12, 8),
        requested_to=datetime(2026, 12, 6),
        probe_symbol="RELIANCE",
        allow_network_probe=False,
    )
    assert cap.proven is False
    assert cap.source in ("capability_unprobed", "unprobed")
    assert calls == []

    svc = HistoricalDownloadService(str(tmp_path), None)
    svc.refresh_universe(["RELIANCE", "INFY"])
    svc.handle_wire("dl:select:RELIANCE")
    assert svc._resolve_capability(allow_network_probe=False) is None
    svc._broker_id = "fyers"
    resolved = svc._resolve_capability(allow_network_probe=False)
    assert resolved is not None
    assert resolved.proven is False
    assert calls == []


def test_22_selected_max_range_fast_snapshot_does_not_scan_or_probe(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Startup snapshot with 22 selected stocks x MAX skips 10y DB coverage scan and probes."""
    symbols = [f"STK{i:02d}" for i in range(1, 23)]
    for sym in symbols:
        _seed_15m_db(
            tmp_path / f"{sym}.db",
            [("2026-12-04 09:15:00", 100.0, 102.0, 99.0, 101.0, 500)],
        )
    (tmp_path / ".download_state.json").write_text(
        json.dumps(
            {
                "ui_selection": {
                    "source": "NSE Symbols",
                    "selected": symbols,
                    "stock_mode": "custom",
                }
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("VAYREN_REMOTE_URL", "wss://example.invalid:8443/ws")
    monkeypatch.setenv("VAYREN_REMOTE_TOKEN", "test-token-value")
    monkeypatch.setattr(remote_history, "_SYNCED_SESSION", None)
    monkeypatch.setattr(remote_history, "_SYNCED_AT", 0.0)
    monkeypatch.setattr(remote_history, "_REMOTE_STATUS_CACHE", None)

    def _forbid_net(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("fast startup snapshot must not touch EC2 network")

    monkeypatch.setattr(remote_history, "_remote_snapshot_broker", _forbid_net)
    monkeypatch.setattr(remote_history, "_remote_action_rpc", _forbid_net)

    from app.services.download_universe_service import DownloadUniverseService

    # Catalog sanity requires realistic NSE-scale row count (~1000+) and Zerodha header columns.
    full_catalog = symbols + [f"EXTRA{i:04d}" for i in range(1, 1005)]
    header = (
        "instrument_token,exchange_token,tradingsymbol,name,last_price,expiry,strike,"
        "tick_size,lot_size,instrument_type,segment,exchange\n"
    )
    rows_csv = [
        f"{i},{i},{sym},TEST {sym},10,,0,0.05,1,EQ,NSE,NSE"
        for i, sym in enumerate(full_catalog, start=1)
    ]
    payload = header + "\n".join(rows_csv) + "\n"
    universe_svc = DownloadUniverseService(
        tmp_path,
        fetch=lambda: payload,
        refresh_interval_s=0.0,
    )
    svc = HistoricalDownloadService(str(tmp_path), None, universe_service=universe_svc)
    svc.refresh_universe_from_catalog()
    assert len(svc._universe) >= 1000
    scans: list[int] = []
    monkeypatch.setattr(
        svc,
        "_collect_selection_coverage",
        lambda *_a, **_kw: scans.append(1) or {},
    )

    started = time.perf_counter()
    svc.refresh_broker_state(allow_remote=False)
    snap = svc.snapshot(fast=True)
    elapsed_ms = (time.perf_counter() - started) * 1000.0

    assert len(snap["selected"]) == 22
    assert scans == []
    assert snap["coverage_loading"] is True
    assert "22/22 DBs present" in snap["local_coverage"]
    assert elapsed_ms < 500.0, f"fast snapshot took too long: {elapsed_ms:.1f}ms"


def test_ec2_offline_and_corrupt_db_never_break_startup_snapshot(tmp_path: Path) -> None:
    """Startup get_market_snapshot stays responsive even with offline EC2 + corrupt DB."""
    from strategy.instrument_master import catalog_path

    extra = [f"PAD{i:04d}" for i in range(1, 1005)]
    cache = catalog_path(tmp_path)
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(
        json.dumps(
            {
                "kind": "vayren.nse_equity_master",
                "version": 1,
                "source": "kite-instruments-nse",
                "fetched_at": datetime.now(UTC).isoformat(),
                "rejected_rows": 0,
                "symbols": ["HEALTHY", "BROKEN", *extra],
            }
        ),
        encoding="utf-8",
    )
    _seed_15m_db(
        tmp_path / "HEALTHY.db",
        [
            ("2026-12-04 09:15:00", 100.0, 102.0, 99.0, 101.0, 500),
            ("2026-12-04 09:30:00", 101.0, 103.0, 100.0, 102.0, 700),
        ],
    )
    (tmp_path / "BROKEN.db").write_bytes(b"not a valid sqlite database file at all")
    (tmp_path / ".download_state.json").write_text(
        json.dumps(
            {
                "ui_selection": {
                    "source": "NSE Symbols",
                    "selected": ["HEALTHY", "BROKEN"],
                    "stock_mode": "custom",
                }
            }
        ),
        encoding="utf-8",
    )
    strat_dir = tmp_path / "strats"
    strat_dir.mkdir()

    cmds = (
        json.dumps({"type": "get_market_snapshot", "symbol": "BROKEN", "timeframe": "15m"})
        + "\n"
        + json.dumps({"type": "get_market_snapshot", "symbol": "HEALTHY", "timeframe": "15m"})
        + "\n"
        + json.dumps({"type": "shutdown"})
        + "\n"
    )
    started = time.perf_counter()
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.headless",
            "--data-dir",
            str(tmp_path),
            "--strategy-dir",
            str(strat_dir),
        ],
        input=cmds,
        text=True,
        capture_output=True,
        timeout=20,
        cwd=str(ROOT),
        env={
            **dict(os.environ),
            "PYTHONPATH": str(ROOT / "src"),
            # Deliberately unroutable gateway URL + token: startup must NOT stall on it.
            "VAYREN_REMOTE_URL": "wss://192.0.2.1:8443/ws",
            "VAYREN_REMOTE_TOKEN": "offline-test-token",
        },
    )
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    assert proc.returncode == 0, proc.stderr
    assert elapsed_ms < 15000.0, f"startup with offline EC2 + corrupt DB took {elapsed_ms:.0f}ms"
    msgs = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    snaps = [m["data"] for m in msgs if m.get("type") == "market_snapshot"]
    assert len(snaps) == 2
    # Healthy symbol rendered bars honestly even with corrupt sibling DB & unreachable EC2.
    assert snaps[1]["selected_symbol"] == "HEALTHY"
    assert len(snaps[1]["bars"]) == 2
    assert snaps[1]["download"]["coverage_loading"] is True


def test_stale_background_coverage_is_discarded_and_lock_is_released(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Background coverage scans without holding _lock; superseded selection discards result."""
    _seed_15m_db(
        tmp_path / "AAA.db",
        [("2026-12-04 09:15:00", 10.0, 11.0, 9.0, 10.5, 100)],
    )
    _seed_15m_db(
        tmp_path / "BBB.db",
        [("2026-12-04 09:15:00", 20.0, 21.0, 19.0, 20.5, 200)],
    )
    svc = HistoricalDownloadService(str(tmp_path), None)
    svc.refresh_universe(["AAA", "BBB"])
    svc.handle_wire("dl:select:AAA")

    entered = threading.Event()
    release = threading.Event()
    lock_free_during_scan: list[bool] = []
    projected: list[str] = []

    def _slow_scan(*_a: Any, **_kw: Any) -> dict[str, Any]:
        # Must NOT hold svc._lock while performing slow DB/network work.
        acquired = svc._lock.acquire(blocking=False)
        if acquired:
            svc._lock.release()
        lock_free_during_scan.append(acquired)
        entered.set()
        release.wait(timeout=2.0)
        return {
            "total_rows": 999,
            "db_total_rows": 999,
            "requested_label": "stale",
            "local_label": "stale",
            "downloadable_label": "stale",
            "unavailable_label": "stale",
            "remaining_rows_label": "",
            "missing_symbols": [],
            "remaining_symbols": [],
            "sampled": False,
            "remaining_td_total": 0,
            "sample_count": 1,
            "total_dbs": 1,
            "broker_known": False,
            "broker_action": "",
            "has_missing": False,
        }

    monkeypatch.setattr(svc, "_collect_selection_coverage", _slow_scan)
    monkeypatch.setattr(svc, "refresh_broker_state", lambda **_kw: "")
    monkeypatch.setattr(
        svc,
        "_project_coverage_locked",
        lambda *args, **kwargs: projected.append(
            str(((kwargs.get("cov") or (args[0] if args else {})) or {}).get("requested_label"))
        ),
    )

    seq = svc._coverage_seq
    worker = threading.Thread(target=svc._run_scheduled_coverage, args=(seq, False))
    worker.start()
    assert entered.wait(timeout=2.0)
    assert lock_free_during_scan == [True], "scheduled coverage must not hold _lock during scan"

    # Simulate user toggling another stock while scan is running -> supersedes generation.
    svc.handle_wire("dl:select:BBB")
    snap = svc.snapshot(fast=True)
    assert "AAA" in snap["selected"] and "BBB" in snap["selected"]

    release.set()
    worker.join(timeout=2.0)
    assert projected == [], "superseded background scan result must be discarded"
