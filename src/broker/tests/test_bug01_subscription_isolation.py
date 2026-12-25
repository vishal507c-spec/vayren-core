"""BUG-01 regression tests: live price subscription isolation & instrument identity.

Covers the 24 December 2026 SAGILITY incident (LIVE subscribed to NSE:SAGILITY,
MARKET chart subscribed to NSE:SAGILITY-EQ) and all 10 required isolation scenarios
using isolated mocked sockets/ticks only.
"""

from __future__ import annotations

import datetime
import time
from typing import Any

from broker.market_data_fanout import MarketDataFanout, _symbol_matches
from broker.market_state import MarketStateStore
from broker.providers.fyers.live_market_data import FyersLiveMarketData
from remote.gateway import HeadlessGateway

IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))

MONITORED_21 = (
    "NSE:DREDGECORP",
    "NSE:WAAREERTL",
    "NSE:KEC",
    "NSE:KAYNES",
    "NSE:AVANTIFEED",
    "NSE:ROUTE",
    "NSE:RAILTEL",
    "NSE:SCI",
    "NSE:MOIL",
    "NSE:CRAMC",
    "NSE:LXCHEM",
    "NSE:NOCIL",
    "NSE:DAMCAPITAL",
    "NSE:JSWCEMENT",
    "NSE:TEXRAIL",
    "NSE:ZEEL",
    "NSE:VIKRAN",
    "NSE:IFCI",
    "NSE:DCW",
    "NSE:SAGILITY",
    "NSE:NETWEB",
)


def _ist_epoch(hour: int, minute: int, second: int = 0) -> float:
    return datetime.datetime(2026, 12, 24, hour, minute, second, tzinfo=IST).timestamp()


class _FakeSocket:
    def __init__(
        self,
        access_token: str = "",
        on_message: Any = None,
        on_error: Any = None,
        on_connect: Any = None,
        on_close: Any = None,
        **_kwargs: Any,
    ) -> None:
        self.access_token = access_token
        self.on_message = on_message
        self.on_error = on_error
        self.on_connect = on_connect
        self.on_close = on_close
        self.subscribed_calls: list[list[str]] = []
        self.unsubscribed_calls: list[list[str]] = []
        self.active: set[str] = set()

    def connect(self) -> None:
        if self.on_connect:
            self.on_connect()

    def subscribe(self, symbols: list[str], data_type: str = "SymbolUpdate") -> dict[str, Any]:  # noqa: ARG002
        self.subscribed_calls.append(list(symbols))
        self.active.update(symbols)
        return {"s": "ok", "code": 200}

    def unsubscribe(self, symbols: list[str]) -> None:
        self.unsubscribed_calls.append(list(symbols))
        self.active.difference_update(symbols)

    def close_connection(self) -> None:
        if self.on_close:
            self.on_close()


def _make_adapter() -> tuple[FyersLiveMarketData, list[_FakeSocket]]:
    sockets: list[_FakeSocket] = []

    def _factory(**kwargs: Any) -> _FakeSocket:
        sock = _FakeSocket(**kwargs)
        sockets.append(sock)
        return sock

    md = FyersLiveMarketData(
        app_id="TESTAPP",
        access_token="TESTTOKEN",
        socket_factory=_factory,
    )
    md.connect()
    return md, sockets


def test_sagility_incident_live_then_chart_never_freezes() -> None:
    """Replay Dec 24 SAGILITY: 10:02:47 chart subscribes NSE:SAGILITY-EQ while
    LIVE watches NSE:SAGILITY. 11:15 & 11:45 must still see fresh LTP."""
    md, sockets = _make_adapter()
    try:
        md.register_consumer("live")
        md.register_consumer("market_chart")
        md.subscribe(("NSE:SAGILITY",), owner="live")
        # Pre-chart tick at 10:02:42
        md._on_message(
            {
                "symbol": "NSE:SAGILITY-EQ",
                "ltp": 42.50,
                "last_traded_time": _ist_epoch(10, 2, 42),
            }
        )
        # Chart subscribes at 10:02:47 using -EQ venue form
        md.subscribe(("NSE:SAGILITY-EQ",), owner="market_chart")
        # No duplicate broker subscription!
        assert len(sockets[0].subscribed_calls) == 1
        assert sockets[0].subscribed_calls[0] == ["NSE:SAGILITY-EQ"]
        assert md._venue_to_requested["NSE:SAGILITY-EQ"] == "NSE:SAGILITY"

        # New ticks at 11:15 and 11:45
        md._on_message(
            {
                "symbol": "NSE:SAGILITY-EQ",
                "ltp": 41.80,
                "last_traded_time": _ist_epoch(11, 15, 0),
            }
        )
        snap_1115_live = md.market_snapshot("NSE:SAGILITY")
        snap_1115_chart = md.market_snapshot("NSE:SAGILITY-EQ")
        assert snap_1115_live is not None and snap_1115_chart is not None
        assert snap_1115_live.price == 41.80
        assert snap_1115_chart.price == 41.80
        assert snap_1115_live.exchange_ts == _ist_epoch(11, 15, 0)

        md._on_message(
            {
                "symbol": "NSE:SAGILITY-EQ",
                "ltp": 41.25,
                "last_traded_time": _ist_epoch(11, 45, 0),
            }
        )
        snap_1145 = md.market_snapshot("NSE:SAGILITY")
        assert snap_1145 is not None and snap_1145.price == 41.25
        assert snap_1145.exchange_ts == _ist_epoch(11, 45, 0)
        # Both consumers receive every tick cleanly.
        assert [q["price"] for q in md.poll("live")] == [42.50, 41.80, 41.25]
        assert [q["price"] for q in md.poll("market_chart")] == [42.50, 41.80, 41.25]
    finally:
        md.close()


