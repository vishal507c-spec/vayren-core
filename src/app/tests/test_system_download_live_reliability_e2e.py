"""End-to-end reliability scenario tests across SYSTEM, Download, and LIVE."""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from app.services.historical_download_service import HistoricalDownloadService
from app.services.live_trading_service import LiveTradingService
from broker.common import remote_history
from execution.modes import ExecutionMode
from execution.runtime.session import ist_session_date
from remote.server_ops import record_audit_log
from remote.snapshot import build_snapshot

IST = timezone(timedelta(hours=5, minutes=30))


def _write_local_ohlcv(db_file: Path, rows: list[tuple[str, float]]) -> None:
    db_file.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_file))
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS ohlcv ("
            "candle_time TEXT PRIMARY KEY, open REAL, high REAL, "
            "low REAL, close REAL, volume INTEGER)"
        )
        conn.executemany(
            "INSERT OR REPLACE INTO ohlcv (candle_time, open, high, low, close, volume) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [(ts, px, px + 1.0, px - 1.0, px, 100) for ts, px in rows],
        )
        conn.commit()
    finally:
        conn.close()


def test_local_db_first_coverage_offline_and_zero_duplicate_resume(tmp_path: Path) -> None:
    base_ts = datetime(2026, 11, 20, 9, 15, tzinfo=IST)
    sample_rows = [
        ((base_ts + timedelta(minutes=15 * i)).strftime("%Y-%m-%d %H:%M:%S"), 100.0 + i)
        for i in range(40)
    ]
    _write_local_ohlcv(tmp_path / "ADANIENT.db", sample_rows)

    mgr = SimpleNamespace(
        snapshot=lambda: {"active_broker": "fyers"},
        is_connected=lambda _b: False,
        state=lambda _b: {"status": "DISCONNECTED", "reason": "not logged in"},
        get_session_snapshot=lambda _b: {
            "state": "DISCONNECTED",
            "auth_valid": False,
            "version": 1,
        },
        read_only_adapter=lambda _b: None,
    )
    svc = HistoricalDownloadService(str(tmp_path), mgr)
    svc.refresh_universe(["ADANIENT"])

    t0 = time.perf_counter()
    svc.handle_wire("dl:select:ADANIENT")
    snap = svc.snapshot()
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    # Immediate offline local DB coverage check without broker login (<250ms)
    assert elapsed_ms < 250.0
    assert snap["plan"]["rows"] == "40 saved"
    assert "40 candles in selected range" in snap["status"]["cov_rows"]
    assert "20 Nov 2026" in snap["status"]["cov_coverage"]

    # Coverage check works offline with zero errors or LOGIN_REQUIRED
    svc.handle_wire("dl:check-coverage")
    cov_snap = svc.snapshot()
    assert cov_snap["status"]["mode"] == "coverage"
    assert "LOGIN_REQUIRED" not in cov_snap["plan"]["error"]

    # Partial batch commit + cancel/abort survival + zero-duplicate retry resume
    from data.historical_download_engine import CandleDB

    db = CandleDB(str(tmp_path / "ADANIENT.db"))
    db.connect()
    try:
        extra_batch = [
            {
                "date": "2026-11-21 09:15:00",
                "open": 150.0,
                "high": 151.0,
                "low": 149.0,
                "close": 150.5,
                "volume": 100,
            },
            {
                "date": "2026-11-21 09:30:00",
                "open": 151.0,
                "high": 152.0,
                "low": 150.0,
                "close": 151.5,
                "volume": 100,
            },
            {
                "date": "2026-11-21 09:45:00",
                "open": 152.0,
                "high": 153.0,
                "low": 151.0,
                "close": 152.5,
                "volume": 100,
            },
        ]
        # First chunk committed before cancel/drop
        inserted_1 = db.upsert(extra_batch[:2])
        assert inserted_1 == 2
        # Simulate app reopen / fresh CandleDB + retry inserting overlapping + remaining rows
        db_reopened = CandleDB(str(tmp_path / "ADANIENT.db"))
        db_reopened.connect()
        try:
            inserted_retry = db_reopened.upsert(extra_batch)
            assert inserted_retry == 1  # Only the missing tail row; 0 duplicates!
            assert db_reopened.count() == 43
        finally:
            db_reopened.close()
    finally:
        db.close()

    svc._committed_rows = 2
    svc._finish("failed", "2 candle(s) saved · remaining download stopped.")
    err_snap = svc.snapshot()
    assert err_snap["status"]["mode"] == "failed"
    assert "2 candle(s) saved" in err_snap["status"]["error_line"]
    assert "Retry" in err_snap["status"]["error_detail"]


