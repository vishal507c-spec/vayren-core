"""Gateway tests: delegation without logic, bounded event diffing."""

from pathlib import Path
from typing import Any

from remote.gateway import BackendGateway, HeadlessGateway, entry_signature, new_entries


def _entry(text: str, stamp: str) -> dict[str, Any]:
    return {
        "timestamp": stamp,
        "strategy": "OBR",
        "symbol": "AAA",
        "event": text,
        "status": "ok",
        "category": "ORDERS",
    }


def test_new_entries_empty_previous_resyncs_bounded() -> None:
    current = [_entry(f"e{i}", f"t{i}") for i in range(30)]
    fresh, resync = new_entries([], current, cap=20)
    assert resync is True
    assert len(fresh) == 20
    assert fresh[0]["event"] == "e10"


def test_new_entries_returns_only_fresh_suffix() -> None:
    previous = [_entry(f"e{i}", f"t{i}") for i in range(5)]
    current = list(previous) + [_entry("e5", "t5"), _entry("e6", "t6")]
    fresh, resync = new_entries(previous, current)
    assert resync is False
    assert [item["event"] for item in fresh] == ["e5", "e6"]


def test_new_entries_empty_when_nothing_new() -> None:
    previous = [_entry(f"e{i}", f"t{i}") for i in range(3)]
    fresh, resync = new_entries(previous, list(previous))
    assert (fresh, resync) == ([], False)


def test_new_entries_overlap_lost_resyncs() -> None:
    previous = [_entry("old", "t0")]
    current = [_entry(f"e{i}", f"t{i}") for i in range(5)]
    fresh, resync = new_entries(previous, current)
    assert resync is True
    assert len(fresh) == 5


def test_entry_signature_stable() -> None:
    assert entry_signature(_entry("x", "t")) == ("t", "OBR", "AAA", "x")
    assert entry_signature({}) == ("", "", "", "")


class _FakeBackend(BackendGateway):
    def __init__(self) -> None:
        self.snapshots = 0
        self.commands: list[dict[str, Any]] = []

    def get_snapshot(self) -> dict[str, Any]:
        self.snapshots += 1
        return {"session_status": "STOPPED", "events": []}

    def apply_command(self, action: dict[str, Any]) -> dict[str, Any]:
        self.commands.append(action)
        return {"session_status": "STOPPED", "applied": action}

    def close(self) -> None:
        pass


def test_gateway_interface_delegates() -> None:
    backend = _FakeBackend()
    assert backend.get_snapshot()["session_status"] == "STOPPED"
    assert backend.apply_command({"action": "stop"})["applied"] == {"action": "stop"}
    assert backend.snapshots == 1


def test_headless_gateway_delegates_to_headless(monkeypatch) -> None:  # noqa: ANN001
    import app.headless

    seen: dict[str, Any] = {}

    def _fake_snapshot(data_dir: str, strategy_dir: str, manager: Any = None) -> dict[str, Any]:
        seen["snapshot_args"] = (data_dir, strategy_dir, manager)
        return {"session_status": "STOPPED"}

    def _fake_action(
        data_dir: str, strategy_dir: str, action: dict[str, Any], _manager: Any = None
    ) -> dict[str, Any]:
        seen["action_args"] = (data_dir, strategy_dir, action)
        return {"session_status": "STOPPED"}

    monkeypatch.setattr(app.headless, "_trading_service_snapshot", _fake_snapshot)
    monkeypatch.setattr(app.headless, "_live_action", _fake_action)
    monkeypatch.setattr(HeadlessGateway, "_ensure_manager", lambda _self: None)
    gateway = HeadlessGateway("/data", "/strategies")
    assert gateway.get_snapshot() == {"session_status": "STOPPED"}
    assert gateway.apply_command({"action": "stop"}) == {"session_status": "STOPPED"}
    assert seen["snapshot_args"][:2] == ("/data", "/strategies")
    assert seen["action_args"][2] == {"action": "stop"}
    gateway.close()


def test_headless_gateway_close_is_safe_without_manager() -> None:
    gateway = HeadlessGateway("/data", "/strategies")
    gateway.close()


class _SessionManager:
    """Fake authoritative manager: selection + unified session snapshot."""

    def __init__(self, active: str = "fyers") -> None:
        self._active = active

    def snapshot(self) -> dict[str, Any]:
        return {"active_broker": self._active, "brokers": []}

    def get_session_snapshot(self, broker_id: str) -> dict[str, Any]:
        assert broker_id == self._active
        return {"broker_id": broker_id, "state": "LOGIN_REQUIRED", "version": 4}


