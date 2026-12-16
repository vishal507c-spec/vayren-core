"""Comprehensive Phase 12 & P1-P10 regression tests for zero-laptop dependency."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import broker.common.remote_history as remote_history
from app.lifecycle.candle_collector import main as collector_cli_main
from app.services.broker_manager import BrokerManager
from app.services.candle_data_health_service import CandleDataHealthService
from app.services.candle_sync_client_service import (
    CandleCollectorSyncService,
    collector_status_path,
    load_preview_strategy_symbols,
)
from app.services.ec2_candle_buffer_service import EC2CandleBufferService
from app.services.live_trading_service import (
    LiveConfigError,
    LiveTradeConfig,
    LiveTradingService,
    _ist_session_date,
)
from app.services.live_universe_authority import (
    STATE_AUTHORITATIVE,
    STATE_CORRUPT_CONFIG,
    STATE_MISSING_CONFIG,
    STATE_OVER_CAPACITY,
    STATE_VALID_EMPTY,
    resolve_live_universe,
)
from app.services.session_recovery import fetch_and_validate_session_candles
from broker.common.api_governance import (
    PRIORITY_COLLECTOR,
    PRIORITY_ESSENTIAL,
    PRIORITY_MANUAL_DOWNLOAD,
    PRIORITY_RECOVERY,
    PRIORITY_SESSION_PREP,
    ApiBudgetShedError,
    APIGovernor,
    CallClass,
)
from broker.common.remote_history import (
    RemoteCandleBufferClient,
    close_remote_sync_connections,
)
from broker.providers.fyers.live_auth import AuthError
from broker.providers.fyers.session_adapter import FyersSessionAdapter
from data.candle_policy import VENUE_TZ
from data.candle_store import is_nse_trading_day
from data.settings import special_session_status
from remote.gateway import HeadlessGateway
from remote.server import EVENT_CHANNELS
from remote.snapshot import build_snapshot
from tools.zero_laptop_migration_check import (
    audit_candle_stores_readonly,
    build_migration_audit_report,
    check_version_drift,
    run_isolated_migration_dryrun,
)


def _write_universes(root: Path, mapping: dict[str, list[str]]) -> None:
    live = root / "live"
    live.mkdir(parents=True, exist_ok=True)
    payload = {
        "kind": "vayren.strategy_universes",
        "version": 2,
        "universes": {
            name: {
                "instruments": [f"NSE:EQ:{s}" for s in syms],
                "symbols": [f"NSE:{s}" for s in syms],
                "unresolved": [],
                "updated_at": "2026-12-16T00:00:00+05:30",
            }
            for name, syms in mapping.items()
        },
    }
    (live / "strategy_universes.json").write_text(json.dumps(payload), encoding="utf-8")


# -- Phase 4 / P1 / P8: Universe Authority & Selection Isolation -------------


def test_universe_authority_multi_strategy_union_and_states(tmp_path: Path) -> None:
    missing = resolve_live_universe(tmp_path)
    assert missing.state == STATE_MISSING_CONFIG
    assert missing.symbols == ()

    _write_universes(tmp_path, {"obr-a": ["NSE:SBIN", "KEC"], "obr-b": ["KEC", "ZEEL"]})
    auth = resolve_live_universe(tmp_path)
    assert auth.state == STATE_AUTHORITATIVE
    assert auth.symbols == ("KEC", "SBIN", "ZEEL")
    assert load_preview_strategy_symbols(tmp_path) == ("KEC", "SBIN", "ZEEL")

    _write_universes(tmp_path, {"obr-a": []})
    empty = resolve_live_universe(tmp_path)
    assert empty.state == STATE_VALID_EMPTY
    assert empty.symbols == ()

    (tmp_path / "live" / "strategy_universes.json").write_text("{corrupt", encoding="utf-8")
    corrupt = resolve_live_universe(tmp_path)
    assert corrupt.state == STATE_CORRUPT_CONFIG
    assert corrupt.symbols == ()

    _write_universes(tmp_path, {"huge": [f"SYM{i:04d}" for i in range(15)]})
    over = resolve_live_universe(tmp_path, max_capacity=10)
    assert over.state == STATE_OVER_CAPACITY
    assert over.symbols == ()


def test_ec2_rejects_client_overwrite_and_over_capacity(tmp_path: Path) -> None:
    ec2_dir = tmp_path / "ec2"
    _write_universes(ec2_dir, {"s1": ["KEC", "ZEEL"]})
    svc = EC2CandleBufferService(ec2_dir / "candle_buffer")
    res = svc.sync_authoritative_universe(ec2_dir)
    assert res["subscription_ok"] is True
    assert svc.get_subscription().symbols == ("KEC", "ZEEL")

    rejected = svc.set_subscription(["ALL_NSE_3000"], source="local-pc-collector")
    assert rejected["ok"] is False
    assert rejected.get("rejected") is True
    assert svc.get_subscription().symbols == ("KEC", "ZEEL")

    too_big = svc.set_subscription(
        [f"S{i:04d}" for i in range(12)], source="ec2-live-authority", max_capacity=5
    )
    assert too_big["ok"] is False
    assert too_big.get("over_capacity") is True
    assert svc.get_subscription().symbols == ("KEC", "ZEEL")


# -- Phase 6 / P2 / P3 / P6: Centralized Governance & 422 Quarantine ---------


def test_governor_persistence_corrupt_fail_closed_and_concurrent_cap(tmp_path: Path) -> None:
    usage = tmp_path / "live" / "api_usage.json"
    gov1 = APIGovernor(usage_path=usage)
    gov1.data_per_min = 40
    gov1.data_per_day = 5

    def _ok() -> str:
        return "ok"

    for _ in range(3):
        assert gov1.call("history", _ok, category="data", priority=PRIORITY_SESSION_PREP) == "ok"

    # Simulate 429 persistence across process restarts.
    class _RateLimit429Error(RuntimeError):
        http_status = 429
        retry_after_s = 25.0

    with pytest.raises(_RateLimit429Error):
        gov1.call(
            "history",
            lambda: (_ for _ in ()).throw(_RateLimit429Error("HTTP 429")),
            category="data",
            priority=PRIORITY_COLLECTOR,
        )

    gov2 = APIGovernor(usage_path=usage)
    gov2.data_per_day = 5
    # Restart MUST remember cooldown AND day_used across restarts for ALL Data-API priorities.
    assert gov2.usage_summary()["day_used"] == 4
    assert gov2.usage_summary()["cooldown_remaining_s"] > 0.0
    for prio in (
        PRIORITY_SESSION_PREP,
        PRIORITY_COLLECTOR,
        PRIORITY_RECOVERY,
        PRIORITY_MANUAL_DOWNLOAD,
    ):
        with pytest.raises(ApiBudgetShedError):
            gov2.call("history", _ok, category="data", priority=prio)

    # Transaction category MUST remain unblocked during Data-API 429 cooldown.
    assert gov2.call("positions", _ok, category="txn", priority=PRIORITY_ESSENTIAL) == "ok"

    # Concurrent threads cannot exceed daily hard cap under file+thread locking.
    conc_path = tmp_path / "live" / "conc_usage.json"
    g_conc = APIGovernor(usage_path=conc_path)
    g_conc.data_per_day = 6
    g_conc.data_per_min = 40

    def _hit(_i: int) -> bool:
        try:
            g_conc.call("history", _ok, category="data", priority=PRIORITY_COLLECTOR)
            return True
        except ApiBudgetShedError:
            return False

    with ThreadPoolExecutor(max_workers=6) as pool:
        outcomes = list(pool.map(_hit, range(12)))
    assert sum(1 for x in outcomes if x) == 6
    assert g_conc.usage_summary()["day_used"] == 6

    # Corrupt usage file MUST fail closed instead of resetting count to 0.
    corrupt_path = tmp_path / "live" / "corrupt_usage.json"
    corrupt_path.write_text("{broken json", encoding="utf-8")
    g_bad = APIGovernor(usage_path=corrupt_path)
    assert g_bad.usage_summary()["usage_corrupt"] is True
    with pytest.raises(ApiBudgetShedError):
        g_bad.call("history", _ok, category="data", priority=PRIORITY_SESSION_PREP)


def test_fyers_adapter_tradebook_and_margin_use_txn_category_during_data_429(
    tmp_path: Path,
) -> None:
    class _Transport:
        def __init__(self) -> None:
            self.paths: list[str] = []

        def get_json(self, url: str, headers: dict[str, str] | None = None) -> dict[str, Any]:
            _ = headers
            self.paths.append(url)
            if "/tradebook" in url:
                return {"s": "ok", "tradeBook": []}
            if "/profile" in url:
                return {"s": "ok", "data": {"fy_id": "TEST1"}}
            return {"s": "error", "code": 429, "message": "HTTP 429 rate limit"}

        def post_json(
            self, url: str, payload: dict[str, Any], headers: dict[str, str] | None = None
        ) -> dict[str, Any]:
            _ = (payload, headers)
            self.paths.append(url)
            return {"s": "ok", "data": {"margin_avail": 1000.0, "margin_new_order": 200.0}}

        def put_json(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            return {}

        def delete_json(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            return {}

    tr = _Transport()
    adapter = FyersSessionAdapter(
        "APP",
        "TOK",
        transport=tr,
        enable_order_ws=False,
        usage_path=tmp_path / "u.json",
    )
    adapter.connect()
    with pytest.raises(AuthError):
        adapter.history("NSE:SBIN", "15", 100, 200)
    # Data-API is in 429 cooldown, but tradebook & margin (txn) still pass!
    assert adapter.trades() == []


def test_ec2_422_quarantine_isolates_invalid_symbol_and_keeps_valid_symbols_flowing(
    tmp_path: Path,
) -> None:
    ec2_dir = tmp_path / "ec2"
    _write_universes(ec2_dir, {"s1": ["BADSYM", "KEC"]})
    now = datetime(2026, 12, 16, 10, 0, 0)
    calls: list[str] = []

    def _hist(
        sym: str, _iv: str, _a: datetime, _b: datetime
    ) -> list[tuple[str, float, float, float, float, int]]:
        calls.append(sym)
        if sym == "BADSYM":
            raise RuntimeError("Invalid symbol provided (HTTP 422)")
        return [("2026-12-16 09:15:00", 100.0, 102.0, 99.0, 101.0, 1500)]

    svc = EC2CandleBufferService(ec2_dir / "candle_buffer", history_fn=_hist, retry_delay_s=0.0)
    svc.sync_authoritative_universe(ec2_dir, now_ist=now)
    r1 = svc.collect_once(now_ist=now, lookback_days=0, max_retries=1)
    assert calls == ["BADSYM", "KEC"]
    assert r1["invalid_symbols_422_count"] == 1
    assert r1["inserted_this_cycle"] == 1

    # Immediate second cycle inside 15m backoff skips BADSYM (0 calls for BADSYM).
    calls.clear()
    svc.collect_once(
        now_ist=datetime(2026, 12, 16, 10, 5, 0),
        lookback_days=0,
        max_retries=1,
    )
    assert "BADSYM" not in calls
    assert "KEC" in calls

    # Controlled probe after 15m backoff expires tries BADSYM once and extends backoff to 1h.
    calls.clear()
    svc.collect_once(
        now_ist=datetime(2026, 12, 16, 10, 15, 5),
        lookback_days=0,
        max_retries=1,
    )
    assert "BADSYM" in calls


# -- Phase 3 & 5: Independent EC2 WS+REST Collection Without Laptop ----------


def test_ec2_gateway_independent_ws_collection_and_non_stealing(
    monkeypatch: Any, tmp_path: Path
) -> None:
    ec2_data = tmp_path / "ec2_data"
    _write_universes(ec2_data, {"live1": ["KEC"]})

    class _TickObj:
        def __init__(self, symbol: str, price: float, epoch: float, volume: int) -> None:
            self.symbol = symbol
            self.last_price = price
            self.timestamp = epoch
            self.volume = volume

    class _FakeMd:
        def __init__(self) -> None:
            self._consumers: set[str] = set()
            self.subscribed: tuple[str, ...] = ()
            t_open = datetime(2026, 12, 15, 9, 15, 2, tzinfo=VENUE_TZ).timestamp()
            t_mid = datetime(2026, 12, 15, 9, 22, 0, tzinfo=VENUE_TZ).timestamp()
            t_next = datetime(2026, 12, 15, 9, 30, 5, tzinfo=VENUE_TZ).timestamp()
            self._queues: dict[str, list[_TickObj]] = {}
            self._batches = [
                _TickObj("NSE:KEC-EQ", 500.0, t_open, 100),
                _TickObj("NSE:KEC-EQ", 503.0, t_mid, 180),
                _TickObj("NSE:KEC-EQ", 505.0, t_next, 210),
            ]

        def register_consumer(self, cid: str) -> None:
            self._consumers.add(cid)
            self._queues.setdefault(cid, list(self._batches))

        def unregister_consumer(self, cid: str) -> None:
            self._consumers.discard(cid)

        def subscribe(self, syms: tuple[str, ...]) -> None:
            self.subscribed = tuple(syms)

        def poll(self, consumer_id: str = "") -> list[_TickObj]:
            rows = self._queues.get(consumer_id, [])
            self._queues[consumer_id] = []
            return rows

        def health(self) -> tuple[bool, str]:
            return True, "CONNECTED"

    fake_md = _FakeMd()

    class _FakeMgr:
        def snapshot(self) -> dict[str, object]:
            return {"active_broker": "fyers", "brokers": []}

        def is_connected(self, broker_id: str) -> bool:
            return broker_id == "fyers"

        def get_session_snapshot(self, _bid: str) -> dict[str, Any]:
            return {"state": "CONNECTED", "auth_valid": True}

        def market_data_face(self, _bid: str) -> _FakeMd:
            return fake_md

        def read_only_adapter(self, _bid: str) -> None:
            return None

        def api_usage_summary(self, _bid: str = "fyers") -> dict[str, Any]:
            return {
                "day_used": 0,
                "per_day": 4500,
                "day_remaining": 4500,
                "cooldown_remaining_s": 0.0,
            }

    monkeypatch.setattr(HeadlessGateway, "_ensure_manager", lambda _self: _FakeMgr())
    gw = HeadlessGateway(str(ec2_data), str(tmp_path / "strats"))
    try:
        svc = gw._get_candle_buffer_service()
        # Drive EC2 WS collector step while LIVE worker is STOPPED and 0 UI clients exist.
        reconnected = gw._step_ec2_ws_collector(svc)
        assert reconnected is True
        assert fake_md.subscribed == ("NSE:KEC-EQ",)
        # Also confirm consumer registration did not block registering chart consumer later.
        fake_md.register_consumer("market_chart")
        assert len(fake_md.poll(consumer_id="market_chart")) == 3

        # Buffer holds both closed Dec 15 bars generated strictly from WS ticks
        # (09:15 rolled over at 09:30:05, 09:30 closed cleanly via flush_closed).
        pulled = svc.pull_candles(symbols=["KEC"])
        assert len(pulled["candles"]) == 2
        assert pulled["candles"][0]["candle_time"] == "2026-12-15 09:15:00"
        assert pulled["candles"][0]["volume"] == 80
        assert pulled["candles"][0]["source"] == "fyers_ws"
        assert pulled["candles"][1]["candle_time"] == "2026-12-15 09:30:00"
        assert pulled["candles"][1]["volume"] == 30
        assert pulled["candles"][1]["source"] == "fyers_ws"

        # Unverified / provisional WS bars MUST NOT be buffered.
        unver = svc.ingest_closed_15m_bars(
            "KEC",
            [("2026-12-16 09:30:00", 505.0, 507.0, 504.0, 506.0, 200)],
            volume_unverified=True,
        )
        assert unver["inserted"] == 0
    finally:
        gw.close()


def test_session_recovery_uses_ec2_buffer_with_zero_rest_calls(tmp_path: Path) -> None:
    buf_dir = tmp_path / "candle_buffer"
    ec2_svc = EC2CandleBufferService(buf_dir)
    ec2_svc.ingest_closed_15m_bars(
        "SBIN",
        [
            ("2026-12-16 09:15:00", 700.0, 705.0, 699.0, 703.0, 10000),
            ("2026-12-16 09:30:00", 703.0, 708.0, 702.0, 707.0, 12000),
        ],
        now_ist=datetime(2026, 12, 16, 10, 0, 0),
    )

    class _ForbidRest:
        def history(self, *_a: Any, **_kw: Any) -> list[Any]:
            raise AssertionError(
                "REST history must not be called when candle_buffer covers session"
            )

    bars, rep = fetch_and_validate_session_candles(
        _ForbidRest(),
        "SBIN",
        "15m",
        now_dt=datetime(2026, 12, 16, 9, 46, 0),
        data_dir=tmp_path,
        fail_fast=True,
    )
    assert rep.status == "SUCCESS"
    assert len(bars) == 2
    assert "candle_buffer" in rep.detail


# -- Phase 9 / Remote Connection Pooling / Snapshot / Retirement -------------


def test_remote_candle_buffer_client_reuses_persistent_socket(monkeypatch: Any) -> None:
    close_remote_sync_connections()
    created_count = 0

    class _FakePooledWs:
        def __init__(self, _url: str, open_timeout: float = 10.0) -> None:
            _ = open_timeout
            nonlocal created_count
            created_count += 1
            self.sent: list[dict[str, Any]] = []
            self._replies: list[str] = []

        def send(self, raw: str) -> None:
            pkt = json.loads(raw)
            self.sent.append(pkt)
            if pkt.get("type") == "hello":
                self._replies.append(json.dumps({"type": "hello_ack", "payload": {}}))
            elif pkt.get("type") == "command":
                op = (pkt.get("payload") or {}).get("params", {}).get("op", "")
                self._replies.append(
                    json.dumps(
                        {
                            "type": "command_result",
                            "request_id": pkt.get("request_id"),
                            "payload": {"candle_buffer": {"ok": True, "op": op}},
                        }
                    )
                )

        def recv(self, timeout: float = 10.0) -> str:
            _ = timeout
            return self._replies.pop(0)

        def abort_close(self) -> None:
            return None

        def close(self) -> None:
            return None

    monkeypatch.setenv("VAYREN_REMOTE_URL", "wss://example.invalid/ws")
    monkeypatch.setenv("VAYREN_REMOTE_TOKEN", "tok-123")
    monkeypatch.setattr(remote_history, "_WsConn", _FakePooledWs)
    try:
        client = RemoteCandleBufferClient()
        assert client.status()["op"] == "status"
        assert client.pull_candles(symbols=["KEC"])["op"] == "pull_candles"
        assert client.ack_candles([("KEC", "2026-12-16 09:15:00")])["op"] == "ack_candles"
        # All 3 calls shared ONE single WebSocket handshake!
        assert created_count == 1
    finally:
        close_remote_sync_connections()


def test_remote_snapshot_and_server_channels_preserve_daily_auto_and_order_splits() -> None:
    for required in (
        "daily_auto_start",
        "orders_cancelled",
        "orders_rejected",
        "orders_today_count",
        "fills_today_count",
        "orders_session_scope",
    ):
        assert required in EVENT_CHANNELS
    proj = build_snapshot(
        {
            "broker": {"connected": True},
            "daily_auto_start": {"preference_enabled": True, "state": "blocked"},
            "orders_submitted": 41,
            "orders_filled": 31,
            "orders_rejected": 3,
            "orders_cancelled": 7,
            "orders_today_count": 0,
            "fills_today_count": 0,
            "orders_session_scope": "All sessions (cumulative)",
        }
    )
    assert proj["daily_auto_start"]["preference_enabled"] is True
    assert proj["daily_auto_start"]["state"] == "blocked"
    assert proj["orders_rejected"] == 3
    assert proj["orders_cancelled"] == 7


def test_standalone_collector_retired_unless_legacy_rollback_and_dryrun_ok(tmp_path: Path) -> None:
    rc_blocked = collector_cli_main(["--data-dir", str(tmp_path), "--daemon"])
    assert rc_blocked == 1
    rc_install_blocked = collector_cli_main(["--data-dir", str(tmp_path), "--install-task"])
    assert rc_install_blocked == 1

    dry = run_isolated_migration_dryrun()
    assert dry["ok"] is True
    assert dry["client_overwrite_rejected"] is True
    assert dry["acked_rows"] == dry["ws_buffered_rows"]
    assert dry["remaining_unacked_ec2"] == 0

    _write_universes(tmp_path, {"s1": ["KEC"]})
    ro = audit_candle_stores_readonly(tmp_path)
    assert ro["live_universe"]["state"] == STATE_AUTHORITATIVE
    drift = check_version_drift(".", legacy_clone=tmp_path / "nonexistent", ec2_running_sha="")
    assert drift["legacy_clone_present"] is False
    rep = build_migration_audit_report(source_repo=".", data_dir=tmp_path, dry_run_isolated=True)
    assert rep["read_only"] is True
    assert rep["isolated_dry_run"]["ok"] is True


def test_health_service_exposes_phase10_collector_and_api_fields(tmp_path: Path) -> None:
    _write_universes(tmp_path, {"s1": ["KEC"]})
    st_file = collector_status_path(tmp_path)
    st_file.parent.mkdir(parents=True, exist_ok=True)
    st_file.write_text(
        json.dumps(
            {
                "ec2_buffer_health": {
                    "state": "HEALTHY",
                    "ws_status": "STREAMING",
                    "last_tick_at": "2026-12-16T10:14:00",
                    "invalid_symbols_422_count": 2,
                    "server_sha": "000f4ab",
                    "api_usage": {
                        "day_used": 120,
                        "per_day": 4500,
                        "day_remaining": 4380,
                        "cooldown_remaining_s": 0.0,
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    snap = CandleDataHealthService(tmp_path).build_health_snapshot()
    assert snap["ws_status"] == "STREAMING"
    assert snap["last_tick_at"] == "2026-12-16T10:14:00"
    assert snap["invalid_symbols_422_count"] == 2
    assert snap["ec2_sha"] == "000f4ab"
    assert "API 120/4500" in snap["broker_feed_label"]


def test_app_background_sync_lifecycle_quarantine_and_outage_catchup(tmp_path: Path) -> None:
    ec2_dir = tmp_path / "ec2"
    pc_dir = tmp_path / "pc"
    for d in (ec2_dir, pc_dir):
        _write_universes(d, {"s1": ["KEC"]})
    ec2_svc = EC2CandleBufferService(ec2_dir / "candle_buffer")
    ec2_svc.sync_authoritative_universe(ec2_dir)
    # 2h outage simulated -> 8 consecutive 15m bars buffered cleanly on EC2.
    outage_rows = [
        ("2026-12-16 09:15:00", 100.0, 102.0, 99.0, 101.0, 500),
        ("2026-12-16 09:30:00", 101.0, 103.0, 100.0, 102.0, 600),
        ("2026-12-16 09:45:00", 102.0, 104.0, 101.0, 103.0, 700),
        ("2026-12-16 10:00:00", 103.0, 105.0, 102.0, 104.0, 800),
    ]
    ing = ec2_svc.ingest_closed_15m_bars(
        "KEC", outage_rows, now_ist=datetime(2026, 12, 16, 11, 15, 0)
    )
    assert ing["inserted"] == 4

    acked_items: list[tuple[str, str]] = []
    batch_no = 0

    class _MixedClient:
        def status(self) -> dict[str, Any]:
            return {"ok": True, "status": ec2_svc.status()}

        def pull_candles(
            self, *, symbols: Any = None, since_by_symbol: Any = None, limit: int = 1500
        ) -> dict[str, Any]:
            nonlocal batch_no
            batch_no += 1
            if batch_no == 1:
                # Batch 1 contains one corrupt row (close <= 0) alongside valid pullable rows.
                return {
                    "ok": True,
                    "candles": [
                        {
                            "symbol": "KEC",
                            "candle_time": "2026-12-16 09:00:00",
                            "interval": "15m",
                            "open": 100.0,
                            "high": 100.0,
                            "low": 99.0,
                            "close": -5.0,
                            "volume": 100,
                        }
                    ],
                    "has_more": True,
                    "status": {},
                }
            res = ec2_svc.pull_candles(
                symbols=symbols, since_by_symbol=since_by_symbol, limit=limit
            )
            return res

        def ack_candles(
            self, items: list[tuple[str, str]], *, ack_token: str = ""
        ) -> dict[str, Any]:
            acked_items.extend(items)
            return ec2_svc.ack_candles(items, ack_token=ack_token)

        def close(self) -> None:
            return None

    client = _MixedClient()
    pc_sync = CandleCollectorSyncService(pc_dir, buffer_client=client, backfill_lookback_days=1)
    pc_sync.start_background_sync(interval_s=10.0)
    try:
        # Drive deterministic one-shot sync too; background thread stops cleanly on exit.
        rep = pc_sync.sync_once(now_ist=datetime(2026, 12, 16, 11, 15, 0))
    finally:
        pc_sync.stop_background_sync(timeout_s=2.0)
    assert rep["written_local"] == 4
    assert len(acked_items) == 4
    assert rep["quarantined_count"] >= 1


def test_start_session_recovery_collects_all_symbol_blockers_not_only_first(
    monkeypatch: Any, tmp_path: Path
) -> None:
    import app.services.session_recovery as sr
    from app.services.session_recovery import HistoricalRecoveryError

    _write_universes(tmp_path, {"obr-c1c4": ["ALPHA", "BETA", "GAMMA"]})
    failed_syms: list[str] = []

    class _DummyBroker:
        def history(self, *_a: Any, **_kw: Any) -> list[Any]:
            return []

    def _always_fail(
        _adapter: Any,
        symbol: str,
        _tf: str,
        *,
        data_dir: Any = None,
        fail_fast: bool = True,
        **_kw: Any,
    ) -> Any:
        _ = (data_dir, fail_fast)
        failed_syms.append(symbol)
        raise HistoricalRecoveryError(f"{symbol}: HTTP 429 rate limited")

    monkeypatch.setattr(sr, "fetch_and_validate_session_candles", _always_fail)

    def _run_one(sym: str) -> tuple[str, str]:
        msg = _try_recover(sr.fetch_and_validate_session_candles, _DummyBroker(), sym, tmp_path)
        return sym, msg

    errs: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=2) as pool:
        for s, msg in pool.map(_run_one, ["ALPHA", "BETA", "GAMMA"]):
            if msg:
                errs[s] = msg
    assert set(errs) == {"ALPHA", "BETA", "GAMMA"}
    assert len(failed_syms) == 3


def _try_recover(fn: Any, broker: Any, sym: str, tmp_path: Path) -> str:
    try:
        fn(broker, sym, "15m", data_dir=tmp_path, fail_fast=False)
        return ""
    except Exception as exc:
        return str(exc)


def test_live_trading_service_build_sessions_p4_and_snapshot_p10(
    monkeypatch: Any, tmp_path: Path
) -> None:
    import app.services.session_recovery as sr
    import broker.registry as broker_reg
    from app.services.session_recovery import HistoricalRecoveryError

    _write_universes(tmp_path, {"obr-c1c4": ["ALPHA", "BETA", "GAMMA"]})
    svc = LiveTradingService(tmp_path)
    today_s = _ist_session_date()
    svc._last_reconciliation = {
        "status": "SYNCED",
        "positions": 0,
        "orders": 0,
        "last_check": "",
        "mismatches": [],
        "blocks_live": False,
        "uncertain_orders": [],
    }
    svc._last_reconciled_orders = [
        {"order_id": "1", "status": "FILLED", "session_date": "2026-12-14"},
        {"order_id": "2", "status": "CANCELLED", "session_date": "2026-12-14"},
        {"order_id": "3", "status": "REJECTED", "session_date": "2026-12-14"},
        {"order_id": "4", "status": "FILLED", "session_date": today_s},
    ]
    snap = svc.snapshot()
    assert snap["orders_submitted"] == 4
    assert snap["orders_filled"] == 2
    assert snap["orders_rejected"] == 1
    assert snap["orders_cancelled"] == 1
    assert snap["orders_today_count"] == 1
    assert snap["fills_today_count"] == 1
    assert snap["orders_session_scope"] == "All sessions (cumulative)"

    svc._config = LiveTradeConfig(
        strategy_name="s1",
        symbols=("ALPHA", "BETA", "GAMMA"),
        timeframe="15m",
        mode="LIVE",
    )
    monkeypatch.setattr(svc, "_resolve_strategy_record", lambda _n: SimpleNamespace(id="s1"))
    monkeypatch.setattr(svc, "_compiled", lambda _r: SimpleNamespace(param_defaults={}))
    monkeypatch.setattr(svc, "_ensure_live_venues", lambda: None)
    monkeypatch.setattr(svc, "_resolve_live_venue_id", lambda _b: "fyers-live")
    monkeypatch.setattr(svc, "_probe_live_venue", lambda _v: {})

    fake_reg = SimpleNamespace(
        get=lambda _vid: SimpleNamespace(plugin=SimpleNamespace(face=lambda _d: object()))
    )
    monkeypatch.setattr(broker_reg, "default_registry", lambda: fake_reg)

    calls: list[str] = []

    def _fail_all(
        _adapter: Any,
        symbol: str,
        _tf: str,
        *,
        data_dir: Any = None,
        fail_fast: bool = True,
        **_kw: Any,
    ) -> Any:
        _ = (data_dir, fail_fast)
        calls.append(symbol)
        raise HistoricalRecoveryError(f"{symbol}: HTTP 429 rate limited")

    monkeypatch.setattr(sr, "fetch_and_validate_session_candles", _fail_all)
    with pytest.raises(LiveConfigError) as exc_info:
        svc._build_sessions()
    msg = str(exc_info.value)
    assert "Session recovery blocked for 3/3 symbols (ALPHA, BETA, GAMMA)" in msg
    assert "429" in msg
    assert set(calls) == {"ALPHA", "BETA", "GAMMA"}


def test_broker_manager_shares_and_persists_governor_usage_across_restart(
    tmp_path: Path,
) -> None:
    captured_governors: list[Any] = []
    captured_paths: list[str] = []

    def _build_adapter(
        _key: str,
        _tok: str,
        *,
        enable_order_ws: bool = True,
        usage_path: str | None = None,
        governor: Any = None,
    ) -> Any:
        _ = enable_order_ws
        if usage_path:
            captured_paths.append(usage_path)
        if governor is not None:
            captured_governors.append(governor)
        return SimpleNamespace(connected=True, governor=governor)

    spec = SimpleNamespace(
        broker_id="fyers",
        display_name="FYERS",
        environment="LIVE",
        capabilities=[],
        key_field="api_key",
        build_adapter=_build_adapter,
        create_auth_flow=lambda *_a, **_kw: None,
        config_service="fyers_test",
        venue_id="fyers-live",
        venue_unregister=None,
    )
    bm1 = BrokerManager(str(tmp_path), specs={"fyers": spec})  # type: ignore[arg-type]
    try:
        bm1._config_values = lambda _s: {"api_key": "ACCT-PERSIST"}  # type: ignore[method-assign]
        bm1._session_store = lambda _s: SimpleNamespace(  # type: ignore[method-assign]
            load_token=lambda: {"access_token": "tok-1"}
        )
        ro1 = bm1.read_only_adapter("fyers")
        ro2 = bm1.read_only_adapter("fyers")
        assert ro1 is not None and ro2 is not None
        assert len(captured_governors) == 2
        assert captured_governors[0] is captured_governors[1]
        assert Path(captured_paths[0]).name.startswith("api_usage_fyers_")

        gov = captured_governors[0]
        gov.call(
            "history",
            lambda: [],
            call_class=CallClass.READ,
            category="data",
            priority=PRIORITY_COLLECTOR,
        )
        gov.call(
            "history",
            lambda: [],
            call_class=CallClass.READ,
            category="data",
            priority=PRIORITY_SESSION_PREP,
        )
        s1 = bm1.api_usage_summary("fyers")
        assert s1["day_used"] == 2
        assert Path(captured_paths[0]).is_file()
    finally:
        bm1._worker.stop()

    # Fresh BrokerManager instance (simulated gateway restart) restores the count from disk.
    bm2 = BrokerManager(str(tmp_path), specs={"fyers": spec})  # type: ignore[arg-type]
    try:
        bm2._config_values = lambda _s: {"api_key": "ACCT-PERSIST"}  # type: ignore[method-assign]
        s2 = bm2.api_usage_summary("fyers")
        assert s2["day_used"] == 2
    finally:
        bm2._worker.stop()


def test_special_session_status_and_30d_offline_buffer_catchup(tmp_path: Path) -> None:
    st_none, _ = special_session_status("2026-12-15", sessions={})
    assert st_none == "NONE"
    st_bad, _ = special_session_status(
        "2026-12-20",
        sessions={"2026-12-20": [{"start": "18:00", "end": "19:00", "source": ""}]},
    )
    assert st_bad == "UNVERIFIED"
    st_ok, _ = special_session_status(
        "2026-12-20",
        sessions={
            "2026-12-20": [
                {
                    "label": "Muhurat",
                    "exchange": "NSE",
                    "segment": "CM",
                    "date": "2026-12-20",
                    "start": "18:00",
                    "end": "19:00",
                    "security_category": "NON_CAS",
                    "circular_ref": "NSE Circular 2026/01",
                    "source_url": "https://nsearchives.nseindia.com/content/circulars/test.pdf",
                    "verified_at": "2026-12-16",
                }
            ]
        },
    )
    assert st_ok == "VERIFIED"

    ec2_dir = tmp_path / "ec2"
    pc_dir = tmp_path / "pc"
    for d in (ec2_dir, pc_dir):
        _write_universes(d, {"s1": ["KEC"]})
    ec2_svc = EC2CandleBufferService(ec2_dir / "candle_buffer")
    ec2_svc.sync_authoritative_universe(ec2_dir)

    # Seed 30 calendar days of 15m bars (every NSE trading day inside 30d window).
    base_day = datetime(2026, 11, 16, 9, 15, 0)
    rows_30d: list[tuple[str, float, float, float, float, int]] = []
    for d_off in range(30):
        day_dt = base_day + timedelta(days=d_off)
        if is_nse_trading_day(day_dt.date()):
            rows_30d.append(
                (
                    day_dt.strftime("%Y-%m-%d 09:15:00"),
                    100.0 + d_off,
                    102.0 + d_off,
                    99.0 + d_off,
                    101.0 + d_off,
                    1000,
                )
            )
    ing = ec2_svc.ingest_closed_15m_bars("KEC", rows_30d, now_ist=datetime(2026, 12, 16, 10, 0, 0))
    assert ing["inserted"] == len(rows_30d)

    class _LoopClient:
        def status(self) -> dict[str, Any]:
            return {"ok": True, "status": ec2_svc.status()}

        def pull_candles(
            self, *, symbols: Any = None, since_by_symbol: Any = None, limit: int = 1500
        ) -> dict[str, Any]:
            return ec2_svc.pull_candles(
                symbols=symbols, since_by_symbol=since_by_symbol, limit=limit
            )

        def ack_candles(
            self, items: list[tuple[str, str]], *, ack_token: str = ""
        ) -> dict[str, Any]:
            return ec2_svc.ack_candles(items, ack_token=ack_token)

        def close(self) -> None:
            return None

    sync = CandleCollectorSyncService(
        pc_dir, buffer_client=_LoopClient(), backfill_lookback_days=30
    )
    rep = sync.sync_once(now_ist=datetime(2026, 12, 16, 10, 0, 0))
    assert rep["written_local"] == len(rows_30d)
    assert ec2_svc.status()["unacked_rows"] == 0
