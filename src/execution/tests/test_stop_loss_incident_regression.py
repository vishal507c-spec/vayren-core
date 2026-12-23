"""End-to-end regression suite for the 26 Nov 2026 Live Stop-Loss Failure.

Reproduces the exact NSE:IFCI short-entry incident and guards every failure
mode audited across FYERS HTTP/WS, LiveSession, safety tracking, restart
recovery, partial fills, EOD exits, and LiveTradingService visibility.
"""

from __future__ import annotations

import datetime
import time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from app.services.live_trading_service import LiveTradingService
from broker.order_tag import tag_registry, to_broker_tag
from broker.providers.fyers.session_adapter import FyersSessionAdapter
from execution.events import CandleEvent
from execution.journal import JournalEntry
from execution.models.order import Fill, OrderPlan
from execution.modes import ExecutionMode, ModeGates
from execution.runtime.session import LiveSession, SessionConfig, ist_session_date
from execution.safety import SlProtectionStatus, TradingSafetyState
from risk import RiskPolicy
from strategy import StrategyParameters
from strategy.models.signal import Signal, SignalKind
from strategy.obr_c1c4_engine import Strategy as ObrC1C4Strategy

IST = ZoneInfo("Asia/Kolkata")
_NOV26_1115_EPOCH = datetime.datetime(2026, 11, 26, 11, 15, 4, tzinfo=IST).timestamp()

ALL_LIVE_GATES = ModeGates(
    live_trading_enabled=True,
    broker_live_enabled=True,
    account_confirmed=True,
    risk_limits_valid=True,
    kill_switch_off=True,
)


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.UTC).isoformat()


class _FakeOrderSocket:
    """In-memory stand-in for FyersOrderSocket supporting OnOrders + OnTrades."""

    def __init__(
        self,
        access_token: str = "",
        on_orders: Any = None,
        on_trades: Any = None,
        on_error: Any = None,
        on_connect: Any = None,
        on_close: Any = None,
        **_kwargs: Any,
    ) -> None:
        self.access_token = access_token
        self.on_orders = on_orders
        self.on_trades = on_trades
        self.on_error = on_error
        self.on_connect = on_connect
        self.on_close = on_close
        self.connected = False

    def connect(self) -> None:
        self.connected = True
        if self.on_connect:
            self.on_connect()

    def subscribe(self, data_type: str = "") -> None:
        _ = data_type

    def close_connection(self) -> None:
        self.connected = False
        if self.on_close:
            self.on_close()


