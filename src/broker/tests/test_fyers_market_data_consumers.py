"""FYERS market-data adapter: per-consumer cursors over one WebSocket.

The adapter used to expose a single ``queue.Queue`` drained by whichever
session polled first. These tests pin the replacement contract: every
registered consumer sees every retained arrival exactly once, in arrival
order, regardless of who polls first, and overflow is counted.
"""

from __future__ import annotations

from broker.providers.fyers.live_market_data import FyersLiveMarketData


def _tick(symbol: str, price: float, second: int = 0) -> dict[str, object]:
    return {
        "symbol": f"NSE:{symbol}-EQ",
        "ltp": price,
        "last_traded_time": 1_700_000_000 + second,
    }


def test_22_consumers_each_see_every_quote_once_in_any_order() -> None:
    md = FyersLiveMarketData(app_id="APP123", access_token="TOKEN456")
    symbols = tuple(f"SYM{index:02d}" for index in range(22))
    for symbol in symbols:
        md.register_consumer(symbol)
    for index, symbol in enumerate(symbols):
        md._on_message(_tick(symbol, 100.0 + index, index))

    for symbol in reversed(symbols):
        received = md.poll(symbol)
        assert len(received) == 22, "one consumer must never drain another's events"
        assert [quote["symbol"] for quote in received] == [f"NSE:{item}-EQ" for item in symbols]
        assert md.poll(symbol) == (), "each consumer's cursor advances independently"
    md.close()


def test_polling_without_registration_preserves_legacy_single_consumer_shape() -> None:
    md = FyersLiveMarketData(app_id="APP123", access_token="TOKEN456")
    md._on_message(_tick("SBIN", 800.0, 1))
    md._on_message(_tick("INFY", 1500.0, 2))
    assert [quote["symbol"] for quote in md.poll()] == ["NSE:SBIN-EQ", "NSE:INFY-EQ"]
    assert md.poll() == ()
    md.close()


def test_bounded_history_reports_overflow_and_consumer_lag() -> None:
    md = FyersLiveMarketData(app_id="APP123", access_token="TOKEN456", max_queue_size=2)
    md.register_consumer("slow")
    md._on_message(_tick("A", 1.0, 1))
    md._on_message(_tick("B", 2.0, 2))
    md._on_message(_tick("C", 3.0, 3))

    assert md.overflow_dropped == 1
    assert md.buffered_quotes == 2
    received = md.poll("slow")
    assert len(received) == 2  # only the retained tail is deliverable
    stats = md.consumer_stats()["slow"]
    assert stats["delivered"] == 2
    assert stats["dropped"] >= 1
    md.unregister_consumer("slow")
    assert "slow" not in md.consumer_stats()
    md.close()


def test_active_consumer_never_counts_false_overflow() -> None:
    """A polled buffer must prune consumed history, not count every tick as loss."""
    md = FyersLiveMarketData(app_id="APP123", access_token="TOKEN456", max_queue_size=3)
    md.register_consumer("pump")
    for index in range(3):
        md._on_message(_tick("A", 100.0 + index, index + 1))
    assert md.overflow_dropped == 0
    assert len(md.poll("pump")) == 3
    assert md.buffered_quotes == 0

    for index in range(10):
        md._on_message(_tick("A", 200.0 + index, index + 10))
        assert len(md.poll("pump")) == 1
    assert md.overflow_dropped == 0
    assert md.buffered_quotes == 0
    assert md.consumer_stats()["pump"]["delivered"] == 13
    assert md.consumer_stats()["pump"]["dropped"] == 0
    md.close()


def test_idle_consumer_never_counts_as_global_overflow() -> None:
    """Dec-17 regression: an idle registered consumer (e.g. chart consumer
    while the user is on the LIVE tab) must not pin the shared history
    prune floor and manufacture global overflow drops. Its gap is counted
    per-consumer on its next poll instead."""
    import time

    md = FyersLiveMarketData(app_id="APP123", access_token="TOKEN456", max_queue_size=5)
    md.register_consumer("slow")
    md.register_consumer("fast")
    # Simulate the slow consumer going idle long ago.
    md._consumer_last_poll["slow"] = time.monotonic() - 3600.0
    for index in range(50):
        md._on_message(_tick("A", 100.0 + index, index + 1))
        assert len(md.poll("fast")) == 1
    assert md.overflow_dropped == 0, "active pipeline must never see false overflow"
    assert md.buffered_quotes == 0
    stats = md.consumer_stats()
    assert stats["fast"]["delivered"] == 50
    assert stats["slow"]["idle_excluded"] == 1
    # Slow consumer resumes: its own gap is accounted honestly per-consumer.
    received = md.poll("slow")
    assert received == ()
    assert md.consumer_stats()["slow"]["dropped"] >= 45
    md.close()


def test_100k_ticks_with_idle_consumer_no_false_overflow() -> None:
    """Full-session stress: 100k ticks, one idle chart consumer, one active
    trading consumer. Global overflow must stay 0; the idle consumer's gap
    is accounted on ITS OWN dropped counter when it resumes."""
    import time

    md = FyersLiveMarketData(app_id="APP123", access_token="TOKEN456", max_queue_size=1000)
    md.register_consumer("chart")
    md.register_consumer("trading")
    md._consumer_last_poll["chart"] = time.monotonic() - 3600.0
    total = 0
    for index in range(100_000):
        md._on_message(_tick("A", 100.0 + (index % 50), index + 1))
        if index % 250 == 249:
            total += len(md.poll("trading"))
    total += len(md.poll("trading"))
    assert total == 100_000
    assert md.overflow_dropped == 0
    assert md.consumer_stats()["trading"]["delivered"] == 100_000
    assert md.consumer_stats()["trading"]["dropped"] == 0
    md.poll("chart")
    assert md.consumer_stats()["chart"]["dropped"] >= 99_000
    md.close()


def test_close_is_safe_and_clears_cursors() -> None:
    md = FyersLiveMarketData(app_id="APP123", access_token="TOKEN456")
    md.register_consumer("A")
    md._on_message(_tick("A", 1.0))
    md.close()
    assert md.poll("A") == ()
    assert md.consumer_stats() == {}
    assert md.buffered_quotes == 0