def test_vikran_mismatch_blocks_banner_positions_footer_until_manual_exit_healed(
    monkeypatch: Any, tmp_path: Path
) -> None:
    data_dir = tmp_path / "data"
    candles_dir = data_dir / "candles"
    base_dt = datetime(2026, 11, 20, 9, 15, tzinfo=IST)
    vikran_rows = [
        ((base_dt + timedelta(minutes=30 * i)).strftime("%Y-%m-%d %H:%M:%S"), 100.0 + (i % 5))
        for i in range(130)
    ]
    _write_local_ohlcv(candles_dir / "VIKRAN.db", vikran_rows)
    strat_dir = data_dir / "strategies"
    strat_dir.mkdir(parents=True, exist_ok=True)

    class _FakeLiveBroker:
        name = "fyers"
        account_id = "XV29244"
        capabilities = ("orders.market", "account.positions", "account.open_orders")
        fills: tuple[Any, ...] = ()

        def __init__(self) -> None:
            self.positions_rows: list[dict[str, Any]] = []
            self.orders_rows: list[dict[str, Any]] = []
            self.trade_rows: list[dict[str, Any]] = []
            self.connected = True

        def connect(self) -> None:
            self.connected = True

        def disconnect(self) -> None:
            self.connected = False

        def health(self) -> tuple[bool, str]:
            return True, "ok"

        def cached_health(self) -> tuple[bool, str]:
            return True, "ok"

        def account(self) -> dict[str, Any]:
            return {"account_id": "XV29244", "name": "Test"}

        def funds(self) -> dict[str, Any]:
            return {"equity": 100000.0, "available": 100000.0}

        def positions(self) -> list[dict[str, Any]]:
            return list(self.positions_rows)

        def open_orders(self) -> list[dict[str, Any]]:
            return list(self.orders_rows)

        def trades(self) -> list[dict[str, Any]]:
            return list(self.trade_rows)

        def reconciliation_snapshot(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
            return list(self.positions_rows), list(self.orders_rows)

        def place_order(self, *_a: Any, **_kw: Any) -> str:
            raise AssertionError("Reconciliation must NEVER place counter BUY/SELL orders")

        def cancel_order(self, *_a: Any, **_kw: Any) -> bool:
            return True

        def modify_order(self, *_a: Any, **_kw: Any) -> bool:
            return True

        def stream_events(self) -> tuple[dict[str, Any], ...]:
            return ()

    fake_broker = _FakeLiveBroker()
    monkeypatch.setattr(
        "execution.runtime.session.resolve_broker",
        lambda *_a, **_kw: (fake_broker, ExecutionMode.LIVE, ()),
    )

    live_dir = data_dir / "live"
    live_dir.mkdir(parents=True, exist_ok=True)
    today_date = ist_session_date()
    (live_dir / "live_session.json").write_text(
        json.dumps(
            {
                "config": {
                    "strategy_name": "OBR C1C4",
                    "symbols": ["NSE:VIKRAN"],
                    "timeframe": "30m",
                    "mode": "LIVE",
                    "quantity": 1.0,
                    "capital": 100000.0,
                    "account_confirmed": True,
                    "confirmed_account_id": "XV29244",
                },
                "checkpoints": {
                    "NSE:VIKRAN": {
                        "session_date": today_date,
                        "positions": [
                            {
                                "symbol": "NSE:VIKRAN",
                                "quantity": -3.0,
                                "avg_price": 100.0,
                                "realized_pnl": 0.0,
                            }
                        ],
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    class _BrokerMgr:
        def snapshot(self) -> dict[str, Any]:
            return {"active_broker": "fyers", "fyers": {"connected": True, "status": "CONNECTED"}}

        def state(self, _name: str) -> dict[str, Any]:
            return {"status": "CONNECTED"}

        def is_connected(self, _name: str) -> bool:
            return True

        def get_session_snapshot(self, _name: str) -> dict[str, Any]:
            return {
                "state": "CONNECTED",
                "auth_valid": True,
                "version": 2,
                "account_id": "XV29244",
                "funds": {"available": 100000.0},
            }

        def read_only_adapter(self, _name: str) -> Any:
            return fake_broker

    probe_result = {
        "account": {"account_id": "XV29244"},
        "funds": {"equity": 100000.0},
        "md_faces": {},
    }

    svc = LiveTradingService(data_dir, strategy_dir=strat_dir)
    svc._universes.save("OBR C1C4", ("NSE:VIKRAN",))
    svc._config.symbols = ("NSE:VIKRAN",)
    svc._broker_manager = _BrokerMgr()
    svc._live_venue_id = "fyers"
    monkeypatch.setattr(svc, "_resolve_live_venue_id", lambda *_a: "fyers")
    monkeypatch.setattr(svc, "_probe_live_venue", lambda *_a: probe_result)

    # 1. Pre-start snapshot with open checkpoint position NEVER shows SYNCED
    pre_snap = svc.snapshot()
    assert pre_snap["reconciliation"]["status"] != "SYNCED"
    assert pre_snap["reconciliation"]["blocks_live"] is True
    assert len(pre_snap["positions"]) == 1
    assert pre_snap["positions"][0]["symbol"] == "NSE:VIKRAN"

    # 2. Failed START (no exit fill on FYERS) keeps footer, positions, gates, START banner aligned!
    ok, reasons = svc.start(confirmed=True)
    assert ok is False
    assert any("reconcil" in r.lower() or "local=-3.0" in r for r in reasons)
    fail_snap = svc.snapshot()
    assert fail_snap["reconciliation"]["status"] == "BLOCKED"
    assert fail_snap["reconciliation"]["blocks_live"] is True
    assert len(fail_snap["positions"]) == 1
    assert any("reconcil" in b.lower() for b in fail_snap["start_blockers"])
    remote_proj = build_snapshot(fail_snap)
    assert remote_proj["reconciliation"]["status"] == "REQUIRED"
    assert remote_proj["worker"]["running"] is False

    # 3. Restart service from persisted JSON -> STILL not SYNCED!
    restarted_svc = LiveTradingService(data_dir, strategy_dir=strat_dir)
    restarted_svc._broker_manager = _BrokerMgr()
    restarted_svc._live_venue_id = "fyers"
    monkeypatch.setattr(restarted_svc, "_resolve_live_venue_id", lambda *_a: "fyers")
    monkeypatch.setattr(restarted_svc, "_probe_live_venue", lambda *_a: probe_result)
    restarted_snap = restarted_svc.snapshot()
    assert restarted_snap["reconciliation"]["status"] != "SYNCED"
    assert restarted_snap["reconciliation"]["blocks_live"] is True

    # 4. Now FYERS provides manual exit fill (`BUY 3 @ 98.0`, `trade_id="FT-VIKRAN-HEAL"`)
    fake_broker.trade_rows = [
        {
            "trade_id": "FT-VIKRAN-HEAL",
            "broker_order_id": "SCT-HEAL-1",
            "symbol": "NSE:VIKRAN",
            "side": "BUY",
            "quantity": 3.0,
            "price": 98.0,
            "product": "INTRADAY",
            "account_id": "XV29244",
            "order_tag": "SCT",
        }
    ]
    healed_ok, healed_reasons = restarted_svc.start(confirmed=True)
    assert healed_ok is True, healed_reasons
    healed_snap = restarted_svc.snapshot()
    assert healed_snap["reconciliation"]["status"] == "SYNCED"
    assert healed_snap["reconciliation"]["blocks_live"] is False
    assert healed_snap["positions"] == []
    assert healed_snap["session_status"] == "RUNNING"
    assert healed_snap["worker_alive"] is True
    restarted_svc.stop()


def test_running_never_shown_when_worker_dead() -> None:
    snap = build_snapshot(
        {
            "mode": "LIVE",
            "session_status": "RUNNING",
            "worker_started": True,
            "worker_alive": False,
            "start_blockers": [],
            "reconciliation": {"status": "SYNCED", "blocks_live": False},
        }
    )
    assert snap["strategy"]["status"] == "ERROR"
    assert snap["worker"]["running"] is False
    assert snap["worker"]["status"] == "ERROR"


def test_broker_session_stale_version_rejected_and_audit_status_non_unknown(
    tmp_path: Path,
) -> None:
    remote_history.update_authoritative_broker_session(None)
    try:
        accepted_new = remote_history.update_authoritative_broker_session(
            {"broker_id": "fyers", "state": "CONNECTED", "auth_valid": True, "version": 10},
            gateway_instance_id="gw-1",
        )
        rejected_old = remote_history.update_authoritative_broker_session(
            {"broker_id": "fyers", "state": "LOGIN_REQUIRED", "auth_valid": False, "version": 5},
            gateway_instance_id="gw-1",
        )
        assert accepted_new is True
        assert rejected_old is False
    finally:
        remote_history.update_authoritative_broker_session(None)

    record_audit_log(
        str(tmp_path),
        "health",
        "win",
        {"ok": True, "gateway_status": "HEALTHY", "gateway_instance_id": "gw-1"},
    )
    log_path = tmp_path / "audit_ops.log"
    entry = json.loads(log_path.read_text(encoding="utf-8").strip())
    assert entry["status"] == "HEALTHY"
    assert entry["status"] != "UNKNOWN"


def test_live_trading_service_dec1_unified_reconcile_on_open_reconnect_and_start(
    tmp_path: Path,
) -> None:
    """Unified read-only reconcile runs identically on open, reconnect, and before START."""
    data_dir = tmp_path / "data"
    candles_dir = data_dir / "candles"
    base_dt = datetime(2026, 11, 20, 9, 15, tzinfo=IST)
    sample_rows = [
        ((base_dt + timedelta(minutes=30 * i)).strftime("%Y-%m-%d %H:%M:%S"), 100.0 + (i % 5))
        for i in range(130)
    ]
    for db_name in ("VIKRAN.db", "DCW.db", "SAGILITY.db"):
        _write_local_ohlcv(candles_dir / db_name, sample_rows)
    strat_dir = data_dir / "strategies"
    strat_dir.mkdir(parents=True, exist_ok=True)

    today_date = ist_session_date()

    class _Dec1Broker:
        name = "fyers"
        connected = True
        account_id = "XV29244"
        capabilities = ("orders.market", "account.positions", "account.open_orders")
        fills: tuple[Any, ...] = ()

        def __init__(self) -> None:
            self.positions_rows: list[dict[str, Any]] = []
            self.order_rows: list[dict[str, Any]] = []
            self.trade_rows: list[dict[str, Any]] = []
            self.placed: list[Any] = []
            self.cancelled: list[str] = []

        def positions(self) -> list[dict[str, Any]]:
            return list(self.positions_rows)

        def open_orders(self) -> list[dict[str, Any]]:
            return [r for r in self.order_rows if str(r.get("status", "")).upper() == "OPEN"]

        def trades(self) -> list[dict[str, Any]]:
            return list(self.trade_rows)

        def funds(self) -> dict[str, Any]:
            return {"equity": 100000.0, "available": 100000.0}

        def reconciliation_snapshot(
            self,
        ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
            return (list(self.positions_rows), list(self.order_rows), list(self.trade_rows))

        def place_order(self, *args: Any, **kwargs: Any) -> str:
            self.placed.append((args, kwargs))
            raise AssertionError("read-only reconcile must never call place_order")

        def cancel_order(self, broker_order_id: str) -> bool:
            self.cancelled.append(broker_order_id)
            raise AssertionError("read-only reconcile must never call cancel_order")

    broker = _Dec1Broker()
    broker.positions_rows = [
        {
            "symbol": "NSE:VIKRAN",
            "netQty": -3.0,
            "productType": "INTRADAY",
            "account_id": "XV29244",
        },
        {"symbol": "NSE:DCW", "netQty": -1.0, "productType": "INTRADAY", "account_id": "XV29244"},
        {
            "symbol": "NSE:SAGILITY",
            "netQty": -1.0,
            "productType": "INTRADAY",
            "account_id": "XV29244",
        },
    ]

    store_path = data_dir / "live" / "live_session.json"
    store_path.parent.mkdir(parents=True, exist_ok=True)
    # Seed 3 Dec-1-style checkpoints with ACKNOWLEDGED SL orders
    store_path.write_text(
        json.dumps(
            {
                "config": {
                    "strategy_name": "OBR C1C4",
                    "symbols": ["NSE:VIKRAN", "NSE:DCW", "NSE:SAGILITY"],
                    "timeframe": "30m",
                    "mode": "LIVE",
                    "quantity": 1.0,
                    "capital": 100000.0,
                    "account_confirmed": True,
                    "confirmed_account_id": "XV29244",
                },
                "checkpoints": {
                    "NSE:VIKRAN": {
                        "session_date": today_date,
                        "positions": [
                            {
                                "symbol": "NSE:VIKRAN",
                                "quantity": -3.0,
                                "avg_price": 100.0,
                                "realized_pnl": 0.0,
                            }
                        ],
                        "engine": {
                            "orders": [
                                {
                                    "client_order_id": "sl:NSE:VIKRAN:1:o1",
                                    "intent_id": "sl:NSE:VIKRAN:1",
                                    "symbol": "NSE:VIKRAN",
                                    "side": "BUY",
                                    "quantity": 3.0,
                                    "order_type": "STOP_MARKET",
                                    "state": "ACKNOWLEDGED",
                                    "broker_order_id": "FY-SL-VIK",
                                    "session_date": today_date,
                                }
                            ]
                        },
                    },
                    "NSE:DCW": {
                        "session_date": today_date,
                        "positions": [
                            {
                                "symbol": "NSE:DCW",
                                "quantity": -1.0,
                                "avg_price": 50.0,
                                "realized_pnl": 0.0,
                            }
                        ],
                        "engine": {
                            "orders": [
                                {
                                    "client_order_id": "sl:NSE:DCW:1:o1",
                                    "intent_id": "sl:NSE:DCW:1",
                                    "symbol": "NSE:DCW",
                                    "side": "BUY",
                                    "quantity": 1.0,
                                    "order_type": "STOP_MARKET",
                                    "state": "ACKNOWLEDGED",
                                    "broker_order_id": "FY-SL-DCW",
                                    "session_date": today_date,
                                }
                            ]
                        },
                    },
                    "NSE:SAGILITY": {
                        "session_date": today_date,
                        "positions": [
                            {
                                "symbol": "NSE:SAGILITY",
                                "quantity": -1.0,
                                "avg_price": 40.0,
                                "realized_pnl": 0.0,
                            }
                        ],
                        "engine": {
                            "orders": [
                                {
                                    "client_order_id": "sl:NSE:SAGILITY:1:o1",
                                    "intent_id": "sl:NSE:SAGILITY:1",
                                    "symbol": "NSE:SAGILITY",
                                    "side": "BUY",
                                    "quantity": 1.0,
                                    "order_type": "STOP_MARKET",
                                    "state": "ACKNOWLEDGED",
                                    "broker_order_id": "FY-SL-SAG",
                                    "session_date": today_date,
                                }
                            ]
                        },
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    class _Mgr:
        def __init__(self, conn: bool) -> None:
            self.conn = conn

        def is_connected(self, _name: str) -> bool:
            return self.conn

        def read_only_adapter(self, _name: str) -> Any:
            return broker

        def snapshot(self) -> dict[str, Any]:
            return {
                "active_broker": "fyers",
                "fyers": {
                    "connected": self.conn,
                    "status": "CONNECTED" if self.conn else "DISCONNECTED",
                },
            }

        def state(self, _name: str) -> dict[str, Any]:
            return {"status": "CONNECTED" if self.conn else "DISCONNECTED"}

    # 1. App opens offline -> unified idle reconcile aligns Positions/Orders/Banner/RECON & BLOCKS
    svc = LiveTradingService(data_dir, strategy_dir=strat_dir)
    svc._universes.save("OBR C1C4", ("NSE:VIKRAN", "NSE:DCW", "NSE:SAGILITY"))
    snap_open = svc.snapshot()
    assert snap_open["reconciliation"]["status"] == "BLOCKED"
    assert snap_open["reconciliation"]["blocks_live"] is True
    assert len(snap_open["positions"]) == 3
    assert len(snap_open["orders"]) == 3

    # 2. Broker reconnects after all 3 external BUY exits & all 3 SL cancels happened on FYERS
    broker.positions_rows = []
    broker.order_rows = [
        {
            "client_order_id": "sl:NSE:VIKRAN:1:o1",
            "broker_order_id": "FY-SL-VIK",
            "symbol": "NSE:VIKRAN",
            "status": "CANCELLED",
            "filled_qty": 0.0,
            "product": "INTRADAY",
            "account_id": "XV29244",
        },
        {
            "client_order_id": "sl:NSE:DCW:1:o1",
            "broker_order_id": "FY-SL-DCW",
            "symbol": "NSE:DCW",
            "status": "CANCELLED",
            "filled_qty": 0.0,
            "product": "INTRADAY",
            "account_id": "XV29244",
        },
        {
            "client_order_id": "sl:NSE:SAGILITY:1:o1",
            "broker_order_id": "FY-SL-SAG",
            "symbol": "NSE:SAGILITY",
            "status": "CANCELLED",
            "filled_qty": 0.0,
            "product": "INTRADAY",
            "account_id": "XV29244",
        },
    ]
    broker.trade_rows = [
        {
            "trade_id": "FT-VIK",
            "broker_order_id": "B-VIK",
            "symbol": "NSE:VIKRAN",
            "side": "BUY",
            "quantity": 3.0,
            "price": 98.0,
            "product": "INTRADAY",
            "account_id": "XV29244",
        },
        {
            "trade_id": "FT-DCW",
            "broker_order_id": "B-DCW",
            "symbol": "NSE:DCW",
            "side": "BUY",
            "quantity": 1.0,
            "price": 48.0,
            "product": "INTRADAY",
            "account_id": "XV29244",
        },
        {
            "trade_id": "FT-SAG",
            "broker_order_id": "B-SAG",
            "symbol": "NSE:SAGILITY",
            "side": "BUY",
            "quantity": 1.0,
            "price": 39.0,
            "product": "INTRADAY",
            "account_id": "XV29244",
        },
    ]
    svc.attach_broker_view(
        _Mgr(True),
        SimpleNamespace(current=lambda: SimpleNamespace(name="fyers", reason="user-selected")),
    )
    snap_reconn = svc.snapshot()
    assert snap_reconn["reconciliation"]["status"] == "SYNCED", snap_reconn["reconciliation"]
    assert snap_reconn["reconciliation"]["blocks_live"] is False
    assert snap_reconn["positions"] == []
    assert all(o["status"] == "CANCELLED" for o in snap_reconn["orders"])
    assert not any("reconcil" in b.lower() for b in snap_reconn["start_blockers"])
    assert broker.placed == []
    assert broker.cancelled == []

    # Remote snapshot agrees 100% on SYNCED & zero positions
    remote = build_snapshot(snap_reconn)
    assert remote["reconciliation"]["status"] == "SYNCED"
    assert remote["positions"] == []


def test_reconcile_all_shares_single_broker_pass_across_symbols(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """Multi-symbol reconcile_all must reuse one broker read pass and never bloat journals."""
    data_dir = tmp_path / "data"
    strat_dir = tmp_path / "strats"
    data_dir.mkdir(parents=True, exist_ok=True)
    strat_dir.mkdir(parents=True, exist_ok=True)
    today = ist_session_date()
    symbols = ["NSE:VIKRAN", "NSE:DCW", "NSE:SAGILITY", "NSE:KEC", "NSE:MOIL", "NSE:NOCIL"]

    checkpoints: dict[str, Any] = {}
    journal_sizes: dict[Path, int] = {}
    for sym in symbols:
        safe = sym.replace(":", "_")
        jpath = data_dir / "live" / "sessions" / safe / "journal.jsonl"
        jpath.parent.mkdir(parents=True, exist_ok=True)
        jpath.write_text(
            json.dumps(
                {
                    "kind": "BROKER_STREAM_ERROR",
                    "ts": "2026-10-15T06:00:00+00:00",
                    "reason": "old padding",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        journal_sizes[jpath] = jpath.stat().st_size
        checkpoints[sym] = {
            "session_date": today,
            "positions": [
                {"symbol": sym, "quantity": -1.0, "avg_price": 100.0, "realized_pnl": 0.0}
            ],
            "engine": {"orders": []},
        }

    live_store = data_dir / "live" / "live_session.json"
    live_store.parent.mkdir(parents=True, exist_ok=True)
    live_store.write_text(
        json.dumps(
            {
                "config": {
                    "strategy_name": "OBR",
                    "symbols": symbols,
                    "timeframe": "30m",
                    "mode": "LIVE",
                    "quantity": 1,
                    "capital": 100000,
                },
                "checkpoints": checkpoints,
            }
        ),
        encoding="utf-8",
    )

    class _CountingBroker:
        def __init__(self) -> None:
            self.name = "fyers"
            self.connected = True
            self.account_id = "XV29244"
            self.capabilities = ("orders.market", "account.positions", "account.open_orders")
            self.snap_calls = 0
            self.trade_calls = 0
            self.funds_calls = 0

        def health(self) -> tuple[bool, str]:
            return (True, "connected")

        def reconciliation_snapshot(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
            self.snap_calls += 1
            return (
                [
                    {
                        "symbol": f"{s}-EQ",
                        "quantity": -1.0,
                        "product": "INTRADAY",
                        "account_id": "XV29244",
                    }
                    for s in symbols
                ],
                [],
            )

        def positions(self) -> list[dict[str, Any]]:
            return self.reconciliation_snapshot()[0]

        def open_orders(self) -> list[dict[str, Any]]:
            return []

        def trades(self) -> list[dict[str, Any]]:
            self.trade_calls += 1
            return []

        def funds(self) -> dict[str, Any]:
            self.funds_calls += 1
            return {"available": 100_000.0}

    broker = _CountingBroker()

    class _Mgr:
        def snapshot(self) -> dict[str, Any]:
            return {
                "active_broker": "fyers",
                "brokers": [
                    {
                        "id": "fyers",
                        "display": "FYERS",
                        "connected": True,
                        "status": "CONNECTED",
                        "reason": "Connected",
                        "account_id": "XV29244",
                        "configured": True,
                        "funds": {"available": 100_000.0},
                    }
                ],
            }

        def state(self, _name: str) -> dict[str, Any]:
            return {"checks": {"account": "OK"}}

        def is_connected(self, _name: str) -> bool:
            return True

        def read_only_adapter(self, _name: str) -> Any:
            return broker

    svc = LiveTradingService(data_dir=data_dir, strategy_dir=strat_dir)
    monkeypatch.setattr("execution.runtime.session.ist_session_date", lambda: today)
    svc.attach_broker_view(
        _Mgr(),
        SimpleNamespace(current=lambda: SimpleNamespace(name="fyers", reason="user-selected")),
    )
    snap = svc.snapshot()
    assert snap["reconciliation"]["status"] == "SYNCED"
    assert len(snap["positions"]) == len(symbols)
    # One shared pass across all 6 symbols (never 6x HTTP calls!)
    assert broker.snap_calls == 1
    assert broker.trade_calls <= 1
    assert broker.funds_calls <= 1
    # Idle inspection must not append journal entries to disk
    for jpath, before_sz in journal_sizes.items():
        assert jpath.stat().st_size == before_sz