class _FakeFyersTransport:
    """Deterministic fake FYERS v3 HTTP + WS execution venue (zero real orders)."""

    def __init__(self, *, available_funds: float = 171.60) -> None:
        self.available_funds = available_funds
        self.seq = 0
        self.placed_payloads: list[dict[str, Any]] = []
        self.cancelled_ids: list[str] = []
        self.order_book: list[dict[str, Any]] = []
        self.net_positions: list[dict[str, Any]] = []
        self.sockets: list[_FakeOrderSocket] = []
        self.sl_place_error: Exception | None = None
        self.sl_place_reject: bool = False

    def socket_factory(self, **kwargs: Any) -> _FakeOrderSocket:
        sock = _FakeOrderSocket(**kwargs)
        self.sockets.append(sock)
        return sock

    def get_json(self, url: str, headers: dict[str, str] | None = None) -> dict[str, Any]:
        _ = headers
        if "profile" in url:
            return {"s": "ok", "code": 200, "data": {"fy_id": "XV29244", "name": "Audit"}}
        if "funds" in url:
            return {
                "s": "ok",
                "code": 200,
                "fund_limit": [
                    {"id": 10, "title": "Available Balance", "equityAmount": self.available_funds},
                    {"id": 1, "title": "Total Balance", "equityAmount": self.available_funds},
                ],
            }
        if "positions" in url:
            return {"s": "ok", "code": 200, "netPositions": list(self.net_positions)}
        if "orders" in url:
            return {"s": "ok", "code": 200, "orderBook": list(self.order_book)}
        return {"s": "ok", "code": 200}

    def post_json(
        self, url: str, payload: dict[str, Any], headers: dict[str, str] | None = None
    ) -> dict[str, Any]:
        _ = headers
        if "margin" in url:
            total_qty = sum(int(item.get("qty", 1) or 1) for item in payload.get("data", []))
            return {
                "s": "ok",
                "code": 200,
                "data": {
                    "margin_avail": self.available_funds,
                    "margin_new_order": 14.60 * max(1, total_qty),
                },
            }
        is_sl = int(payload.get("type", 0) or 0) in (3, 4)
        if is_sl and self.sl_place_error is not None:
            err = self.sl_place_error
            self.sl_place_error = None
            raise err
        if is_sl and self.sl_place_reject:
            return {
                "s": "error",
                "code": -99,
                "message": "SL order rejected by simulated exchange",
            }
        self.placed_payloads.append(dict(payload))
        self.seq += 1
        oid = f"26112600{247260 + self.seq}"
        status = 6  # TRANSIT/OPEN at FYERS
        row = {
            "id": oid,
            "symbol": payload["symbol"],
            "side": payload["side"],
            "qty": payload["qty"],
            "filledQty": 0,
            "type": payload["type"],
            "limitPrice": payload.get("limitPrice", 0.0),
            "stopPrice": payload.get("stopPrice", 0.0),
            "productType": payload["productType"],
            "status": status,
            "orderTag": f"1:{payload.get('orderTag', '')}",
            "orderDateTime": "26-Nov-2026 11:15:04",
        }
        self.order_book.append(row)
        return {"s": "ok", "code": 1101, "message": "Order submitted successfully", "id": oid}

    def put_json(
        self, url: str, payload: dict[str, Any], headers: dict[str, str] | None = None
    ) -> dict[str, Any]:
        _ = url, payload, headers
        return {"s": "ok", "code": 200}

    def delete_json(
        self, url: str, payload: dict[str, Any] | None = None, headers: dict[str, str] | None = None
    ) -> dict[str, Any]:
        _ = url, headers
        oid = str((payload or {}).get("id", "") or "")
        self.cancelled_ids.append(oid)
        for row in self.order_book:
            if str(row.get("id")) == oid:
                row["status"] = 1  # CANCELLED in FYERS v3
        return {"s": "ok", "code": 200, "id": oid, "message": "Cancelled"}

    def emit_fill(
        self,
        order_id: str,
        *,
        fill_qty: int,
        fill_price: float,
        total_qty: int,
        filled_qty: int,
        status: int = 2,
        include_trade_event: bool = True,
        trade_number: str = "TRD1",
    ) -> None:
        row = next(r for r in self.order_book if str(r["id"]) == order_id)
        prev_filled = int(row.get("filledQty", 0) or 0)
        delta_qty = max(0, int(filled_qty) - prev_filled)
        row["filledQty"] = filled_qty
        row["tradedPrice"] = fill_price
        row["status"] = status
        sym = str(row["symbol"])
        if delta_qty > 0:
            net_delta = delta_qty * int(row["side"])
            pos = next((p for p in self.net_positions if p["symbol"] == sym), None)
            if pos is None:
                # Mirror exact FYERS /positions payload: "netQty" + "qty" ONLY (NO "quantity" key).
                self.net_positions.append(
                    {
                        "symbol": sym,
                        "netQty": net_delta,
                        "qty": abs(net_delta),
                        "buyQty": net_delta if net_delta > 0 else 0,
                        "sellQty": abs(net_delta) if net_delta < 0 else 0,
                        "avgPrice": fill_price,
                    }
                )
            else:
                new_net = int(pos["netQty"]) + net_delta
                pos["netQty"] = new_net
                pos["qty"] = abs(new_net)
                if net_delta > 0:
                    pos["buyQty"] = int(pos["buyQty"]) + net_delta
                else:
                    pos["sellQty"] = int(pos["sellQty"]) + abs(net_delta)

        sock = self.sockets[-1]
        if sock.on_orders is not None:
            sock.on_orders(
                {
                    "orders": {
                        "id": order_id,
                        "symbol": sym,
                        "side": row["side"],
                        "qty": total_qty,
                        "filledQty": filled_qty,
                        "tradedPrice": fill_price,
                        "status": status,
                        "orderTag": row["orderTag"],
                    }
                }
            )
        if include_trade_event and sock.on_trades is not None:
            sock.on_trades(
                {
                    "trades": {
                        "orderNumber": order_id,
                        "tradeNumber": trade_number,
                        "symbol": sym,
                        "side": row["side"],
                        "tradedQty": fill_qty,
                        "tradePrice": fill_price,
                        "orderTag": row["orderTag"],
                    }
                }
            )


class _CandleFeed:
    capabilities = ("candles", "candle-close")

    def __init__(self) -> None:
        self._items: list[CandleEvent] = []

    def open(self, symbols: tuple[str, ...], timeframe: str) -> None:
        _ = symbols, timeframe

    def feed(self, candle: CandleEvent) -> None:
        self._items.append(candle)

    def poll(self) -> tuple[CandleEvent, ...]:
        drained = tuple(self._items)
        self._items.clear()
        return drained


