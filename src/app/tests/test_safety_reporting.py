"""Safety-reporting regressions: stale quotes and hardcoded arming state.

Two defects this file pins:

1. A candle close from the local `<SYMBOL>.db` store was stamped with the
   CURRENT time, so a previous-session close rendered as a live tick. The
   store's own ``candle_time`` is the only honest label.
2. ``broker_session.live_armed`` / ``strategy_running`` were hardcoded
   literals, so an armed, running LIVE session rendered as disarmed with
   zero uptime.

No test here starts a session, arms consent, or touches a broker.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from app.services.broker_manager import BrokerManager
from app.services.market_data_service import MarketDataService
from remote.snapshot import build_snapshot

IST = timezone(timedelta(hours=5, minutes=30))


def _write_store(tmp_path: Path, symbol: str, stamps: list[str], closes: list[float]) -> Path:
    db = tmp_path / f"{symbol}.db"
    con = sqlite3.connect(db)
    con.execute(
        "CREATE TABLE ohlcv (candle_time TEXT PRIMARY KEY, open REAL, "
        "high REAL, low REAL, close REAL, volume INTEGER)"
    )
    con.executemany(
        "INSERT INTO ohlcv VALUES (?,?,?,?,?,?)",
        [(s, c, c, c, c, 1) for s, c in zip(stamps, closes, strict=True)],
    )
    con.commit()
    con.close()
    return db


# ── Quote carries its source stamp ──────────────────────────────────────


def test_quote_reports_the_store_candle_stamp_not_now(tmp_path: Path) -> None:
    """The price's own candle_time must survive into the Quote."""
    stamp = "2026-10-13 15:15:00"
    _write_store(tmp_path, "KAYNES", [stamp, "2026-10-13 14:45:00"], [3290.0, 3289.0])

    quote = MarketDataService(tmp_path).get_quotes(["KAYNES"])[0]

    assert quote.price == 3290.0
    assert quote.as_of == stamp
    # The bug stamped the CURRENT clock; the stamp must be the old candle.
    assert quote.as_of != datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def test_quote_without_a_store_reports_no_price_and_no_stamp(tmp_path: Path) -> None:
    quote = MarketDataService(tmp_path).get_quotes(["NOSUCH"])[0]
    assert quote.price is None
    assert quote.as_of == ""


def test_quote_change_pct_is_between_the_two_store_closes(tmp_path: Path) -> None:
    _write_store(tmp_path, "AAA", ["2026-10-13 15:15:00", "2026-10-13 14:45:00"], [110.0, 100.0])
    quote = MarketDataService(tmp_path).get_quotes(["AAA"])[0]
    assert quote.change_pct == pytest.approx(10.0)


# ── A stale candle must never look like a live tick ─────────────────────


def _live_snapshot(live: dict[str, Any]) -> dict[str, Any]:
    """`build_snapshot` returns the section map directly (no wrapper key)."""
    return build_snapshot(live)


def test_market_data_never_claims_a_fresh_tick_stamp(tmp_path: Path) -> None:
    """`last_tick_time` must not be the wall clock and age must not be a constant."""
    from app.services.live_trading_service import LiveTradingService

    data_dir = tmp_path / "data"
    strat_dir = tmp_path / "strategies"
    data_dir.mkdir()
    strat_dir.mkdir()
    service = LiveTradingService(data_dir=data_dir, strategy_dir=strat_dir)

    md = service.snapshot()["market_data"]

    # No tick timestamp is observable in this layer, so it stays empty.
    assert md["last_tick_time"] == ""
    # The old code reported a hardcoded 0.4 s freshness that never happened.
    assert md["freshness_age_s"] is None
    assert md["price_source"] == "candle_store"