def test_get_snapshot_carries_authoritative_session(monkeypatch) -> None:  # noqa: ANN001
    """Every streaming snapshot carries broker_session for the active broker.

    SYSTEM and LIVE must read the same EC2-owned session — the section
    cannot appear only after broker commands.
    """
    import app.headless

    monkeypatch.setattr(
        app.headless,
        "_trading_service_snapshot",
        lambda _d, _s, _m: {"session_status": "STOPPED"},
    )
    monkeypatch.setattr(HeadlessGateway, "_ensure_manager", lambda _self: _SessionManager())
    gateway = HeadlessGateway("/data", "/strategies")
    try:
        live = gateway.get_snapshot()
    finally:
        gateway.close()
    assert live["broker_session"] == {
        "broker_id": "fyers",
        "state": "LOGIN_REQUIRED",
        "version": 4,
    }


def test_get_snapshot_without_manager_stays_minimal(monkeypatch) -> None:  # noqa: ANN001
    import app.headless

    monkeypatch.setattr(
        app.headless,
        "_trading_service_snapshot",
        lambda _d, _s, _m: {"session_status": "STOPPED"},
    )
    monkeypatch.setattr(HeadlessGateway, "_ensure_manager", lambda _self: None)
    gateway = HeadlessGateway("/data", "/strategies")
    try:
        live = gateway.get_snapshot()
    finally:
        gateway.close()
    assert live == {"session_status": "STOPPED"}


def test_broker_history_proxy_does_not_touch_gateway_candle_dbs(monkeypatch, tmp_path) -> None:  # noqa: ANN001
    """broker_history reads symbols/candles from the connected adapter without touching DBs."""
    from datetime import datetime

    class _Adapter:
        def resolve_nse_symbols(self, symbols: list[str]) -> list[dict[str, object]]:
            return [{"tradingsymbol": s, "instrument_token": 555} for s in symbols]

        def fetch_candles(
            self, symbol: str, interval: str, start: datetime, end: datetime
        ) -> list[dict[str, object]]:
            _ = (symbol, interval, start)
            return [
                {
                    "date": end.replace(hour=15, minute=15, second=0, microsecond=0),
                    "open": 100.0,
                    "high": 102.0,
                    "low": 99.0,
                    "close": 101.0,
                    "volume": 500,
                }
            ]

    class _ConnectedMgr:
        def snapshot(self) -> dict[str, str]:
            return {"active_broker": "fyers"}

        def is_connected(self, broker_id: str) -> bool:
            return broker_id == "fyers"

        def get_session_snapshot(self, _broker_id: str) -> dict[str, object]:
            return {"state": "CONNECTED", "auth_valid": True}

        def read_only_adapter(self, _broker_id: str) -> _Adapter:
            return _Adapter()

    db_file = tmp_path / "ACUTAAS.db"
    db_file.write_bytes(b"untouched")
    mtime_before = db_file.stat().st_mtime_ns

    monkeypatch.setattr(HeadlessGateway, "_ensure_manager", lambda _self: _ConnectedMgr())
    gateway = HeadlessGateway(str(tmp_path), str(tmp_path))
    try:
        st = gateway.apply_command({"action": "broker_history", "op": "status"})
        assert st == {"ok": True, "broker_id": "fyers"}

        sym_res = gateway.apply_command(
            {"action": "broker_history", "op": "resolve_nse_symbols", "symbols": ["ACUTAAS"]}
        )
        assert sym_res["ok"] is True
        assert sym_res["rows"] == [{"tradingsymbol": "ACUTAAS", "instrument_token": 555}]

        can_res = gateway.apply_command(
            {
                "action": "broker_history",
                "op": "fetch_candles",
                "symbol": "ACUTAAS",
                "interval": "15m",
                "start_iso": "2026-06-08T15:16:00",
                "end_iso": "2026-11-30T15:15:00",
            }
        )
        assert can_res["ok"] is True
        assert len(can_res["candles"]) == 1
        assert can_res["candles"][0]["close"] == 101.0
    finally:
        gateway.close()

    assert db_file.stat().st_mtime_ns == mtime_before
    assert db_file.read_bytes() == b"untouched"