def _build_fyers_adapter(transport: _FakeFyersTransport) -> FyersSessionAdapter:
    adapter = FyersSessionAdapter(
        app_id="TESTAPP1",
        access_token="TOKEN1",
        transport=transport,
        order_socket_factory=transport.socket_factory,
        enable_order_ws=True,
    )
    adapter.connect()
    return adapter


def _build_session(
    monkeypatch: Any,
    broker: Any,
    feed: _CandleFeed,
    symbol: str,
    logic: Any,
    *,
    shared_symbols: tuple[str, ...] = (),
    warmup: tuple[Any, ...] = (),
) -> LiveSession:
    monkeypatch.setattr(
        "execution.runtime.session.resolve_broker",
        lambda *_a, **_kw: (broker, ExecutionMode.LIVE, ()),
    )
    monkeypatch.setattr(
        "execution.runtime.session.ist_session_date",
        lambda: "2026-11-26",
    )
    monkeypatch.setattr(
        "broker.providers.fyers.live_market_data.is_nse_market_open",
        lambda *_a, **_kw: True,
    )
    config = SessionConfig(
        mode=ExecutionMode.LIVE,
        gates=ALL_LIVE_GATES,
        journal_path=None,
        memory_path=None,
        adapter_name="fyers",
        shared_account_symbols=shared_symbols,
    )
    policy = RiskPolicy(
        max_order_qty=500.0,
        max_position_qty=1000.0,
    )
    session = LiveSession(config, feed, policy, request_id=f"req-{symbol}")  # type: ignore[arg-type]

    def _factory() -> Any:
        logic.SUPPORTS_LIVE = True
        return logic

    session.register_strategy(
        definition_id="obr-c1c4",
        version="1",
        logic_factory=_factory,
        params=StrategyParameters({}),
    )
    report = session.start((symbol,), "30m", {"obr-c1c4": warmup} if warmup else None)
    assert report.ready, f"session failed start readiness: {report.reasons}"
    session.arm(reason="test operator confirm")
    return session


def _nov26_ifci_warmup() -> tuple[Any, ...]:
    """Previous-day close bar delivered via historical warmup (not live feed)."""
    from market import Bar

    return (
        Bar(
            symbol="NSE:IFCI",
            timestamp="2026-11-25 15:15:00",
            open=57.50,
            high=57.60,
            low=57.40,
            close=57.47,
            volume=100_000,
            bar_size="30m",
        ),
    )


def _nov26_ifci_candles() -> tuple[CandleEvent, ...]:
    """Recorded NSE:IFCI 30m candles for 26 Nov 09:15..10:45 IST."""
    raw = (
        (1, "2026-11-26T09:15:00+05:30", 58.05, 58.84, 57.65, 58.39),
        (2, "2026-11-26T09:45:00+05:30", 58.34, 58.50, 58.18, 58.20),
        (3, "2026-11-26T10:15:00+05:30", 58.20, 58.40, 58.05, 58.14),
        (4, "2026-11-26T10:45:00+05:30", 58.14, 58.20, 57.80, 57.87),
    )
    return tuple(
        CandleEvent(
            symbol="NSE:IFCI",
            timestamp=ts,
            seq=seq,
            source="test-fyers",
            open=o,
            high=h,
            low=lo,
            close=c,
            volume=100_000,
            timeframe="30m",
            is_closed=True,
        )
        for seq, ts, o, h, lo, c in raw
    )


def _nov26_ifci_fill_candle() -> CandleEvent:
    """11:15 bar reaching the 57.80 SLM trigger (low 57.70 < ref high 58.40).

    The 10:45 break candle only arms the pending SLM; this subsequent bar
    is what fills it (vayren v5.3.0 deferred fill, no same-bar entry).
    """
    return CandleEvent(
        symbol="NSE:IFCI",
        timestamp="2026-11-26T11:15:00+05:30",
        seq=5,
        source="test-fyers",
        open=57.90,
        high=58.00,
        low=57.70,
        close=57.85,
        volume=100_000,
        timeframe="30m",
        is_closed=True,
    )


class _OneShotSignalLogic:
    SUPPORTS_LIVE = True

    def __init__(self, kind: SignalKind, entry_price: float, stop_loss: float | None) -> None:
        self._kind = kind
        self._entry = entry_price
        self._stop = stop_loss
        self._done = False

    def warmup(self) -> int:
        return 0

    def on_bar(self, view: Any) -> Signal | None:
        if self._done:
            return None
        self._done = True
        return Signal(
            index=0,
            timestamp=view.bar.timestamp,
            kind=self._kind,
            price=self._entry,
            stop_loss=self._stop,
        )


