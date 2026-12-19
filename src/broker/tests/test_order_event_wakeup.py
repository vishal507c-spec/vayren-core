"""Order-WS events wake the single execution owner immediately.

The WS callback must stay cheap: it only invokes the registered wakeup,
never executes trading work on the socket thread. A failing wakeup must
never break the WS thread.
"""

from __future__ import annotations

from broker.providers.fyers.session_adapter import FyersSessionAdapter


def _adapter() -> FyersSessionAdapter:
    return FyersSessionAdapter(app_id="A", access_token="T", enable_order_ws=False)


def test_trade_event_invokes_wakeup() -> None:
    adapter = _adapter()
    hits: list[int] = []
    adapter.set_order_event_callback(lambda: hits.append(1))
    adapter._on_ws_trades(  # noqa: SLF001 - direct callback unit test
        {
            "orderNumber": "B1",
            "orderTag": "tag1",
            "tradeNumber": "T1",
            "symbol": "NSE:KEC-EQ",
            "transactionType": "SELL",
            "tradedQty": 5,
            "tradePrice": 121.4,
        }
    )
    assert hits == [1], "one order event -> exactly one wakeup"
    adapter._on_ws_orders({"s": "ok"})  # no parsed events -> no extra wakeup
    assert hits == [1]


def test_failing_wakeup_never_breaks_ws_thread() -> None:
    adapter = _adapter()

    def _boom() -> None:
        raise RuntimeError("wakeup failure")

    adapter.set_order_event_callback(_boom)
    adapter._on_ws_trades(  # noqa: SLF001 - must not raise
        {
            "orderNumber": "B2",
            "orderTag": "tag2",
            "tradeNumber": "T2",
            "symbol": "NSE:KEC-EQ",
            "transactionType": "SELL",
            "tradedQty": 1,
            "tradePrice": 100.0,
        }
    )


def test_no_callback_is_safe() -> None:
    adapter = _adapter()
    adapter.set_order_event_callback(None)
    adapter._on_ws_trades({"order_id": "B3", "symbol": "NSE:KEC-EQ"})  # noqa: SLF001