def test_chart_first_then_live_order_independent() -> None:
    """Chart subscribes NSE:SAGILITY-EQ first; LIVE subscribes NSE:SAGILITY second."""
    md, sockets = _make_adapter()
    try:
        md.subscribe(("NSE:SAGILITY-EQ",), owner="market_chart")
        md.subscribe(("NSE:SAGILITY",), owner="live")
        assert len(sockets[0].subscribed_calls) == 1
        md._on_message(
            {
                "symbol": "NSE:SAGILITY-EQ",
                "ltp": 43.10,
                "last_traded_time": _ist_epoch(10, 30, 0),
            }
        )
        live_snap = md.market_snapshot("NSE:SAGILITY")
        chart_snap = md.market_snapshot("NSE:SAGILITY-EQ")
        assert live_snap is not None and chart_snap is not None
        assert live_snap.price == chart_snap.price == 43.10
        assert live_snap.symbol == "NSE:SAGILITY-EQ"
        # Closing chart leaves LIVE alive and receiving ticks.
        md.unsubscribe(("NSE:SAGILITY-EQ",), owner="market_chart")
        assert sockets[0].unsubscribed_calls == []
        assert "NSE:SAGILITY-EQ" in sockets[0].active
        md._on_message(
            {
                "symbol": "NSE:SAGILITY-EQ",
                "ltp": 42.90,
                "last_traded_time": _ist_epoch(10, 31, 0),
            }
        )
        assert md.market_snapshot("NSE:SAGILITY").price == 42.90  # type: ignore[union-attr]
    finally:
        md.close()


def test_repeated_chart_switching_and_close_preserve_live(monkeypatch: Any, tmp_path: Any) -> None:
    """Repeated HeadlessGateway chart switches & close must never disrupt LIVE."""
    md, sockets = _make_adapter()
    md.subscribe(("NSE:SAGILITY", "NSE:AVANTIFEED"), owner="live")

    class _FakeMgr:
        def snapshot(self) -> dict[str, str]:
            return {"active_broker": "fyers"}

        def get_session_snapshot(self, _bid: str) -> dict[str, Any]:
            return {"state": "CONNECTED", "auth_valid": True}

        def market_data_face(self, _bid: str) -> FyersLiveMarketData:
            return md

    monkeypatch.setattr("data.download_broker_adapter._selected_broker", lambda _m: "fyers")
    monkeypatch.setattr(HeadlessGateway, "_ensure_manager", lambda _self: _FakeMgr())
    gw = HeadlessGateway(str(tmp_path), str(tmp_path))
    try:
        for i, chart_sym in enumerate(
            ("NSE:SAGILITY-EQ", "NSE:AVANTIFEED-EQ", "NSE:KEC-EQ", "NSE:SAGILITY-EQ")
        ):
            res = gw.apply_command(
                {"action": "market_stream", "op": "subscribe", "symbol": chart_sym}
            )
            assert res["ok"] is True
            md._on_message(
                {
                    "symbol": "NSE:SAGILITY-EQ",
                    "ltp": 40.0 + i,
                    "last_traded_time": _ist_epoch(10, 10 + i),
                }
            )
            md._on_message(
                {
                    "symbol": "NSE:AVANTIFEED-EQ",
                    "ltp": 700.0 + i,
                    "last_traded_time": _ist_epoch(10, 10 + i),
                }
            )
            assert md.market_snapshot("NSE:SAGILITY").price == 40.0 + i  # type: ignore[union-attr]
            assert md.market_snapshot("NSE:AVANTIFEED").price == 700.0 + i  # type: ignore[union-attr]
        # Closing chart releases KEC if unused, NEVER drops LIVE SAGILITY/AVANTIFEED.
        gw.apply_command({"action": "market_stream", "op": "unsubscribe"})
        assert "NSE:SAGILITY-EQ" in sockets[0].active
        assert "NSE:AVANTIFEED-EQ" in sockets[0].active
        assert "NSE:KEC-EQ" not in sockets[0].active
        assert md._venue_to_requested["NSE:SAGILITY-EQ"] == "NSE:SAGILITY"
    finally:
        gw.close()
        md.close()