def test_nov26_ifci_incident_reproduction_places_and_protects_sl_end_to_end(
    monkeypatch: Any,
) -> None:
    """Reproduce 26 Nov NSE:IFCI trade: FYERS -EQ fills must place BUY SL-M @ 58.40."""
    transport = _FakeFyersTransport(available_funds=171.60)
    adapter = _build_fyers_adapter(transport)
    feed = _CandleFeed()
    session = _build_session(
        monkeypatch,
        adapter,
        feed,
        "NSE:IFCI",
        ObrC1C4Strategy(),
        shared_symbols=("NSE:IFCI", "NSE:VIKRAN"),
        warmup=_nov26_ifci_warmup(),
    )

    for candle in (*_nov26_ifci_candles(), _nov26_ifci_fill_candle()):
        feed.feed(candle)
        session.step(time.time())

    # Entry SELL submitted at the BREAK-candle close as a broker-side SL-M
    # (original v5.3.0): STOP_MARKET type 3, trigger = break low 57.80,
    # limitPrice 0.0 per FYERS stop-order contract. The later fill-bar
    # confirmation must NOT place a second (market/limit) entry.
    assert len(transport.placed_payloads) == 1
    entry_req = transport.placed_payloads[0]
    assert entry_req["symbol"] == "NSE:IFCI-EQ"
    assert entry_req["side"] == -1
    assert entry_req["type"] == 3  # STOP_MARKET (SL-M), placed at break close
    assert entry_req["stopPrice"] == 57.80
    assert entry_req["limitPrice"] == 0.0
    assert entry_req["qty"] == 1

    # Broker sends fill on WS carrying venue symbol "NSE:IFCI-EQ" (exact 26 Nov bug trigger)
    entry_id = str(transport.order_book[0]["id"])
    transport.emit_fill(entry_id, fill_qty=1, fill_price=57.89, total_qty=1, filled_qty=1)
    # Emit a duplicate WS trade packet for the same fill -> must be deduplicated
    transport.emit_fill(
        entry_id,
        fill_qty=1,
        fill_price=57.89,
        total_qty=1,
        filled_qty=1,
        trade_number="TRD1",
    )
    session.step(time.time())

    kinds = [e.kind for e in session.journal.entries]
    assert "SL_SKIPPED" not in kinds
    assert "UNPROTECTED_LIVE_POSITION" not in kinds
    assert session.ledger.position("NSE:IFCI").quantity == -1.0
    assert session.ledger.position("NSE:IFCI-EQ").flat

    # Protective BUY STOP_MARKET order MUST now be placed on FYERS @ 58.40
    assert len(transport.placed_payloads) == 2
    sl_req = transport.placed_payloads[1]
    assert sl_req["symbol"] == "NSE:IFCI-EQ"
    assert sl_req["side"] == 1
    assert sl_req["type"] == 3  # STOP_MARKET (SL-M)
    assert sl_req["stopPrice"] == 58.40
    assert sl_req["qty"] == 1
    assert sl_req["productType"] == "INTRADAY"

    prot = session._stop_protection["NSE:IFCI"]
    assert prot["state"] == "SENT"
    assert session._sl_attention == set()
    entry_intent = session._entry_intents["NSE:IFCI"]
    sl_rec = next(
        (r for r in session.sl_tracker.all_records() if r.intent_id == entry_intent),
        None,
    )
    # Phase 7: SL_SENT alone must NEVER falsely claim PROTECTED before broker confirmation.
    assert sl_rec is not None and sl_rec.status == SlProtectionStatus.PENDING

    # Reconcile against real FYERS netQty=-1 + working SL row -> promotes to PROTECTED!
    recon = session.reconcile_now()
    assert not recon.blocks_live
    assert session.sl_tracker.summary_status() == "CLEAN"
    sl_rec = next(
        (r for r in session.sl_tracker.all_records() if r.intent_id == entry_intent),
        None,
    )
    assert sl_rec is not None and sl_rec.status == SlProtectionStatus.PROTECTED

    # Sibling session sharing same FYERS account must NOT get blocked by NSE:IFCI position
    sibling_feed = _CandleFeed()
    sibling = _build_session(
        monkeypatch,
        adapter,
        sibling_feed,
        "NSE:VIKRAN",
        ObrC1C4Strategy(),
        shared_symbols=("NSE:IFCI", "NSE:VIKRAN"),
    )
    sibling_recon = sibling.reconcile_now()
    assert not sibling_recon.blocks_live

    # SL triggers and fills @ 58.40 -> position flat and SL_SAFE
    sl_id = str(transport.order_book[1]["id"])
    transport.emit_fill(sl_id, fill_qty=1, fill_price=58.40, total_qty=1, filled_qty=1)
    session.step(time.time())
    assert session.ledger.position("NSE:IFCI").flat
    assert session._stop_protection["NSE:IFCI"]["state"] == "SAFE"
    assert "SL_SAFE" in [e.kind for e in session.journal.entries]