def _market_data_gate(
    tmp_path: Path,
    reason_rows: list[dict[str, Any]],
    feed: str,
    *,
    mode: str = "BACKTEST",
    view: dict[str, Any] | None = None,
    snap_extra: dict[str, Any] | None = None,
):
    """Build the real gate row from a real service (no live session, no broker)."""
    from app.services.live_trading_service import LiveTradingService

    data_dir = tmp_path / "gate-data"
    strat_dir = tmp_path / "gate-strategies"
    data_dir.mkdir(exist_ok=True)
    strat_dir.mkdir(exist_ok=True)
    service = LiveTradingService(data_dir=data_dir, strategy_dir=strat_dir)
    service.configure(mode=mode)
    snap = {"feed": feed}
    if snap_extra:
        snap.update(snap_extra)
    return next(
        g
        for g in service._readiness_gates(snap, view or {}, reason_rows)
        if g["name"] == "Market Data Streaming"
    )


def test_market_data_gate_names_the_candle_store_not_live_delivery(
    tmp_path: Path,
) -> None:
    """'N available' must be attributed to the store, with the feed separate."""
    rows = [{"status": "AVAILABLE"}, {"status": "NOT FOUND"}]
    gate = _market_data_gate(tmp_path, rows, "live")

    assert gate["status"] == "NOT READY"
    # The store, not the venue, is what the counts describe.
    assert "candle store 1/2" in gate["reason"]
    assert "1 not found" in gate["reason"]
    # The live feed is reported on its own terms and never as tick delivery.
    assert "venue feed connected" in gate["reason"]
    assert "no tick stamp observed" in gate["reason"]


def test_market_data_gate_says_no_live_feed_when_there_is_none(tmp_path: Path) -> None:
    gate = _market_data_gate(tmp_path, [{"status": "AVAILABLE"}], "none")
    assert gate["status"] == "READY"
    assert "candle store 1/1" in gate["reason"]
    assert "no live feed" in gate["reason"]
    # The row itself names the engine state that means no subscription.
    assert "(session STOPPED)" in gate["reason"]


def test_market_data_gate_live_mode_rejects_stored_candles_alone(tmp_path: Path) -> None:
    """Stored candles alone can NEVER satisfy live streaming readiness in LIVE mode."""
    gate = _market_data_gate(tmp_path, [{"status": "AVAILABLE"}], "none", mode="LIVE")
    assert gate["status"] == "NOT READY"
    assert "candle store 1/1" in gate["reason"]
    assert "no live feed" in gate["reason"]


def test_market_data_gate_live_mode_rejects_degraded_market_ws(tmp_path: Path) -> None:
    """A degraded or stale market WS leg must not paint green in LIVE mode."""
    view = {"checks": {"market_data": "FAILED: stale — no market data for 120s"}}
    gate = _market_data_gate(tmp_path, [{"status": "AVAILABLE"}], "live", mode="LIVE", view=view)
    assert gate["status"] == "NOT READY"
    assert "FAILED: stale" in gate["reason"]


def test_market_data_gate_live_mode_ready_when_feed_and_store_healthy(tmp_path: Path) -> None:
    """LIVE streaming is READY only when every symbol has a FRESH live tick."""
    view = {"checks": {"market_data": "READY"}}
    snap_extra = {"market_data": {"delivery": [{"transport": {"healthy": True, "reason": "ok"}}]}}
    gate = _market_data_gate(
        tmp_path,
        [{"status": "AVAILABLE", "price_source": "live_feed"}],
        "live",
        mode="LIVE",
        view=view,
        snap_extra=snap_extra,
    )
    assert gate["status"] == "READY"