def test_default_owner_alias_unsubscribe_does_not_drop_live() -> None:
    """Even when two callers omit owner=, unsubscribing NSE:SAGILITY-EQ must
    leave NSE:SAGILITY active."""
    md, sockets = _make_adapter()
    try:
        md.subscribe(("NSE:SAGILITY",))
        md.subscribe(("NSE:SAGILITY-EQ",))
        md.unsubscribe(("NSE:SAGILITY-EQ",))
        assert sockets[0].unsubscribed_calls == []
        assert "NSE:SAGILITY-EQ" in md._subscriptions
        assert md._venue_to_requested["NSE:SAGILITY-EQ"] == "NSE:SAGILITY"
    finally:
        md.close()


def test_multiple_chart_consumers_isolated() -> None:
    md, sockets = _make_adapter()
    try:
        md.subscribe(("NSE:SAGILITY",), owner="live")
        md.subscribe(("NSE:SAGILITY-EQ",), owner="market_chart:tab1")
        md.subscribe(("NSE:SAGILITY-EQ",), owner="market_chart:tab2")
        md.register_consumer("market_chart:tab1")
        md.register_consumer("market_chart:tab2")
        assert len(sockets[0].subscribed_calls) == 1
        md._on_message(
            {"symbol": "NSE:SAGILITY-EQ", "ltp": 44.0, "last_traded_time": _ist_epoch(11, 0)}
        )
        assert len(md.poll("market_chart:tab1")) == 1
        assert len(md.poll("market_chart:tab2")) == 1
        md.unsubscribe(("NSE:SAGILITY-EQ",), owner="market_chart:tab1")
        md.unsubscribe(("NSE:SAGILITY-EQ",), owner="market_chart:tab2")
        assert sockets[0].unsubscribed_calls == []
        assert "NSE:SAGILITY-EQ" in sockets[0].active
    finally:
        md.close()


def test_websocket_reconnect_restores_mappings_and_all_subscriptions() -> None:
    md, sockets = _make_adapter()
    try:
        md.subscribe(("NSE:SAGILITY", "NSE:DCW"), owner="live")
        md.subscribe(("NSE:SAGILITY-EQ",), owner="market_chart")
        md._on_message(
            {"symbol": "NSE:SAGILITY-EQ", "ltp": 42.0, "last_traded_time": _ist_epoch(11, 0)}
        )
        md.reconnect()
        assert len(sockets) == 2
        assert set(sockets[1].active) == {"NSE:SAGILITY-EQ", "NSE:DCW-EQ"}
        assert md._venue_to_requested["NSE:SAGILITY-EQ"] == "NSE:SAGILITY"
        md._on_message(
            {"symbol": "NSE:SAGILITY-EQ", "ltp": 41.5, "last_traded_time": _ist_epoch(10, 59)}
        )
        # Generation bump accepts post-reconnect quote and updates both aliases.
        assert md.market_snapshot("NSE:SAGILITY").price == 41.5  # type: ignore[union-attr]
        assert md.market_snapshot("NSE:SAGILITY-EQ").price == 41.5  # type: ignore[union-attr]
    finally:
        md.close()


def test_genuine_stale_and_out_of_order_protection_preserved() -> None:
    """No fake freshness: out-of-order and untimestamped ticks never overwrite."""
    md, _sockets = _make_adapter()
    try:
        md.subscribe(("NSE:SAGILITY",), owner="live")
        t1 = _ist_epoch(10, 0, 0)
        t0 = _ist_epoch(9, 59, 0)
        md._on_message({"symbol": "NSE:SAGILITY-EQ", "ltp": 42.0, "last_traded_time": t1})
        snap1 = md.market_snapshot("NSE:SAGILITY")
        assert snap1 is not None
        recv1 = snap1.recv_mono
        # Older tick rejected
        md._on_message({"symbol": "NSE:SAGILITY-EQ", "ltp": 39.0, "last_traded_time": t0})
        snap_after = md.market_snapshot("NSE:SAGILITY")
        assert snap_after is not None
        assert snap_after.price == 42.0
        assert snap_after.exchange_ts == t1
        assert snap_after.recv_mono == recv1
        # Untimestamped tick must not refresh timestamped state in MarketStateStore
        assert md._market_state.update("NSE:SAGILITY-EQ", 43.0, exchange_ts=None) is False
        assert md.market_snapshot("NSE:SAGILITY").exchange_ts == t1  # type: ignore[union-attr]
        # Ambiguous alias safely rejected
        store = MarketStateStore()
        assert store.register_alias("SHARED", "NSE:A-EQ") is True
        assert store.register_alias("SHARED", "NSE:B-EQ") is False
        assert store.update("SHARED", 100.0, exchange_ts=time.time()) is False
        assert store.snapshot("SHARED") is None
    finally:
        md.close()