def test_nov26_ifci_eod_sweep_cancels_working_sl_and_exits(monkeypatch: Any) -> None:
    """When SL does not hit, 15:15 IST EOD sweep cancels working SL then closes -1 short."""
    transport = _FakeFyersTransport(available_funds=171.60)
    adapter = _build_fyers_adapter(transport)
    feed = _CandleFeed()
    session = _build_session(
        monkeypatch, adapter, feed, "NSE:IFCI", ObrC1C4Strategy(), warmup=_nov26_ifci_warmup()
    )

    for candle in (*_nov26_ifci_candles(), _nov26_ifci_fill_candle()):
        feed.feed(candle)
        session.step(time.time())

    entry_id = str(transport.order_book[0]["id"])
    transport.emit_fill(entry_id, fill_qty=1, fill_price=57.89, total_qty=1, filled_qty=1)
    session.step(time.time())
    sl_id = str(transport.order_book[1]["id"])

    session.eod_sweep(datetime.datetime(2026, 11, 26, 15, 15, tzinfo=IST))

    assert sl_id in transport.cancelled_ids
    eod_req = transport.placed_payloads[-1]
    assert eod_req["symbol"] == "NSE:IFCI-EQ"
    assert eod_req["side"] == 1
    assert eod_req["type"] == 2  # MARKET exit
    assert eod_req["qty"] == 1


def test_partial_fills_resize_sl_and_prevent_duplicate_protection(monkeypatch: Any) -> None:
    """Partial fills size SL to exact filled qty and replace cleanly on remainder fill."""
    transport = _FakeFyersTransport(available_funds=1_050.0)
    adapter = _build_fyers_adapter(transport)
    feed = _CandleFeed()
    session = _build_session(
        monkeypatch,
        adapter,
        feed,
        "NSE:IFCI",
        _OneShotSignalLogic(SignalKind.SELL, 57.80, 58.40),
    )

    feed.feed(CandleEvent(**{**_nov26_ifci_candles()[0].__dict__, "seq": 1}))
    session.step(time.time())
    assert transport.placed_payloads[0]["qty"] == 10

    entry_id = str(transport.order_book[0]["id"])
    # Partial fill of 4 out of 10
    transport.emit_fill(
        entry_id,
        fill_qty=4,
        fill_price=57.85,
        total_qty=10,
        filled_qty=4,
        status=6,
        trade_number="T1",
    )
    session.step(time.time())
    assert len(transport.placed_payloads) == 2
    assert transport.placed_payloads[1]["type"] == 3
    assert transport.placed_payloads[1]["qty"] == 4
    first_sl_id = str(transport.order_book[1]["id"])

    # Duplicate partial-fill delivery -> must NOT place duplicate SL
    transport.emit_fill(
        entry_id,
        fill_qty=4,
        fill_price=57.85,
        total_qty=10,
        filled_qty=4,
        status=6,
        trade_number="T1",
    )
    session.step(time.time())
    assert len(transport.placed_payloads) == 2

    # Remaining 6 shares fill -> cancels 4-qty SL and arms 10-qty SL
    transport.emit_fill(
        entry_id,
        fill_qty=6,
        fill_price=57.82,
        total_qty=10,
        filled_qty=10,
        status=2,
        trade_number="T2",
    )
    session.step(time.time())
    assert first_sl_id in transport.cancelled_ids
    assert len(transport.placed_payloads) == 3
    assert transport.placed_payloads[2]["type"] == 3
    assert transport.placed_payloads[2]["qty"] == 10