def test_market_data_gate_live_mode_rejects_store_quotes_without_live_ticks(
    tmp_path: Path,
) -> None:
    """A live socket plus stored candles is still NOT live tick delivery."""
    view = {"checks": {"market_data": "READY"}}
    snap_extra = {"market_data": {"delivery": [{"transport": {"healthy": True, "reason": "ok"}}]}}
    # Pin an OPEN market: this case is about stored candles masquerading as
    # live delivery while trading is possible. On a closed market the same
    # facts are the expected WAITING_FOR_MARKET pipeline state instead.
    with patch(
        "broker.providers.fyers.live_market_data.is_nse_market_open",
        return_value=True,
    ):
        gate = _market_data_gate(
            tmp_path,
            [{"status": "AVAILABLE", "price_source": "candle_store"}],
            "live",
            mode="LIVE",
            view=view,
            snap_extra=snap_extra,
        )
    assert gate["status"] == "NOT READY"
    assert "venue feed connected" in gate["reason"]
    assert "no tick stamp observed" in gate["reason"]


def test_arming_gate_reports_correct_wording_and_consent_states(tmp_path: Path) -> None:
    """Arming gate guides operator to START dialog instead of obsolete ARM button."""
    from app.services.live_trading_service import LiveTradingService

    data_dir = tmp_path / "arming-data"
    strat_dir = tmp_path / "arming-strategies"
    data_dir.mkdir(exist_ok=True)
    strat_dir.mkdir(exist_ok=True)
    service = LiveTradingService(data_dir=data_dir, strategy_dir=strat_dir)
    service.configure(mode="LIVE")

    def get_arming_gate() -> dict[str, Any]:
        return next(g for g in service._readiness_gates({}, {}, []) if g["name"] == "Arming")

    # 1. Stopped, unconfirmed: NOT READY, explains confirmation needed on START
    gate = get_arming_gate()
    assert gate["status"] == "NOT READY"
    assert "confirm in START dialog" in gate["reason"]
    assert "arm before START" not in gate["reason"]

    # 2. Confirmed via modal: READY, states consent confirmed
    service.confirm_live_execution()
    gate = get_arming_gate()
    assert gate["status"] == "READY"
    assert "operator consent confirmed" in gate["reason"]

    # 3. Running: READY, states running
    service._status = "RUNNING"
    gate = get_arming_gate()
    assert gate["status"] == "READY"
    assert "sessions armed and running" in gate["reason"]


# ── Worker timing comes from the nested session_timing ───────────────────


def test_worker_reads_started_at_and_uptime_from_session_timing() -> None:
    """Regression: read from the top level, these were always blank/zero."""
    live = {
        "session_status": "RUNNING",
        "session_timing": {
            "status": "RUNNING",
            "started_at": "2026-10-14T09:23:48+05:30",
            "stopped_at": "",
            "elapsed_seconds": 742,
        },
    }
    worker = _live_snapshot(live)["worker"]

    assert worker["status"] == "RUNNING"
    assert worker["running"] is True
    assert worker["started_at"] == "2026-10-14T09:23:48+05:30"
    assert worker["uptime_seconds"] == 742


def test_worker_timing_is_zero_when_session_timing_is_absent() -> None:
    worker = _live_snapshot({"session_status": "STOPPED"})["worker"]
    assert worker["running"] is False
    assert worker["started_at"] == ""
    assert worker["uptime_seconds"] == 0


def test_worker_uptime_survives_a_shape_that_looks_like_the_old_bug() -> None:
    """Top-level duplicates must not win over the nested authority."""
    live = {
        "session_status": "RUNNING",
        "started_at": "",  # the unreachable top-level key
        "elapsed_seconds": 0,
        "session_timing": {"started_at": "2026-10-14T09:23:48+05:30", "elapsed_seconds": 742},
    }
    worker = _live_snapshot(live)["worker"]
    assert worker["started_at"] == "2026-10-14T09:23:48+05:30"
    assert worker["uptime_seconds"] == 742


# ── Consent and arming are read, never invented ─────────────────────────


def test_runtime_state_reads_consent_and_session_status() -> None:
    from app.services.live_trading_service import LiveTradingService

    service = LiveTradingService.__new__(LiveTradingService)
    service._confirmed_live_at = "2026-10-14T09:23:00+05:30"
    service._status = "RUNNING"

    facts = LiveTradingService._runtime_state(service)

    assert facts["live_armed"] is True
    assert facts["strategy_running"] is True
    assert facts["consent_confirmed_at"] == "2026-10-14T09:23:00+05:30"


