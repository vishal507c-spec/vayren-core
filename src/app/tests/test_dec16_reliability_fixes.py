"""Dec-16 reliability fixes: WS dict-poll contract, LIVE-only health
targets, quarantine aging, worker status_reason persistence, buffer
audit/recovery dry-run. All isolated — no broker/network calls.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from app.services.candle_data_health_service import CandleDataHealthService
from app.services.ec2_candle_buffer_service import EC2CandleBufferService
from app.services.live_trading_service import LiveTradingService
from data.candle_policy import VENUE_TZ
from remote.gateway import HeadlessGateway

_LIVE21 = [
    "AVANTIFEED",
    "CRAMC",
    "DAMCAPITAL",
    "DCW",
    "DREDGECORP",
    "IFCI",
    "JSWCEMENT",
    "KAYNES",
    "KEC",
    "LXCHEM",
    "MOIL",
    "NETWEB",
    "NOCIL",
    "RAILTEL",
    "ROUTE",
    "SAGILITY",
    "SCI",
    "TEXRAIL",
    "VIKRAN",
    "WAAREERTL",
    "ZEEL",
]


def _write_universes(root: Path, symbols: list[str]) -> None:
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


class _DictMd:
    """Fake market-data face honouring the REAL poll() contract: dicts."""

    def __init__(self, batches: list[list[dict[str, Any]]]) -> None:
        self._batches = list(batches)
        self._queues: dict[str, list[dict[str, Any]]] = {}
        self.subscribed: tuple[str, ...] = ()
        self._consumers: set[str] = set()

    def register_consumer(self, cid: str) -> None:
        self._consumers.add(cid)
        self._queues.setdefault(cid, [])

    def unregister_consumer(self, cid: str) -> None:
        self._consumers.discard(cid)

    def subscribe(self, syms: tuple[str, ...]) -> None:
        self.subscribed = tuple(syms)

    def poll(self, consumer_id: str = "") -> list[dict[str, Any]]:
        _ = consumer_id  # single-queue fake: consumer cursor not modelled
        out: list[dict[str, Any]] = []
        for batch in self._batches:
            out.extend(batch)
        self._batches = []
        return out

    def health(self) -> tuple[bool, str]:
        return True, "CONNECTED"


class _FakeMgr:
    def __init__(self, md: _DictMd) -> None:
        self._md = md

    def snapshot(self) -> dict[str, object]:
        return {"active_broker": "fyers", "brokers": []}

    def is_connected(self, broker_id: str) -> bool:
        return broker_id == "fyers"

    def get_session_snapshot(self, _bid: str) -> dict[str, Any]:
        return {"state": "CONNECTED", "auth_valid": True}

    def market_data_face(self, _bid: str) -> _DictMd:
        return self._md

    def read_only_adapter(self, _bid: str) -> None:
        return None

    def api_usage_summary(self, _bid: str = "fyers") -> dict[str, Any]:
        return {"day_used": 0, "per_day": 4500, "cooldown_remaining_s": 0.0}


def _tick_dict(sym: str, price: float, when: datetime, cum_vol: int) -> dict[str, Any]:
    return {
        "symbol": f"NSE:{sym}-EQ",
        "price": price,
        "timestamp": when.strftime("%Y-%m-%d %H:%M:%S"),
        "exchange_timestamp": when.replace(tzinfo=VENUE_TZ).timestamp(),
        "volume": float(cum_vol),
        "volume_kind": "cumulative_day",
        "raw_ltp_present": True,
    }


def test_gateway_ws_step_consumes_dict_poll_contract(monkeypatch: Any, tmp_path: Path) -> None:
    """Dec-16 drop: poll() returns dicts; gateway must not object-drop them."""
    ec2_data = tmp_path / "ec2_data"
    _write_universes(ec2_data, ["KEC"])
    base = datetime(2026, 12, 15, 9, 15, 2)
    batch = [
        _tick_dict("KEC", 500.0, base, 100),
        _tick_dict("KEC", 503.0, base + timedelta(minutes=7), 180),
        _tick_dict("KEC", 505.0, base + timedelta(minutes=15, seconds=3), 210),
        {"symbol": "", "price": 1.0},  # malformed: counted, never silent
        {"symbol": "NSE:KEC-EQ", "price": 0.0},  # no price: counted
    ]
    fake_md = _DictMd([batch])
    mgr = _FakeMgr(fake_md)
    monkeypatch.setattr(HeadlessGateway, "_ensure_manager", lambda _self: mgr)
    gw = HeadlessGateway(str(ec2_data), str(tmp_path / "strats"))
    try:
        svc = gw._get_candle_buffer_service()
        gw._step_ec2_ws_collector(svc)
        pulled = svc.pull_candles(symbols=["KEC"])
        assert [c["candle_time"] for c in pulled["candles"]] == [
            "2026-12-15 09:15:00",
            "2026-12-15 09:30:00",
        ]
        assert all(c["source"] == "fyers_ws" for c in pulled["candles"])
        diag = gw._ec2_ws_diag
        assert diag["polled"] == 5
        assert diag["submitted"] == 3
        assert diag["accepted"] == 3
        assert diag["dropped_no_symbol"] == 1
        assert diag["dropped_no_price"] == 1
        assert diag["bars_inserted"] == 2
    finally:
        gw.close()


def test_full_trading_day_simulation_21x25_dict_ticks(monkeypatch: Any, tmp_path: Path) -> None:
    """21 LIVE stocks x 25 slots of valid dict ticks -> 525 buffered bars.

    Runs with the LIVE trading engine never started and no UI client —
    collection must be fully independent (zero-laptop architecture).
    """
    ec2_data = tmp_path / "ec2_data"
    _write_universes(ec2_data, list(_LIVE21))
    day = datetime(2026, 12, 15)
    ticks: list[dict[str, Any]] = []
    slot0 = day.replace(hour=9, minute=15)
    for idx, sym in enumerate(_LIVE21):
        price = 100.0 + idx
        cum = 0
        for slot in range(25):
            start = slot0 + timedelta(minutes=15 * slot)
            cum += 10
            ticks.append(_tick_dict(sym, price, start + timedelta(seconds=5), cum))
            cum += 7
            ticks.append(_tick_dict(sym, price + 0.5, start + timedelta(seconds=120), cum))
    fake_md = _DictMd([ticks])
    mgr = _FakeMgr(fake_md)
    monkeypatch.setattr(HeadlessGateway, "_ensure_manager", lambda _self: mgr)
    gw = HeadlessGateway(str(ec2_data), str(tmp_path / "strats"))
    try:
        svc = gw._get_candle_buffer_service()
        gw._step_ec2_ws_collector(svc)
        gw._step_ec2_ws_collector(svc)  # second step: flush-only, poll empty
        pulled = svc.pull_candles(symbols=list(_LIVE21), limit=5000)
        assert len(pulled["candles"]) == 525
        per_sym: dict[str, int] = {}
        for c in pulled["candles"]:
            per_sym[str(c["symbol"])] = per_sym.get(str(c["symbol"]), 0) + 1
        assert per_sym == dict.fromkeys(_LIVE21, 25)
        assert gw._ec2_ws_diag["bars_inserted"] == 525
        assert gw._ec2_ws_diag["dropped_no_symbol"] == 0
        assert gw._ec2_ws_diag["dropped_no_price"] == 0
    finally:
        gw.close()


def test_health_targets_follow_live_universe_not_legacy_selection(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _write_universes(data_dir, ["KEC", "IFCI"])
    live = data_dir / "live"
    (live / "candle_collector_selection.json").write_text(
        json.dumps({"symbols": ["KEC", "IFCI", "SBIN", "TATASTEEL", "RELIANCE"]}),
        encoding="utf-8",
    )
    snap = CandleDataHealthService(data_dir).build_health_snapshot(
        now_ist=datetime(2026, 12, 15, 16, 0),
        ec2_status={},
        broker_connected=True,
    )
    assert snap["selection_source"] == "live_universe"
    assert snap["selected_count"] == 2
    assert {r["symbol"] for r in snap["symbols"]} == {"KEC", "IFCI"}

    # Strategy change flows through automatically — nothing hardcoded.
    _write_universes(data_dir, ["SBIN"])
    snap2 = CandleDataHealthService(data_dir).build_health_snapshot(
        now_ist=datetime(2026, 12, 15, 16, 0),
        ec2_status={},
        broker_connected=True,
    )
    assert snap2["selected_count"] == 1
    assert snap2["symbols"][0]["symbol"] == "SBIN"


def test_quarantine_historical_records_age_out_of_error(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _write_universes(data_dir, ["KEC"])
    qpath = data_dir / "live" / "candle_collector_quarantine.jsonl"
    old = [{"recorded_at": "2026-11-01T09:00:00+05:30", "symbol": "KEC", "reason": "x"}] * 6
    qpath.write_text("\n".join(json.dumps(r) for r in old), encoding="utf-8")
    snap = CandleDataHealthService(data_dir).build_health_snapshot(
        now_ist=datetime(2026, 12, 15, 16, 0),
        ec2_status={},
        broker_connected=True,
    )
    assert snap["quarantine_recent_count"] == 0
    assert snap["quarantine_historical_count"] == 6
    assert snap["overall_state"] != "ERROR"
    assert all(a["code"] != "REPEATED_REJECTS" for a in snap["alerts"])

    recent = [
        {
            "recorded_at": "2026-12-15T09:00:00+05:30",
            "symbol": "KEC",
            "raw_stamp": f"2026-12-15 09:{i:02d}:00",
            "reason": "x",
        }
        for i in range(6)
    ]
    qpath.write_text("\n".join(json.dumps(r) for r in recent), encoding="utf-8")
    snap2 = CandleDataHealthService(data_dir).build_health_snapshot(
        now_ist=datetime(2026, 12, 15, 16, 0),
        ec2_status={},
        broker_connected=True,
    )
    assert snap2["quarantine_recent_count"] == 6
    assert snap2["overall_state"] == "ERROR"
    assert any(a["code"] == "REPEATED_REJECTS" for a in snap2["alerts"])

    # The SAME rejection event repeated many times counts once: duplicates must
    # not inflate the alert or keep it active forever.
    dup = [
        {
            "recorded_at": "2026-12-15T09:00:00+05:30",
            "symbol": "KEC",
            "raw_stamp": "2026-12-15 09:45:00",
            "reason": "x",
        }
    ] * 13
    qpath.write_text("\n".join(json.dumps(r) for r in dup), encoding="utf-8")
    snap3 = CandleDataHealthService(data_dir).build_health_snapshot(
        now_ist=datetime(2026, 12, 15, 16, 0),
        ec2_status={},
        broker_connected=True,
    )
    assert snap3["quarantine_recent_count"] == 1
    assert all(a["code"] != "REPEATED_REJECTS" for a in snap3["alerts"])


def test_worker_last_error_persists_across_restore(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    strat_dir = tmp_path / "strategies"
    data_dir.mkdir(parents=True)
    strat_dir.mkdir(parents=True)
    svc = LiveTradingService(data_dir=data_dir, strategy_dir=strat_dir)
    svc._status = "ERROR"
    svc._status_reason = "session build failed: api budget shed (budget exhausted)"
    svc._persist()

    restored = LiveTradingService(data_dir=data_dir, strategy_dir=strat_dir)
    assert restored._status == "STOPPED"
    assert restored._status_reason == ""
    assert restored._last_error_reason == "session build failed: api budget shed (budget exhausted)"
    assert restored._last_error_at
    snap = restored.snapshot()
    assert snap["session_status"] == "STOPPED"
    assert snap["last_error_reason"] == restored._last_error_reason
    assert snap["last_error_at"] == restored._last_error_at


def test_ws_alarm_only_fires_when_step_drops_quotes(
    monkeypatch: Any, tmp_path: Path, caplog: Any
) -> None:
    """Anti-silent-drop alarm is per-step: an empty poll (market closed)
    must stay silent; a step that drops every quote must warn once."""
    import logging

    ec2_data = tmp_path / "ec2_data"
    _write_universes(ec2_data, ["KEC"])
    fake_md = _DictMd([[{"symbol": "", "price": 1.0}]])
    mgr = _FakeMgr(fake_md)
    monkeypatch.setattr(HeadlessGateway, "_ensure_manager", lambda _self: mgr)
    gw = HeadlessGateway(str(ec2_data), str(tmp_path / "strats"))
    try:
        svc = gw._get_candle_buffer_service()
        with caplog.at_level(logging.WARNING, logger="remote.gateway"):
            gw._step_ec2_ws_collector(svc)
            gw._step_ec2_ws_collector(svc)  # empty poll: no second alarm
        hits = [r for r in caplog.records if "poll contract mismatch" in r.getMessage()]
        assert len(hits) == 1
    finally:
        gw.close()


def test_buffer_audit_and_recovery_plan_are_readonly_dry_runs(tmp_path: Path) -> None:
    def _forbidden_fetch(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("dry-run must never call the broker")

    svc = EC2CandleBufferService(tmp_path / "buf", history_fn=_forbidden_fetch)
    svc.set_subscription(["KEC", "IFCI"], source="test")
    svc.ingest_closed_15m_bars(
        "KEC",
        [("2026-12-15 09:15:00", 500.0, 505.0, 499.0, 503.0, 100)],
        now_ist=datetime(2026, 12, 15, 9, 31),
    )
    svc.ingest_closed_15m_bars(
        "SBIN",  # non-LIVE symbol row (legacy backlog shape)
        [("2026-12-15 09:15:00", 700.0, 705.0, 699.0, 703.0, 200)],
        now_ist=datetime(2026, 12, 15, 9, 31),
    )
    svc.ack_candles([("KEC", "2026-12-15 09:15:00")], ack_token="t")

    audit = svc.audit_backlog(now_ist=datetime(2026, 12, 15, 16, 0))
    assert audit["live_unacked_rows"] == 0
    assert audit["live_acked_rows"] == 1
    assert audit["nonlive_unacked_rows"] == 1
    assert audit["distinct_symbols_in_buffer"] == 2

    plan = svc.build_recovery_plan(now_ist=datetime(2026, 12, 15, 16, 0), lookback_days=0)
    assert plan["symbol_count"] == 2
    assert plan["symbols"]["KEC"]["missing_count"] == 24
    assert plan["symbols"]["IFCI"]["missing_count"] == 25
    assert plan["total_missing"] == 49
    assert plan["symbols"]["KEC"]["fetch_ranges"]

    # Nothing was fetched, acked or deleted by audit/plan.
    pulled = svc.pull_candles(symbols=["SBIN"])
    assert len(pulled["candles"]) == 1
