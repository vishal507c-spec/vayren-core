"""Single-writer market state: writer authority, validity, ordering, bounds."""

from __future__ import annotations

import time

from broker.market_state import MarketStateStore


def test_single_writer_updates_and_reads() -> None:
    store = MarketStateStore(tick_size_for=lambda sym: 0.05 if sym == "KEC" else None)
    assert store.update("KEC", 121.60, exchange_ts=time.time(), last_trade_ts="t1") is True
    snap = store.snapshot("KEC")
    assert snap is not None
    assert snap.price == 121.60
    assert snap.tick_size == 0.05
    assert snap.valid is True
    assert store.stats["updates"] == 1


def test_invalid_prices_rejected_never_overwrite() -> None:
    store = MarketStateStore()
    store.update("KEC", 100.0, exchange_ts=time.time())
    for bad in (0.0, -5.0, float("nan"), float("inf")):
        assert store.update("KEC", bad) is False
    snap = store.snapshot("KEC")
    assert snap is not None and snap.price == 100.0
    assert store.stats["rejected_invalid"] == 4


def test_out_of_order_rejected_same_generation() -> None:
    store = MarketStateStore()
    store.set_feed(generation=1, healthy=True)
    store.update("KEC", 100.0, exchange_ts=1000.0)
    assert store.update("KEC", 99.0, exchange_ts=999.0) is False
    assert store.snapshot("KEC").price == 100.0  # type: ignore[union-attr]
    assert store.stats["rejected_out_of_order"] == 1


def test_generation_bump_accepts_post_reconnect_ticks() -> None:
    store = MarketStateStore()
    store.set_feed(generation=1, healthy=True)
    store.update("KEC", 100.0, exchange_ts=1000.0)
    store.set_feed(generation=2, healthy=True)
    # Post-reconnect tick with an older exchange stamp is accepted because
    # the generation changed (old watermark is not valid evidence anymore).
    assert store.update("KEC", 101.0, exchange_ts=900.0) is True
    assert store.snapshot("KEC").generation == 2  # type: ignore[union-attr]


def test_feed_health_visible_in_state() -> None:
    store = MarketStateStore()
    store.set_feed(generation=1, healthy=False)
    store.update("KEC", 100.0)
    assert store.snapshot("KEC").feed_healthy is False  # type: ignore[union-attr]
    store.set_feed(generation=1, healthy=True)
    store.update("KEC", 101.0)
    assert store.snapshot("KEC").feed_healthy is True  # type: ignore[union-attr]


def test_prune_is_bounded() -> None:
    store = MarketStateStore()
    for sym in ("A", "B", "C"):
        store.update(sym, 10.0)
    assert store.prune(("A", "C")) == 1
    assert store.snapshot("B") is None
    assert store.stats["symbols"] == 2


def test_snapshot_is_immutable() -> None:
    import dataclasses

    store = MarketStateStore()
    assert store.update("KEC", 100.0) is True
    snap = store.snapshot("KEC")
    assert snap is not None
    try:
        snap.price = 1.0  # type: ignore[misc]
        raise AssertionError("snapshot must be frozen")
    except dataclasses.FrozenInstanceError:
        pass


def test_face_is_the_single_writer() -> None:
    """The FYERS face updates the store from its ingest callback; consumers
    only read, and reconnect generations are reflected."""
    from broker.providers.fyers.live_market_data import FyersLiveMarketData

    face = FyersLiveMarketData(app_id="A", access_token="T", max_queue_size=1000)
    try:
        face.set_tick_size_source(lambda _sym: 0.01)
        face._on_connect()
        face._on_message(
            {
                "symbol": "NSE:KEC-EQ",
                "ltp": 121.60,
                "vol_traded_today": 100,
                "last_traded_time": 1_700_000_000,
            }
        )
        snap = face.market_snapshot("NSE:KEC-EQ")
        assert snap is not None
        assert snap.price == 121.60
        assert snap.tick_size == 0.01
        assert snap.feed_healthy is True
        # Out-of-order (older exchange stamp) is rejected by the store.
        face._on_message(
            {
                "symbol": "NSE:KEC-EQ",
                "ltp": 121.00,
                "vol_traded_today": 101,
                "last_traded_time": 1_699_999_000,
            }
        )
        assert face.market_snapshot("NSE:KEC-EQ").price == 121.60  # type: ignore[union-attr]
    finally:
        face.close()


def test_latest_price_lookup_is_fast() -> None:
    store = MarketStateStore()
    for i in range(1000):
        store.update(f"S{i}", 100.0 + i)
    t0 = time.perf_counter()
    for _ in range(10_000):
        store.snapshot("S500")
    per_lookup_ms = (time.perf_counter() - t0) / 10_000 * 1000
    assert per_lookup_ms < 0.01, f"lookup too slow: {per_lookup_ms:.5f} ms"
