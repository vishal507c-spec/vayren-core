"""Live UI strategy sync + watchlist, independent of the Strategy Lab universe.

The Lab owns the shared research Universe; LIVE owns its persisted deployment
subscription. These tests prove LIVE keeps its own watchlist behavior and that
a Lab save never silently rewrites a deployment subscription.

Order safety: selecting a strategy NEVER auto-starts sessions or submits orders.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

import pytest  # noqa: E402

import app.headless as headless  # noqa: E402
from app.services.lab_universe_service import (  # noqa: E402
    SAVE_SAVED,
    LabUniverseService,
)
from app.services.live_trading_service import LiveTradingService  # noqa: E402
from strategy.instrument_master import MIN_PLAUSIBLE_EQUITIES, refresh_catalog  # noqa: E402
from strategy.instrument_registry import reset_instrument_registry  # noqa: E402
from strategy.registry import get_strategy_registry, reset_strategy_registry  # noqa: E402
from strategy.universe_store import StrategyUniverseStore  # noqa: E402


def _deploy(dirs: tuple[str, str], strategy: str, symbols: list[str]) -> None:
    """Persist a LIVE deployment subscription (its own store, not the Lab's)."""
    StrategyUniverseStore(Path(dirs[0]) / "live" / "strategy_universes.json").save(
        strategy,
        [
            symbol if symbol.upper().startswith("NSE:") else f"NSE:{symbol.upper()}"
            for symbol in symbols
        ],
    )


@pytest.fixture(autouse=True)
def _isolated_environment():
    reset_instrument_registry()
    reset_strategy_registry()
    yield
    reset_instrument_registry()
    reset_strategy_registry()


def _master_payload() -> str:
    header = (
        "instrument_token,exchange_token,tradingsymbol,name,last_price,expiry,strike,"
        "tick_size,lot_size,instrument_type,segment,exchange"
    )
    filler = [
        f"{i},{i},EQ{i:05d},COMPANY {i},0,,0,0.05,1,EQ,NSE,NSE"
        for i in range(MIN_PLAUSIBLE_EQUITIES + 5)
    ]
    named = [
        "1001,1001,RELIANCE,RELIANCE INDUSTRIES,2450.50,,0,0.05,1,EQ,NSE,NSE",
        "1002,1002,TCS,TATA CONSULTANCY,3500.00,,0,0.05,1,EQ,NSE,NSE",
        "1003,1003,INFY,INFOSYS,1450.25,,0,0.05,1,EQ,NSE,NSE",
        "1004,1004,SBIN,STATE BANK OF INDIA,600.10,,0,0.05,1,EQ,NSE,NSE",
        "1005,1005,HDFCBANK,HDFC BANK,1650.00,,0,0.05,1,EQ,NSE,NSE",
    ]
    return "\n".join([header, *filler, *named]) + "\n"


@pytest.fixture()
def dirs(tmp_path: Path) -> tuple[str, str]:
    strategy_dir = tmp_path / "strategies"
    strategy_dir.mkdir(parents=True, exist_ok=True)
    return str(tmp_path), str(strategy_dir)


@pytest.fixture()
def lab(dirs: tuple[str, str]) -> LabUniverseService:
    svc = LabUniverseService(dirs[0])
    refresh_catalog(svc._catalog_path, fetch=_master_payload)
    return svc


def test_1_central_strategy_selection_canonical_ids(dirs: tuple[str, str]) -> None:
    """Strategy selector lists display names from central registry and Strategy Lab library."""
    reg = get_strategy_registry()
    live = LiveTradingService(dirs[0], dirs[1])

    available = live.available_strategies()
    assert len(available) > 0
    # Display names from the central registry, matching Strategy Lab
    assert "OBR C1C4" in available
    assert "EMA Crossover" not in available
    assert "SMA Crossover" not in available
    assert "RSI Strategy" not in available
    for strat_name in available:
        assert reg.contains(strat_name) or strat_name == "OBR"


def test_2_strategy_lab_save_is_research_only_and_never_rewrites_live(
    dirs: tuple[str, str], lab: LabUniverseService
) -> None:
    """A Lab save updates the shared research selection, not the LIVE watchlist."""
    for symbol in ("RELIANCE", "TCS"):
        (Path(dirs[0]) / f"{symbol}.db").touch()
    lab.shared_universe()
    res = lab.save("obr-c1c4", ["RELIANCE", "TCS"])
    assert res["state"] == SAVE_SAVED
    assert lab.shared_snapshot()["selected"] == ["NSE:RELIANCE", "NSE:TCS"]

    live = LiveTradingService(dirs[0], dirs[1])
    live.configure(strategy_name="obr-c1c4")

    # No deployment subscription exists, so LIVE shows nothing: a research
    # selection is not a deployment order.
    assert live.config.symbols == ()
    assert live.available_symbols() == ()
    assert live.status == "STOPPED"
    assert not live.armed


def test_3_switching_between_strategies_clears_and_restores(dirs: tuple[str, str]) -> None:
    """Switching strategies replaces universe, clears stale symbols, and restores on switchback."""
    _deploy(dirs, "obr-c1c4", ["RELIANCE", "TCS"])
    _deploy(dirs, "sma-crossover", ["INFY", "SBIN", "HDFCBANK"])

    live = LiveTradingService(dirs[0], dirs[1])

    # Select strategy 1
    live.configure(strategy_name="obr-c1c4")
    assert live.config.symbols == ("NSE:RELIANCE", "NSE:TCS")
    snap1 = live.snapshot()
    quotes1_syms = [q["symbol"] for q in snap1["quotes"]]
    assert quotes1_syms == ["NSE:RELIANCE", "NSE:TCS"]

    # Switch to strategy 2
    live.configure(strategy_name="sma-crossover")
    assert live.config.symbols == ("NSE:INFY", "NSE:SBIN", "NSE:HDFCBANK")
    snap2 = live.snapshot()
    quotes2_syms = [q["symbol"] for q in snap2["quotes"]]
    assert quotes2_syms == ["NSE:INFY", "NSE:SBIN", "NSE:HDFCBANK"]
    # Zero symbols from strategy 1 leaked into strategy 2
    assert "NSE:RELIANCE" not in quotes2_syms
    assert "NSE:TCS" not in quotes2_syms

    # Switch back to strategy 1 -> universe restored
    live.configure(strategy_name="obr-c1c4")
    assert live.config.symbols == ("NSE:RELIANCE", "NSE:TCS")
    snap3 = live.snapshot()
    quotes3_syms = [q["symbol"] for q in snap3["quotes"]]
    assert quotes3_syms == ["NSE:RELIANCE", "NSE:TCS"]


def test_4_empty_universe_strategy_clears_watchlist(dirs: tuple[str, str]) -> None:
    """Selecting a strategy with no saved universe results in an empty watchlist."""
    _deploy(dirs, "obr-c1c4", ["RELIANCE"])

    live = LiveTradingService(dirs[0], dirs[1])
    live.configure(strategy_name="obr-c1c4")
    assert len(live.config.symbols) == 1

    # Switch to sma-crossover (which has no saved universe)
    live.configure(strategy_name="sma-crossover")
    assert live.config.symbols == ()
    assert live.available_symbols() == ()

    snap = live.snapshot()
    assert snap["available_symbols"] == ()
    assert snap["quotes"] == []


def test_5_order_safety_selection_never_starts_or_submits(dirs: tuple[str, str]) -> None:
    """Selecting or switching a strategy NEVER starts live trading or submits orders."""
    _deploy(dirs, "obr-c1c4", ["RELIANCE", "TCS"])
    live = LiveTradingService(dirs[0], dirs[1])

    # Initial state
    assert live.status == "STOPPED"
    assert not live.armed

    # Configure strategy
    live.configure(strategy_name="obr-c1c4")
    assert live.status == "STOPPED"
    assert not live.armed

    snap = live.snapshot()
    assert snap["session_status"] == "STOPPED"
    assert snap["active_positions"] == 0
    assert snap["open_orders"] == 0
    assert snap["positions"] == []
    assert snap["orders"] == []
    assert snap["fills"] == []


def test_6_live_action_refresh_syncs_latest_saved_universe(dirs: tuple[str, str]) -> None:
    """Live action 'refresh' re-reads the selected strategy's universe from disk."""
    _deploy(dirs, "obr-c1c4", ["RELIANCE"])

    # Configure strategy in Live via host action
    snap1 = headless._live_action(
        dirs[0],
        dirs[1],
        {"action": "setup", "strategy_name": "obr-c1c4", "symbols": []},
    )
    assert snap1["available_symbols"] == ("NSE:RELIANCE",)
    assert snap1["selected_symbols"] == ("NSE:RELIANCE",)

    # Strategy Lab saves updated universe with more stocks
    _deploy(dirs, "obr-c1c4", ["RELIANCE", "TCS", "INFY"])

    # Dispatch 'refresh' live action (triggered by refresh button)
    snap2 = headless._live_action(dirs[0], dirs[1], {"action": "refresh"})
    assert snap2["available_symbols"] == ("NSE:RELIANCE", "NSE:TCS", "NSE:INFY")
    assert snap2["selected_symbols"] == ("NSE:RELIANCE", "NSE:TCS", "NSE:INFY")
    assert snap2["action_note"] == "stocks refreshed from Strategy Lab"


def test_7_live_strategy_switch_isolates_universes_via_live_action(dirs: tuple[str, str]) -> None:
    """Switching strategies via live action strictly isolates universes with no leak."""
    _deploy(dirs, "obr-c1c4", ["RELIANCE", "TCS"])
    _deploy(dirs, "sma-crossover", ["INFY"])

    # Select strategy A
    snap_a = headless._live_action(
        dirs[0],
        dirs[1],
        {"action": "setup", "strategy_name": "obr-c1c4", "symbols": []},
    )
    assert snap_a["strategy"]["id"] == "obr-c1c4"
    assert snap_a["available_symbols"] == ("NSE:RELIANCE", "NSE:TCS")
    assert snap_a["selected_symbols"] == ("NSE:RELIANCE", "NSE:TCS")

    # Switch to strategy B
    snap_b = headless._live_action(
        dirs[0],
        dirs[1],
        {"action": "setup", "strategy_name": "sma-crossover", "symbols": []},
    )
    assert snap_b["strategy"]["id"] == "sma-crossover"
    assert snap_b["available_symbols"] == ("NSE:INFY",)
    assert snap_b["selected_symbols"] == ("NSE:INFY",)

    # Switch to strategy with no saved stocks
    snap_c = headless._live_action(
        dirs[0],
        dirs[1],
        {"action": "setup", "strategy_name": "ema-crossover", "symbols": []},
    )
    assert snap_c["strategy"]["id"] == "ema-crossover"
    assert snap_c["available_symbols"] == ()
    assert snap_c["selected_symbols"] == ()

    # Switch back to strategy A
    snap_a_restored = headless._live_action(
        dirs[0],
        dirs[1],
        {"action": "setup", "strategy_name": "obr-c1c4", "symbols": []},
    )
    assert snap_a_restored["strategy"]["id"] == "obr-c1c4"
    assert snap_a_restored["available_symbols"] == ("NSE:RELIANCE", "NSE:TCS")
    assert snap_a_restored["selected_symbols"] == ("NSE:RELIANCE", "NSE:TCS")


def test_8_watchlist_selection_subset_preserves_saved_universe(dirs: tuple[str, str]) -> None:
    """Watchlist subset selection updates selected_symbols without altering saved universe."""
    _deploy(dirs, "obr-c1c4", ["RELIANCE", "TCS", "INFY"])

    live = LiveTradingService(dirs[0], dirs[1])
    live.configure(strategy_name="obr-c1c4")

    # Initial selection defaults to all 3 saved symbols
    assert live.available_symbols() == ("NSE:RELIANCE", "NSE:TCS", "NSE:INFY")
    assert live.config.symbols == ("NSE:RELIANCE", "NSE:TCS", "NSE:INFY")

    # Operator unchecks INFY, selecting only RELIANCE and TCS
    live.configure(strategy_name="obr-c1c4", symbols=("NSE:RELIANCE", "NSE:TCS"))
    assert live.config.symbols == ("NSE:RELIANCE", "NSE:TCS")
    assert live.available_symbols() == ("NSE:RELIANCE", "NSE:TCS", "NSE:INFY")

    # Snapshot preserves available vs selected distinction and does NOT clobber on repeated ticks
    snap = live.snapshot()
    assert snap["available_symbols"] == ("NSE:RELIANCE", "NSE:TCS", "NSE:INFY")
    assert snap["selected_symbols"] == ("NSE:RELIANCE", "NSE:TCS")

    snap2 = live.snapshot()
    assert snap2["available_symbols"] == ("NSE:RELIANCE", "NSE:TCS", "NSE:INFY")
    assert snap2["selected_symbols"] == ("NSE:RELIANCE", "NSE:TCS")

    # Host action setup also preserves distinction
    snap3 = headless._live_action(
        dirs[0],
        dirs[1],
        {"action": "setup", "strategy_name": "obr-c1c4", "symbols": ["NSE:RELIANCE"]},
    )
    assert snap3["available_symbols"] == ("NSE:RELIANCE", "NSE:TCS", "NSE:INFY")
    assert snap3["selected_symbols"] == ("NSE:RELIANCE",)


def test_9_restore_config_auto_seeds_missing_universe_store(dirs: tuple[str, str]) -> None:
    """When strategy_universes.json is absent, live_session.json seeds the universe store."""
    import json

    live_dir = Path(dirs[0]) / "live"
    live_dir.mkdir(parents=True, exist_ok=True)
    session_file = live_dir / "live_session.json"
    session_file.write_text(
        json.dumps(
            {
                "config": {
                    "strategy_name": "OBR C1C4",
                    "symbols": ["NSE:KAYNES", "NSE:DREDGECORP"],
                    "timeframe": "30m",
                    "mode": "LIVE",
                    "quantity": 1.0,
                }
            }
        ),
        encoding="utf-8",
    )
    # Ensure strategy_universes.json does NOT exist
    universe_file = live_dir / "strategy_universes.json"
    if universe_file.exists():
        universe_file.unlink()

    live = LiveTradingService(dirs[0], dirs[1])
    assert live.config.strategy_name == "OBR C1C4"
    assert "NSE:KAYNES" in live.config.symbols
    assert "NSE:DREDGECORP" in live.config.symbols
    assert live.available_symbols() == ("NSE:KAYNES", "NSE:DREDGECORP")

    snap = live.snapshot()
    assert "NSE:KAYNES" in snap["available_symbols"]
    assert "NSE:KAYNES" in snap["selected_symbols"]
    assert "no symbols selected (pick from Market Watchlist)" not in (
        snap.get("start_blockers") or []
    )


def test_10_jindworld_removed_from_obr_c1c4_live_universe_only(
    dirs: tuple[str, str],
) -> None:
    """Excluding JINDWORLD from OBR C1C4 LIVE keeps 21 stocks, audit & 22 collector."""
    import json
    from types import SimpleNamespace
    from unittest.mock import patch

    from app.services.candle_sync_client_service import (
        load_collector_selection,
        save_collector_selection,
    )
    from strategy.registry import OBR_C1C4_SYMBOLS

    assert "NSE:JINDWORLD" in OBR_C1C4_SYMBOLS
    symbols_21 = tuple(s for s in OBR_C1C4_SYMBOLS if s != "NSE:JINDWORLD")
    assert len(symbols_21) == 21

    data_dir = Path(dirs[0])
    live_dir = data_dir / "live"
    live_dir.mkdir(parents=True, exist_ok=True)
    _deploy(dirs, "OBR C1C4", list(symbols_21))

    # Pre-existing session with JINDWORLD reject audit preserved & zero open exposure.
    reject_order = {
        "client_order_id": "obr-c1c4:1.0:3:1:20261207:NSE:JINDWORLD:o1",
        "intent_id": "obr-c1c4:1.0:3:1:20261207:NSE:JINDWORLD",
        "symbol": "NSE:JINDWORLD",
        "side": "SELL",
        "quantity": 2.0,
        "order_type": "LIMIT",
        "limit_price": 35.83,
        "state": "REJECTED",
        "filled_qty": 0.0,
        "avg_fill_price": None,
        "broker_order_id": None,
        "reason": (
            "venue error: RED:RULE:{Allowed Basket}in Basket NSE.MIS.NSE_MIS_BASKET "
            "for JINDWORLD-EQ for C-XV29244 [FYERS_RISK_CUG]"
        ),
        "history": [
            ["CREATED", "2026-12-07T05:45:10+00:00"],
            ["REJECTED", "2026-12-07T05:45:12+00:00"],
        ],
        "session_date": "2026-12-07",
    }
    (live_dir / "live_session.json").write_text(
        json.dumps(
            {
                "config": {
                    "strategy_name": "OBR C1C4",
                    "symbols": list(symbols_21),
                    "timeframe": "30m",
                    "mode": "LIVE",
                    "quantity": 1.0,
                    "capital": 1000000.0,
                },
                "desired_state": {
                    "status": "STOPPED",
                    "armed": False,
                    "mode": "LIVE",
                    "strategy_name": "OBR C1C4",
                    "symbols": list(symbols_21),
                    "timeframe": "30m",
                },
                "checkpoints": {
                    "NSE:JINDWORLD": {
                        "mode": "LIVE",
                        "session_date": "2026-12-07",
                        "positions": [],
                        "engine": {"orders": [reject_order]},
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    # Restart simulation (new LiveTradingService instance) + refresh action.
    restarted = LiveTradingService(dirs[0], dirs[1])
    assert len(restarted.available_symbols("OBR C1C4")) == 21
    assert "NSE:JINDWORLD" not in restarted.available_symbols("OBR C1C4")
    assert len(restarted.config.symbols) == 21
    assert "NSE:JINDWORLD" not in restarted.config.symbols

    snap = restarted.snapshot()
    assert len(snap["available_symbols"]) == 21
    assert len(snap["selected_symbols"]) == 21
    assert "NSE:JINDWORLD" not in snap["available_symbols"]
    assert "NSE:JINDWORLD" not in snap["selected_symbols"]
    assert snap["reconciliation"]["status"] == "SYNCED"
    assert snap["reconciliation"]["blocks_live"] is False
    jw_orders = [o for o in snap["orders"] if o.get("symbol") == "NSE:JINDWORLD"]
    assert len(jw_orders) == 1 and jw_orders[0]["status"] == "REJECTED"
    assert "NSE_MIS_BASKET" in jw_orders[0]["reason"]

    # Refresh re-reads strategy_universes.json and keeps 21 symbols.
    headless._TRADING_SERVICES.clear()
    try:
        ref_snap = headless._live_action(dirs[0], dirs[1], {"action": "refresh"})
        assert len(ref_snap["available_symbols"]) == 21
        assert len(ref_snap["selected_symbols"]) == 21
        assert "NSE:JINDWORLD" not in ref_snap["selected_symbols"]
    finally:
        headless._TRADING_SERVICES.clear()

    # Running LIVE session build creates sessions ONLY for the 21 symbols, never JINDWORLD.
    from broker.capabilities import CapabilitySet, Caps, Domain
    from broker.faces import FactoryPlugin
    from broker.registry import BrokerRecord, default_registry
    from market import Bar

    class _StubTradingFace:
        name = "test-live-excl"
        capabilities = ("orders.market", "account.funds")
        connected = True

        def connect(self) -> None:
            pass

        def disconnect(self) -> None:
            pass

        def health(self) -> tuple[bool, str]:
            return (True, "ok")

        def funds(self) -> dict[str, object]:
            return {"available": 10_000.0, "used": 0.0, "equity": 10_000.0}

        def account(self) -> dict[str, object]:
            return {"equity": 10_000.0, "account_id": "XV29244"}

        def place_order(self, plan: object, client_order_id: str) -> str:
            _ = plan, client_order_id
            return "BROKER-1"

        def cancel_order(self, broker_order_id: str) -> bool:
            _ = broker_order_id
            return False

        def modify_order(self, broker_order_id: str, quantity=None, price=None) -> bool:
            _ = broker_order_id, quantity, price
            return False

        def stream_events(self) -> tuple[object, ...]:
            return ()

        def on_market_price(self, symbol: str, price: float, timestamp: str) -> None:
            _ = symbol, price, timestamp

        def reference_spread(self, symbol: str) -> float | None:
            _ = symbol
            return 0.0

        def positions(self) -> list[object]:
            return []

        def open_orders(self) -> list[object]:
            return []

    bar = Bar("KAYNES", 100.0, 101.0, 99.0, 100.5, 1000, "2026-12-07 14:45:00", "30m")
    restarted._repository = SimpleNamespace(  # type: ignore[assignment]
        list_symbols=lambda: [s.split(":")[-1] for s in OBR_C1C4_SYMBOLS],
        detect_timeframes=lambda _s: ("30m",),
        get_candles_timeframe=lambda _s, _tf, _n: [bar],
        store_fingerprint=lambda _s: (1, 1),
    )
    registry = default_registry()
    if "test-live-excl" in registry:
        registry.unregister("test-live-excl")
    registry.register(
        BrokerRecord(
            name="test-live-excl",
            display_name="test-live-excl",
            plugin=FactoryPlugin(
                name="test-live-excl",
                display_name="test-live-excl",
                factories={Domain.TRADING: _StubTradingFace},
                capabilities=CapabilitySet(
                    domains=(Domain.TRADING,), items=frozenset([Caps.ORDERS_MARKET])
                ),
            ),
            capabilities=CapabilitySet(
                domains=(Domain.TRADING,), items=frozenset([Caps.ORDERS_MARKET])
            ),
            faces=(Domain.TRADING,),
        )
    )
    try:
        with (
            patch.object(restarted, "validate", return_value=()),
            patch.object(restarted, "_resolve_live_venue_id", return_value="test-live-excl"),
            patch.object(restarted, "_probe_live_venue", return_value={}),
            patch(
                "app.services.session_recovery.fetch_and_validate_session_candles",
                return_value=((), SimpleNamespace(status="OK")),
            ),
            patch.object(
                restarted,
                "_collect_session_recon_and_state",
                wraps=restarted._collect_session_recon_and_state,
            ),
        ):
            ok, reasons = restarted.start(confirmed=True)
        assert ok is True, f"unexpected start failure: {reasons}"
        try:
            assert len(restarted._sessions) == 21
            assert set(restarted._sessions.keys()) == set(symbols_21)
            assert "NSE:JINDWORLD" not in restarted._sessions
        finally:
            restarted.stop()
    finally:
        if "test-live-excl" in registry:
            registry.unregister("test-live-excl")

    # Candle collector selection retains all 22 stocks including JINDWORLD.
    clean_22 = [s.split(":")[-1] for s in OBR_C1C4_SYMBOLS]
    saved_sel = save_collector_selection(data_dir, clean_22, source="test:22")
    loaded_sel = load_collector_selection(data_dir)
    assert loaded_sel is not None
    assert len(saved_sel.symbols) == 22
    assert len(loaded_sel.symbols) == 22
    assert "JINDWORLD" in loaded_sel.symbols