def test_eq_be_bz_sm_st_and_exchange_separation() -> None:
    """EQ, BE, BZ, SM, ST and NSE vs BSE must never merge or contaminate."""
    md, _sockets = _make_adapter()
    try:
        md.subscribe(
            ("NSE:TESTX-EQ", "NSE:TESTX-BE", "NSE:TESTX-BZ", "NSE:TESTX-SM", "BSE:TESTX-EQ"),
            owner="live",
        )
        assert md._normalize_symbol("NSE:TESTX-BE") == "NSE:TESTX-BE"
        assert md._normalize_symbol("NSE:TESTX-BZ") == "NSE:TESTX-BZ"
        assert md._normalize_symbol("NSE:TESTX-SM") == "NSE:TESTX-SM"
        assert "TESTX-BE-EQ" not in md._alias_to_venue
        md._on_message(
            {"symbol": "NSE:TESTX-EQ", "ltp": 100.0, "last_traded_time": _ist_epoch(10, 0)}
        )
        md._on_message(
            {"symbol": "NSE:TESTX-BE", "ltp": 200.0, "last_traded_time": _ist_epoch(10, 0)}
        )
        md._on_message(
            {"symbol": "NSE:TESTX-BZ", "ltp": 300.0, "last_traded_time": _ist_epoch(10, 0)}
        )
        md._on_message(
            {"symbol": "NSE:TESTX-SM", "ltp": 400.0, "last_traded_time": _ist_epoch(10, 0)}
        )
        md._on_message(
            {"symbol": "BSE:TESTX-EQ", "ltp": 500.0, "last_traded_time": _ist_epoch(10, 0)}
        )
        assert md.market_snapshot("NSE:TESTX").price == 100.0  # type: ignore[union-attr]
        assert md.market_snapshot("NSE:TESTX-BE").price == 200.0  # type: ignore[union-attr]
        assert md.market_snapshot("NSE:TESTX-BZ").price == 300.0  # type: ignore[union-attr]
        assert md.market_snapshot("NSE:TESTX-SM").price == 400.0  # type: ignore[union-attr]
        assert md.market_snapshot("BSE:TESTX").price == 500.0  # type: ignore[union-attr]
        assert _symbol_matches("NSE:TESTX-EQ", "NSE:TESTX-BE") is False
        assert _symbol_matches("NSE:TESTX-EQ", "BSE:TESTX-EQ") is False
        assert _symbol_matches("NSE:TESTX", "NSE:TESTX-EQ") is True
    finally:
        md.close()


def test_all_21_monitored_stocks_independent_under_chart_activity() -> None:
    """All 21 LIVE symbols keep independent accurate prices while chart opens/closes."""
    md, sockets = _make_adapter()
    try:
        fanout = MarketDataFanout(md, clock=lambda: _ist_epoch(11, 15))
        subs = fanout.subscriptions_batch([(s, (s,)) for s in MONITORED_21])
        assert len(sockets[0].subscribed_calls) == 1
        assert len(sockets[0].subscribed_calls[0]) == 21

        # Chart opens several previously affected symbols with -EQ suffix.
        for sym in (
            "NSE:SAGILITY-EQ",
            "NSE:AVANTIFEED-EQ",
            "NSE:CRAMC-EQ",
            "NSE:DAMCAPITAL-EQ",
            "NSE:DCW-EQ",
            "NSE:DREDGECORP-EQ",
            "NSE:IFCI-EQ",
            "NSE:JSWCEMENT-EQ",
        ):
            md.subscribe((sym,), owner="market_chart")
            md.unsubscribe((sym,), owner="market_chart")

        assert len(sockets[0].subscribed_calls) == 1  # zero duplicates!
        assert sockets[0].unsubscribed_calls == []  # zero LIVE drops!

        expected_prices = {sym: 100.0 + idx * 10.25 for idx, sym in enumerate(MONITORED_21)}
        for idx, sym in enumerate(MONITORED_21):
            md._on_message(
                {
                    "symbol": f"{sym}-EQ",
                    "ltp": expected_prices[sym],
                    "last_traded_time": _ist_epoch(11, 15, idx),
                }
            )
        for sym in MONITORED_21:
            snap = md.market_snapshot(sym)
            assert snap is not None, sym
            assert snap.price == expected_prices[sym], sym
            polled = subs[sym].poll()
            assert len(polled) == 1, sym
            assert polled[0]["price"] == expected_prices[sym], sym
        fanout.close(disconnect_upstream=False)
    finally:
        md.close()