def test_runtime_state_without_consent_never_fabricates_arming() -> None:
    from app.services.live_trading_service import LiveTradingService

    service = LiveTradingService.__new__(LiveTradingService)
    service._confirmed_live_at = ""
    service._status = "RUNNING"

    facts = LiveTradingService._runtime_state(service)

    # Running is real; arming without consent must stay False.
    assert facts["strategy_running"] is True
    assert facts["live_armed"] is False
    assert facts["consent_confirmed_at"] == ""


def test_runtime_state_reads_a_registered_provider() -> None:
    """Regression: these two fields were hardcoded False regardless of reality."""
    from app.services.broker_manager import BrokerManager

    manager = BrokerManager.__new__(BrokerManager)
    provider = {"live_armed": True, "strategy_running": True, "session_status": "RUNNING"}
    manager._runtime_provider = lambda: provider

    facts = manager._runtime_state()

    assert facts["live_armed"] is True
    assert facts["strategy_running"] is True
    assert facts["session_status"] == "RUNNING"


def test_runtime_state_defaults_to_false_without_a_provider() -> None:
    from app.services.broker_manager import BrokerManager

    manager = BrokerManager.__new__(BrokerManager)
    manager._runtime_provider = None
    assert manager._runtime_state() == {}


def test_runtime_state_swallows_provider_failures() -> None:
    """A reporting provider must never break a status read."""
    from app.services.broker_manager import BrokerManager

    def boom() -> dict[str, Any]:
        raise RuntimeError("runtime service gone")

    manager = BrokerManager.__new__(BrokerManager)
    manager._runtime_provider = boom
    assert manager._runtime_state() == {}


def test_stale_candle_age_is_reported_not_hidden(tmp_path: Path) -> None:
    """A day-old close must surface its own stamp, not a fresh-looking row."""
    from data.candle_policy import is_excluded

    cursor = datetime.now() - timedelta(days=1)
    while is_excluded(cursor):
        cursor -= timedelta(days=1)
    old_dt = cursor
    cursor = old_dt - timedelta(days=1)
    while is_excluded(cursor):
        cursor -= timedelta(days=1)
    older_dt = cursor
    old = old_dt.strftime("%Y-%m-%d %H:%M:%S")
    older = older_dt.strftime("%Y-%m-%d %H:%M:%S")
    _write_store(tmp_path, "OLD", [older, old], [100.0, 101.0])

    quote = MarketDataService(tmp_path).get_quotes(["OLD"])[0]

    assert quote.price == 101.0
    # The stamp is a day back, so any consumer reading `as_of` sees that.
    assert quote.as_of == old


# ── Marks are per-run observations, never durable "live" facts ──────────


def _service_with_session(tmp_path: Path, symbol: str, provider: object):
    from app.services.live_trading_service import LiveTradingService

    service = LiveTradingService(data_dir=tmp_path)
    session = MagicMock()
    session._provider = provider
    session.ledger.position.return_value.flat = True
    service._sessions[symbol] = session
    return service


class _LocalTailProvider:
    """Provider shape of SqliteTailProvider: close price, no venue tick stamp."""

    def __init__(self, symbol: str, price: float) -> None:
        self.last_close = {symbol: price}


def test_local_tail_close_is_never_labelled_live(tmp_path: Path) -> None:
    """A stored candle close cannot become a live tick just by being polled."""
    symbol = "NSE:KAYNES"
    service = _service_with_session(tmp_path, symbol, _LocalTailProvider(symbol, 1250.0))

    quote = service._universe_quotes((symbol,))[0]

    assert quote["ltp"] == 1250.0
    assert quote["price_source"] == "candle_store"
    assert quote["stale"] is True
    assert quote["last_update"] == ""