def test_sl_rejection_and_missing_stop_escalate_as_unprotected_live_position(
    monkeypatch: Any,
) -> None:
    """Both broker SL rejection and missing stop in LIVE escalate loudly to SL_ATTENTION."""
    transport = _FakeFyersTransport(available_funds=171.60)
    adapter = _build_fyers_adapter(transport)
    feed = _CandleFeed()
    session = _build_session(
        monkeypatch,
        adapter,
        feed,
        "NSE:IFCI",
        _OneShotSignalLogic(SignalKind.SELL, 57.80, 58.40),
    )
    transport.sl_place_reject = True
    feed.feed(CandleEvent(**{**_nov26_ifci_candles()[0].__dict__, "seq": 1}))
    session.step(time.time())

    entry_id = str(transport.order_book[0]["id"])
    transport.emit_fill(entry_id, fill_qty=1, fill_price=57.89, total_qty=1, filled_qty=1)
    session.step(time.time())

    kinds = [e.kind for e in session.journal.entries]
    assert "SL_FAILED" in kinds
    assert "UNPROTECTED_LIVE_POSITION" in kinds
    assert session._stop_protection["NSE:IFCI"]["state"] == "FAILED"
    assert "NSE:IFCI" in session._sl_attention
    assert session.safety_snapshot().overall == TradingSafetyState.SL_ATTENTION

    # Missing stop_loss for open LIVE fill -> must NEVER report CLEAN
    transport_b = _FakeFyersTransport(available_funds=171.60)
    adapter_b = _build_fyers_adapter(transport_b)
    feed_b = _CandleFeed()
    session_b = _build_session(
        monkeypatch,
        adapter_b,
        feed_b,
        "NSE:IFCI",
        _OneShotSignalLogic(SignalKind.SELL, 57.80, 58.40),
    )
    feed_b.feed(CandleEvent(**{**_nov26_ifci_candles()[0].__dict__, "seq": 1}))
    session_b.step(time.time())
    session_b._stop_levels.clear()
    session_b._entry_stop_prices.clear()
    entry_b = str(transport_b.order_book[0]["id"])
    transport_b.emit_fill(entry_b, fill_qty=1, fill_price=57.89, total_qty=1, filled_qty=1)
    session_b.step(time.time())

    kinds_b = [e.kind for e in session_b.journal.entries]
    assert "SL_SKIPPED" in kinds_b
    assert "UNPROTECTED_LIVE_POSITION" in kinds_b
    assert "NSE:IFCI" in session_b._sl_attention
    assert session_b.safety_snapshot().overall == TradingSafetyState.SL_ATTENTION

    # Missed asynchronous broker reject (WS down) -> reconcile_now detects + escalates + re-arms
    transport_c = _FakeFyersTransport(available_funds=171.60)
    adapter_c = _build_fyers_adapter(transport_c)
    feed_c = _CandleFeed()
    session_c = _build_session(
        monkeypatch,
        adapter_c,
        feed_c,
        "NSE:IFCI",
        _OneShotSignalLogic(SignalKind.SELL, 57.80, 58.40),
    )
    feed_c.feed(CandleEvent(**{**_nov26_ifci_candles()[0].__dict__, "seq": 1}))
    session_c.step(time.time())
    entry_c = str(transport_c.order_book[0]["id"])
    transport_c.emit_fill(entry_c, fill_qty=1, fill_price=57.89, total_qty=1, filled_qty=1)
    session_c.step(time.time())
    assert len(transport_c.placed_payloads) == 2
    transport_c.order_book[1]["status"] = 5  # REJECTED at FYERS without WS delivery
    recon_c = session_c.reconcile_now()
    assert not recon_c.blocks_live
    assert "UNPROTECTED_LIVE_POSITION" in [e.kind for e in session_c.journal.entries]
    assert len(transport_c.placed_payloads) == 3  # Re-armed replacement SL


def test_sl_submit_timeout_marks_unknown_blocks_duplicate_and_recovers_on_reconcile(
    monkeypatch: Any,
) -> None:
    """Timeout during SL submit marks UNKNOWN (no duplicate) and recovers via reconcile_now."""
    transport = _FakeFyersTransport(available_funds=171.60)
    adapter = _build_fyers_adapter(transport)
    feed = _CandleFeed()
    session = _build_session(
        monkeypatch,
        adapter,
        feed,
        "NSE:IFCI",
        _OneShotSignalLogic(SignalKind.SELL, 57.80, 58.40),
    )
    feed.feed(CandleEvent(**{**_nov26_ifci_candles()[0].__dict__, "seq": 1}))
    session.step(time.time())

    transport.sl_place_error = TimeoutError("broker timeout placing SL")
    entry_id = str(transport.order_book[0]["id"])
    transport.emit_fill(entry_id, fill_qty=1, fill_price=57.89, total_qty=1, filled_qty=1)
    session.step(time.time())

    kinds = [e.kind for e in session.journal.entries]
    assert "SL_UNKNOWN" in kinds
    assert "UNPROTECTED_LIVE_POSITION" in kinds
    prot = session._stop_protection["NSE:IFCI"]
    assert prot["state"] == "UNKNOWN"
    assert "NSE:IFCI" in session._sl_attention
    unknown_cid = str(prot["client_order_id"])

    # Subsequent step must NOT fire a blind duplicate SL while UNKNOWN is unresolved
    session._place_protective_stop("NSE:IFCI")
    assert len(transport.placed_payloads) == 1

    # Broker accepted the SL -> reconcile_now finds it OPEN and transitions UNKNOWN -> WORKING
    broker_sl_oid = "26112600999999"
    tag = to_broker_tag(unknown_cid)
    tag_registry().remember(tag, unknown_cid)
    adapter._seen_client_ids[unknown_cid] = broker_sl_oid
    transport.order_book.append(
        {
            "id": broker_sl_oid,
            "symbol": "NSE:IFCI-EQ",
            "side": 1,
            "qty": 1,
            "filledQty": 0,
            "type": 3,
            "stopPrice": 58.40,
            "productType": "INTRADAY",
            "status": 6,
            "orderTag": f"1:{tag}",
        }
    )
    recon = session.reconcile_now()
    assert not recon.blocks_live
    assert session._stop_protection["NSE:IFCI"]["state"] == "WORKING"
    assert "NSE:IFCI" not in session._sl_attention