def test_ec2_gateway_blocks_all_historical_download_writes(tmp_path: Path) -> None:
    """EC2 remote gateway refuses all local-PC historical download write actions."""
    gateway = HeadlessGateway(str(tmp_path), str(tmp_path))
    try:
        for wire in ("dl:download", "dl:retry", "dl:retry-failed", "dl:include-missing"):
            result = gateway.apply_command({"action": "download_action", "wire": wire})
            assert result["ok"] is False, wire
            assert "EC2 candle DB writes are disabled" in result["reason"]
    finally:
        gateway.close()


def test_ec2_gateway_candle_buffer_rpc_and_server_translation(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """EC2 candle_buffer RPC collects only selected closed 15m bars into bounded buffer."""
    from datetime import datetime

    from remote.auth import RemoteRole, TokenEntry
    from remote.server import RemoteServer

    class _BufferAdapter:
        def fetch_candles(
            self, symbol: str, interval: str, _start: datetime, _end: datetime
        ) -> list[dict[str, Any]]:
            assert symbol == "ZEEL"
            assert interval == "15m"
            return [
                {
                    "date": datetime(2026, 12, 4, 9, 15, 0),
                    "open": 120.0,
                    "high": 122.0,
                    "low": 119.5,
                    "close": 121.0,
                    "volume": 500,
                },
                {
                    "date": datetime(2026, 12, 4, 15, 30, 0),  # closed=False (after 15:15)
                    "open": 121.0,
                    "high": 121.5,
                    "low": 120.5,
                    "close": 121.2,
                    "volume": 100,
                },
            ]

    class _ConnectedMgr:
        def snapshot(self) -> dict[str, object]:
            return {"active_broker": "fyers", "brokers": []}

        def is_connected(self, broker_id: str) -> bool:
            return broker_id == "fyers"

        def get_session_snapshot(self, _broker_id: str) -> dict[str, object]:
            return {"state": "CONNECTED", "auth_valid": True}

        def read_only_adapter(self, _broker_id: str) -> _BufferAdapter:
            return _BufferAdapter()

    ec2_data = tmp_path / "ec2_data"
    ec2_data.mkdir()
    untouched = ec2_data / "ZEEL.db"
    untouched.write_bytes(b"do-not-touch")

    monkeypatch.setattr(HeadlessGateway, "_ensure_manager", lambda _self: _ConnectedMgr())
    gateway = HeadlessGateway(str(ec2_data), str(tmp_path / "strats"))
    server = RemoteServer(
        gateway,
        {"op": TokenEntry(name="op", role=RemoteRole.TRADE, secret="t" * 32)},
    )
    try:
        sub_cmd = server._translate_command(
            "candle_buffer",
            {"op": "set_subscription", "symbols": ["ZEEL"], "source": "test"},
            "req-1",
        )
        assert sub_cmd is not None
        sub_raw = gateway.apply_command(sub_cmd)
        sub_wrapped = server._command_result("candle_buffer", sub_raw)
        assert sub_wrapped["ok"] is True
        assert sub_wrapped["candle_buffer"]["symbols"] == ["ZEEL"]

        col_cmd = server._translate_command(
            "candle_buffer",
            {"op": "collect_once", "now_iso": "2026-12-04T15:35:00", "lookback_days": 1},
            "req-2",
        )
        assert col_cmd is not None
        col_raw = gateway.apply_command(col_cmd)
        assert col_raw["inserted_this_cycle"] == 1
        assert col_raw["quarantined_count"] == 1

        pull_cmd = server._translate_command(
            "candle_buffer",
            {"op": "pull_candles", "symbols": ["ZEEL"], "limit": 50},
            "req-3",
        )
        assert pull_cmd is not None
        pull_raw = gateway.apply_command(pull_cmd)
        assert len(pull_raw["candles"]) == 1
        assert pull_raw["candles"][0]["candle_time"] == "2026-12-04 09:15:00"

        ack_cmd = server._translate_command(
            "candle_buffer",
            {
                "op": "ack_candles",
                "items": [["ZEEL", "2026-12-04 09:15:00"]],
                "ack_token": "rpc-test",
            },
            "req-4",
        )
        assert ack_cmd is not None
        ack_raw = gateway.apply_command(ack_cmd)
        assert ack_raw["acked_count"] == 1
        assert ack_raw["remaining_unacked"] == 0
    finally:
        gateway.close()

    assert untouched.read_bytes() == b"do-not-touch"


def test_headless_gateway_market_stream_non_stealing(monkeypatch, tmp_path: Path) -> None:  # noqa: ANN001
    from remote.auth import RemoteRole, TokenEntry
    from remote.server import RemoteServer

    class _FanoutMarketData:
        def __init__(self) -> None:
            self.subscribed: list[tuple[str, ...]] = []
            self.consumers: set[str] = {"default"}
            self.queues: dict[str, list[dict[str, Any]]] = {"default": []}
            self.data_age_s = 0.25

        def health(self) -> tuple[bool, str]:
            return True, "connected"

        def register_consumer(self, consumer_id: str) -> None:
            self.consumers.add(consumer_id)
            self.queues.setdefault(consumer_id, [])

        def unregister_consumer(self, consumer_id: str) -> None:
            self.consumers.discard(consumer_id)
            self.queues.pop(consumer_id, None)

        def subscribe(self, symbols: tuple[str, ...]) -> None:
            self.subscribed.append(tuple(symbols))

        def push_tick(self, tick: dict[str, Any]) -> None:
            for cid in list(self.consumers):
                self.queues.setdefault(cid, []).append(dict(tick))

        def poll(self, consumer_id: str = "default") -> tuple[dict[str, Any], ...]:
            items = tuple(self.queues.get(consumer_id, []))
            self.queues[consumer_id] = []
            return items

    md = _FanoutMarketData()

    class _ConnectedMgr:
        def snapshot(self) -> dict[str, object]:
            return {"active_broker": "fyers", "brokers": []}

        def is_connected(self, broker_id: str) -> bool:
            return broker_id == "fyers"

        def get_session_snapshot(self, _broker_id: str) -> dict[str, object]:
            return {"state": "CONNECTED", "auth_valid": True}

        def market_data_face(self, _broker_id: str) -> _FanoutMarketData:
            return md

    monkeypatch.setattr(HeadlessGateway, "_ensure_manager", lambda _self: _ConnectedMgr())
    gateway = HeadlessGateway(str(tmp_path / "data"), str(tmp_path / "strats"))
    server = RemoteServer(
        gateway,
        {"op": TokenEntry(name="op", role=RemoteRole.TRADE, secret="t" * 32)},
    )
    try:
        sub_cmd = server._translate_command(
            "market_stream", {"op": "subscribe", "symbol": "ZEEL"}, "req-m1"
        )
        assert sub_cmd is not None
        sub_out = gateway.apply_command(sub_cmd)
        assert sub_out["ok"] is True
        assert sub_out["subscribed_symbol"] == "ZEEL"
        assert "market_chart" in md.consumers
        assert md.subscribed == [("NSE:ZEEL-EQ",)]

        md.push_tick(
            {
                "symbol": "NSE:ZEEL-EQ",
                "price": 124.5,
                "timestamp": "2026-12-04T09:16:00+05:30",
                "volume": 1200.0,
                "volume_kind": "cumulative_day",
                "raw_ltp_present": True,
            }
        )
        md.push_tick(
            {
                "symbol": "NSE:KEC-EQ",
                "price": 900.0,
                "timestamp": "2026-12-04T09:16:01+05:30",
                "volume": 300.0,
                "volume_kind": "cumulative_day",
                "raw_ltp_present": True,
            }
        )

        poll_cmd = server._translate_command(
            "market_stream", {"op": "poll_ticks", "symbol": "ZEEL"}, "req-m2"
        )
        assert poll_cmd is not None
        poll_out = gateway.apply_command(poll_cmd)
        assert poll_out["ok"] is True
        assert len(poll_out["ticks"]) == 1
        assert poll_out["ticks"][0]["symbol"] == "ZEEL"
        assert poll_out["ticks"][0]["price"] == 124.5
        assert poll_out["ticks"][0]["volume_kind"] == "cumulative_day"

        # Default LIVE consumer still retains BOTH queued ticks untouched.
        assert len(md.poll(consumer_id="default")) == 2

        st_cmd = server._translate_command(
            "market_stream", {"op": "status", "symbol": "ZEEL"}, "req-m3"
        )
        assert st_cmd is not None
        st_out = gateway.apply_command(st_cmd)
        assert st_out["ok"] is True
        assert st_out["connected"] is True

        unsub_cmd = server._translate_command("market_stream", {"op": "unsubscribe"}, "req-m4")
        assert unsub_cmd is not None
        unsub_out = gateway.apply_command(unsub_cmd)
        assert unsub_out == {"ok": True, "subscribed_symbol": ""}
        assert "market_chart" not in md.consumers
    finally:
        gateway.close()