def test_stop_clears_marks_so_a_dead_run_cannot_quote(tmp_path: Path) -> None:
    """STOP must retire every mark the stopped feed produced."""
    from app.services.live_trading_service import LiveTradingService

    service = LiveTradingService(data_dir=tmp_path)
    service.set_live_price("NSE:KAYNES", 1250.0, timestamp="2026-10-31T10:15:00+05:30")
    assert service._universe_quotes(("NSE:KAYNES",))[0]["price_source"] == "live_feed"

    service.stop()

    quote = service._universe_quotes(("NSE:KAYNES",))[0]
    assert quote["price_source"] == "none"
    assert quote["stale"] is True
    assert service._marks == {}
    assert service._feed_kind == "none"


def test_aged_live_mark_is_reported_stale_not_current(tmp_path: Path) -> None:
    """A mark whose ticks stopped arriving ages out instead of staying green."""
    import time as _time

    from app.services.live_trading_service import _LIVE_MARK_MAX_AGE_S, LiveTradingService

    service = LiveTradingService(data_dir=tmp_path)
    service.set_live_price("NSE:KAYNES", 1250.0, timestamp="2026-10-31T10:15:00+05:30")
    aged = _time.monotonic() - (_LIVE_MARK_MAX_AGE_S + 60.0)
    for key in service._mark_epochs:
        service._mark_epochs[key] = aged

    quote = service._universe_quotes(("NSE:KAYNES",))[0]

    assert quote["ltp"] == 1250.0
    assert quote["price_source"] == "live_feed_stale"
    assert quote["stale"] is True
    assert quote["price_age_s"] is not None and quote["price_age_s"] > _LIVE_MARK_MAX_AGE_S


def test_market_status_never_streams_from_store_quotes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """STOPPED means STOPPED; STREAMING requires fresh venue ticks."""
    from app.services.live_trading_service import LiveTradingService

    monkeypatch.setattr(
        "broker.providers.fyers.live_market_data.is_nse_market_open",
        lambda *args, **kwargs: True,  # noqa: ARG005
    )
    _write_store(tmp_path, "KAYNES", ["2026-10-30 15:15:00"], [3124.9])
    service = LiveTradingService(data_dir=tmp_path)
    service._config.symbols = ("NSE:KAYNES",)
    manager = MagicMock(spec=BrokerManager)
    manager.snapshot.return_value = {
        "active_broker": "fyers",
        "brokers": [
            {
                "id": "fyers",
                "status": "CONNECTED",
                "connected": True,
                "configured": True,
                "account_id": "XY12345",
                "funds": {"available": 500000.0, "total": 500000.0},
            }
        ],
    }
    service._broker_manager = manager

    # Connected broker + stored candle + stopped engine: never green.
    assert service.snapshot()["market_data"]["status"] == "STOPPED"

    # A live session with no venue tick yet waits; only a fresh mark streams.
    service._status = "RUNNING"
    service._feed_kind = "live"
    assert service.snapshot()["market_data"]["status"] == "WAITING"

    service.set_live_price("NSE:KAYNES", 3160.0)
    assert service.snapshot()["market_data"]["status"] == "STREAMING"


def test_naive_venue_stamp_freshness_uses_ist_not_host_clock(tmp_path: Path) -> None:
    """Naive FYERS stamps are IST; a UTC host must not age them by 5.5 hours."""
    from app.services.live_trading_service import LiveTradingService

    service = LiveTradingService(data_dir=tmp_path)
    service._config.symbols = ("NSE:KAYNES",)
    stamp = (datetime.now(IST) - timedelta(seconds=30)).strftime("%Y-%m-%d %H:%M:%S")
    service.set_live_price("NSE:KAYNES", 100.0, timestamp=stamp)

    freshness = service.snapshot()["market_data"]["freshness_age_s"]

    assert freshness is not None
    assert 0.0 <= freshness < 180.0