def test_midday_restart_recovery_preserves_open_sl_or_rearms_missing_sl(
    monkeypatch: Any,
) -> None:
    """Mid-day restart adopts still-open SL without duplicating, or re-arms if missing."""
    transport = _FakeFyersTransport(available_funds=171.60)
    adapter1 = _build_fyers_adapter(transport)
    feed1 = _CandleFeed()
    s1 = _build_session(
        monkeypatch, adapter1, feed1, "NSE:IFCI", ObrC1C4Strategy(), warmup=_nov26_ifci_warmup()
    )
    for candle in (*_nov26_ifci_candles(), _nov26_ifci_fill_candle()):
        feed1.feed(candle)
        s1.step(time.time())
    entry_id = str(transport.order_book[0]["id"])
    transport.emit_fill(entry_id, fill_qty=1, fill_price=57.89, total_qty=1, filled_qty=1)
    s1.step(time.time())
    cp = s1.checkpoint()
    assert len(transport.placed_payloads) == 2

    # Restart A: FYERS still holds open SL -> adopted cleanly, zero duplicate SL submitted
    adapter2 = _build_fyers_adapter(transport)
    for cid, oid in adapter1._seen_client_ids.items():
        adapter2._seen_client_ids[cid] = oid
    monkeypatch.setattr(
        "execution.runtime.session.resolve_broker",
        lambda *_a, **_kw: (adapter2, ExecutionMode.LIVE, ()),
    )
    feed2 = _CandleFeed()
    s2 = LiveSession(
        SessionConfig(
            mode=ExecutionMode.LIVE,
            gates=ALL_LIVE_GATES,
            journal_path=None,
            memory_path=None,
            adapter_name="fyers",
        ),
        feed2,  # type: ignore[arg-type]
        RiskPolicy(max_order_qty=500.0, max_position_qty=1000.0),
    )

    def _obr_live() -> Any:
        inst = ObrC1C4Strategy()
        inst.SUPPORTS_LIVE = True  # type: ignore[attr-defined]
        return inst

    s2.register_strategy("obr-c1c4", "1", _obr_live, StrategyParameters({}))
    s2.recover(cp)
    report_a = s2.start(("NSE:IFCI",), "30m")
    assert report_a.ready, f"restart A failed: {report_a.reasons}"
    assert not s2.reconciliation.blocks_live
    assert len(transport.placed_payloads) == 2  # No duplicate SL!
    assert s2._stop_protection["NSE:IFCI"]["state"] == "WORKING"

    # Restart B: Original SL cancelled/absent on FYERS -> reconcile re-arms fresh BUY SL-M @ 58.40
    transport.order_book[1]["status"] = 1  # cancelled while down
    adapter3 = _build_fyers_adapter(transport)
    monkeypatch.setattr(
        "execution.runtime.session.resolve_broker",
        lambda *_a, **_kw: (adapter3, ExecutionMode.LIVE, ()),
    )
    feed3 = _CandleFeed()
    s3 = LiveSession(
        SessionConfig(
            mode=ExecutionMode.LIVE,
            gates=ALL_LIVE_GATES,
            journal_path=None,
            memory_path=None,
            adapter_name="fyers",
        ),
        feed3,  # type: ignore[arg-type]
        RiskPolicy(max_order_qty=500.0, max_position_qty=1000.0),
    )
    s3.register_strategy("obr-c1c4", "1", _obr_live, StrategyParameters({}))
    s3.recover(cp)
    report_b = s3.start(("NSE:IFCI",), "30m")
    assert report_b.ready, f"restart B failed: {report_b.reasons}"
    assert not s3.reconciliation.blocks_live
    assert len(transport.placed_payloads) == 3
    rearmed = transport.placed_payloads[2]
    assert rearmed["symbol"] == "NSE:IFCI-EQ"
    assert rearmed["side"] == 1
    assert rearmed["type"] == 3
    assert rearmed["stopPrice"] == 58.40
    assert s3._stop_protection["NSE:IFCI"]["state"] in ("SENT", "ACKNOWLEDGED", "WORKING")


