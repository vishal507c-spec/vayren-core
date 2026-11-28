"""Per-symbol market-data evidence and bounded stale recovery.

The 27-Nov incident had all 22 symbols subscribed yet six never produced a
candle; no raw/decoded/fanout counters survived the stop. These tests prove
the new evidence is per-symbol and that recovery is symbol-scoped and bounded,
without replaying history or manufacturing a candle/signal.
"""

from __future__ import annotations

from typing import Any

from broker.market_data_fanout import MarketDataFanout
from broker.providers.fyers.live_market_data import FyersLiveMarketData


class _Upstream:
    def __init__(self) -> None:
        self.subscribed: list[tuple[str, ...]] = []

    def subscribe(self, symbols: tuple[str, ...]) -> dict[str, Any]:
        self.subscribed.append(symbols)
        return {"s": "ok", "code": 200}

    def poll(self) -> tuple[dict[str, Any], ...]:
        return ()

    def health(self) -> tuple[bool, str]:
        return True, "ok"

    def diagnostics(self) -> dict[str, Any]:
        return {"messages_received": 3}


def _tick(symbol: str, price: float = 100.0) -> dict[str, Any]:
    return {"symbol": symbol, "ltp": price, "last_traded_time": 1790000000}


def test_upstream_diagnostics_counts_are_per_symbol() -> None:
    md = FyersLiveMarketData(app_id="APP", access_token="TOKEN")
    md.subscribe(("NSE:WAAREERTL", "NSE:KAYNES", "NSE:DCW"))
    md._record_subscribe_result(
        {"s": "ok", "code": 200}, ["NSE:WAAREERTL", "NSE:KAYNES", "NSE:DCW"]
    )

    for _ in range(3):
        md._on_message(_tick("NSE:WAAREERTL-EQ"))
    for _ in range(2):
        md._on_message(_tick("NSE:KAYNES-EQ"))
    # No positive price -> decoded must stay behind raw for this symbol only.
    md._on_message({"symbol": "NSE:DCW-EQ", "ltp": 0})

    diag = md.diagnostics(now_epoch=1000.0)
    waaree = diag["symbols"]["NSE:WAAREERTL"]
    kaynes = diag["symbols"]["NSE:KAYNES"]
    assert waaree["raw_ticks"] == 3
    assert waaree["decoded_ticks"] == 3
    assert kaynes["raw_ticks"] == 2
    assert kaynes["decoded_ticks"] == 2
    assert diag["symbols"]["NSE:DCW"]["rejected_ticks"] == 1
    assert waaree["subscribe_result"].startswith("ok/200")
    assert diag["messages_received"] == 5


def test_fanout_per_symbol_stats_and_bounded_recovery() -> None:
    upstream = _Upstream()
    fanout = MarketDataFanout(upstream, clock=lambda: 1000.0)
    fanout.subscription("c1", ("NSE:WAAREERTL", "NSE:KAYNES"))
    # Initial consumer setup already issued one upstream subscribe; recovery
    # assertions below count only the NEW symbol-scoped requests.
    upstream.subscribed.clear()

    rows = fanout.per_symbol_stats()
    assert set(rows) == {"NSE:WAAREERTL", "NSE:KAYNES"}
    assert rows["NSE:WAAREERTL"]["delivered"] == 0

    stale = ("NSE:WAAREERTL",)
    assert fanout.resubscribe_stale(stale, now_epoch=1000.0) == ["NSE:WAAREERTL"]
    assert upstream.subscribed == [("NSE:WAAREERTL",)]
    # Cooldown blocks an immediate second request for the SAME symbol.
    assert fanout.resubscribe_stale(stale, now_epoch=1030.0) == []
    assert fanout.resubscribe_stale(stale, now_epoch=1100.0) == ["NSE:WAAREERTL"]
    assert fanout.resubscribe_stale(stale, now_epoch=1200.0) == ["NSE:WAAREERTL"]
    # Hard cap: no fourth attempt even after the cooldown.
    assert fanout.resubscribe_stale(stale, now_epoch=1300.0) == []
    assert len(upstream.subscribed) == 3
    assert fanout.upstream_diagnostics() == {"messages_received": 3}


def test_fanout_delivery_count_is_attributed_to_the_matching_symbol() -> None:
    upstream = _Upstream()
    upstream.poll = lambda: (  # type: ignore[method-assign]
        {"symbol": "NSE:WAAREERTL-EQ", "price": 100.0, "timestamp": "2026-11-27T09:15:00+05:30"},
        {"symbol": "NSE:KAYNES-EQ", "price": 200.0, "timestamp": "2026-11-27T09:15:00+05:30"},
    )
    fanout = MarketDataFanout(upstream, clock=lambda: 1000.0)
    fanout.subscription("c1", ("NSE:WAAREERTL", "NSE:KAYNES"))
    fanout.poll("c1")

    rows = fanout.per_symbol_stats()
    assert rows["NSE:WAAREERTL"]["delivered"] == 1
    assert rows["NSE:KAYNES"]["delivered"] == 1