def test_live_trading_service_activity_and_snapshot_surface_unprotected_position(
    monkeypatch: Any,
    tmp_path: Path,
) -> None:
    """LiveTradingService surfaces SL errors in activity and sl_attention in snapshot."""
    transport = _FakeFyersTransport(available_funds=171.60)
    adapter = _build_fyers_adapter(transport)
    feed = _CandleFeed()
    session = _build_session(
        monkeypatch,
        adapter,
        feed,
        "NSE:IFCI",
        _OneShotSignalLogic(SignalKind.SELL, 57.80, 58.40),
    )
    transport.sl_place_reject = True
    feed.feed(CandleEvent(**{**_nov26_ifci_candles()[0].__dict__, "seq": 1}))
    session.step(time.time())
    entry_id = str(transport.order_book[0]["id"])
    transport.emit_fill(entry_id, fill_qty=1, fill_price=57.89, total_qty=1, filled_qty=1)
    session.step(time.time())

    svc = LiveTradingService(data_dir=tmp_path)
    svc._sessions = {"NSE:IFCI": session}
    svc._status = "RUNNING"
    snap = svc.snapshot()
    assert "NSE:IFCI" in snap["execution"]["sl_attention"]
    assert snap["execution"]["unprotected_positions"] == 1
    assert snap["execution"]["sl_protection"]["NSE:IFCI"]["state"] == "FAILED"

    entries = (
        JournalEntry(
            kind="SL_SKIPPED",
            timestamp=_utc_now_iso(),
            payload={"symbol": "NSE:IFCI-EQ", "reason": "no strategy stop known"},
        ),
        JournalEntry(
            kind="UNPROTECTED_LIVE_POSITION",
            timestamp=_utc_now_iso(),
            payload={"symbol": "NSE:IFCI", "quantity": 1, "reason": "protective stop failed"},
        ),
        JournalEntry(
            kind="RECONCILED",
            timestamp=_utc_now_iso(),
            payload={"matched": False, "mismatches": 1, "status": "BLOCKED"},
        ),
    )
    for entry in entries:
        svc._append_activity("NSE:IFCI", entry)

    recorded = list(svc._activity)
    assert all(item["status"] == "error" for item in recorded)
    assert "STOP LOSS SKIPPED" in recorded[0]["event"]
    assert "UNPROTECTED LIVE POSITION" in recorded[1]["event"]
    assert "RECONCILIATION MISMATCH" in recorded[2]["event"]
    _ = OrderPlan, Fill, ist_session_date


def test_ws_sl_ack_clears_attention_and_ws_reject_escalates_immediately(
    monkeypatch: Any,
) -> None:
    """Async WS ACK clears UNKN attention; async WS reject escalates immediately."""
    transport = _FakeFyersTransport(available_funds=171.60)
    adapter = _build_fyers_adapter(transport)
    feed = _CandleFeed()
    session = _build_session(
        monkeypatch,
        adapter,
        feed,
        "NSE:IFCI",
        _OneShotSignalLogic(SignalKind.SELL, 57.80, 58.40),
    )
    feed.feed(CandleEvent(**{**_nov26_ifci_candles()[0].__dict__, "seq": 1}))
    session.step(time.time())
    entry_id = str(transport.order_book[0]["id"])
    transport.emit_fill(entry_id, fill_qty=1, fill_price=57.89, total_qty=1, filled_qty=1)
    session.step(time.time())

    prot = session._stop_protection["NSE:IFCI"]
    sl_cid = str(prot["client_order_id"])
    sl_oid = str(prot["broker_order_id"])

    # Simulate pre-ack uncertainty -> WS OPEN ack must clear sl_attention & confirm tracker.
    session._sl_attention.add("NSE:IFCI")
    sock = transport.sockets[-1]
    assert sock.on_orders is not None
    sl_row = next(r for r in transport.order_book if str(r["id"]) == sl_oid)
    sock.on_orders({"orders": {**sl_row, "status": 6}})
    session._process_broker_stream()
    assert "NSE:IFCI" not in session._sl_attention
    assert session._stop_protection["NSE:IFCI"]["state"] == "WORKING"

    # Simulate async exchange REJECT on working SL -> immediate FAILED & SL_ATTENTION.
    sock.on_orders({"orders": {**sl_row, "status": 5, "message": "sl trigger rejected"}})
    session._process_broker_stream()
    assert session._stop_protection["NSE:IFCI"]["state"] == "FAILED"
    assert "NSE:IFCI" in session._sl_attention
    assert session.safety_snapshot().overall == TradingSafetyState.SL_ATTENTION
    assert "UNPROTECTED_LIVE_POSITION" in [e.kind for e in session.journal.entries]
    assert sl_cid == str(prot["client_order_id"])
