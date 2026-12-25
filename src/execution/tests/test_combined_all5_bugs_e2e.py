"""Combined end-to-end 21-stock simulated trading session covering BUG-01..BUG-05.

Mocked brokers & isolated fixtures only: zero real API calls, zero live orders,
zero production DB writes.
"""

from __future__ import annotations

import datetime
import time
from pathlib import Path
from typing import Any

from broker.market_state import SymbolMarketState
from broker.providers.fyers.live_market_data import FyersLiveMarketData
from data.nse_calendar import HolidayRecord, SmartNseCalendar
from execution.events import CandleEvent
from execution.market_data.obr_broker_candles import (
    VENUE_TZ,
    ObrBrokerCandleService,
    VerifiedPrevCloseManager,
)
from execution.models.contract import StrategyRuntimeContract
from execution.models.order import Fill, OrderPlan
from execution.modes import ExecutionMode, LiveArm
from execution.order_verification import VerificationState
from execution.runtime.lifecycle import LifecycleState
from execution.runtime.session import LiveSession, SessionConfig
from execution.runtime.strategy_runtime import StrategyContext
from risk import RiskPolicy
from strategy import StrategyParameters
from strategy.obr_c1c4_engine import Strategy as RealObrStrategy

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

DAY = datetime.date(2026, 12, 24)
PREV_DAY = datetime.date(2026, 12, 23)


def _ep(d: datetime.date, h: int, m: int, s: int = 0) -> int:
    return int(datetime.datetime(d.year, d.month, d.day, h, m, s, tzinfo=VENUE_TZ).timestamp())


def _win_1m(
    d: datetime.date, sh: int, sm: int, eh: int, em: int, *, base: float, hi: float, lo: float
) -> list[tuple[int, float, float, float, float, int]]:
    out = []
    cur = datetime.datetime(d.year, d.month, d.day, sh, sm, tzinfo=VENUE_TZ)
    end = datetime.datetime(d.year, d.month, d.day, eh, em, tzinfo=VENUE_TZ)
    i = 0
    while cur < end:
        out.append(
            (
                int(cur.timestamp()),
                base,
                hi if i == 1 else max(base, base + 0.05),
                lo if i == 2 else min(base, base - 0.05),
                base,
                100,
            )
        )
        cur += datetime.timedelta(minutes=1)
        i += 1
    return out


class _MockSocket:
    def __init__(self, on_connect: Any = None, on_close: Any = None, **_kw: Any) -> None:
        self.on_connect = on_connect
        self.on_close = on_close
        self.subscribed: list[list[str]] = []
        self.unsubscribed: list[list[str]] = []

    def connect(self) -> None:
        if self.on_connect:
            self.on_connect()

    def subscribe(self, symbols: list[str], data_type: str = "SymbolUpdate") -> dict[str, Any]:  # noqa: ARG002
        self.subscribed.append(list(symbols))
        return {"s": "ok", "code": 200}

    def unsubscribe(self, symbols: list[str]) -> None:
        self.unsubscribed.append(list(symbols))

    def close_connection(self) -> None:
        if self.on_close:
            self.on_close()


class _CombinedBroker:
    name = "mock-fyers"

    def __init__(self, daily: dict[str, Any], minute: dict[Any, Any]) -> None:
        self.daily = daily
        self.minute = minute
        self.placed: list[OrderPlan] = []
        self.cancelled: list[str] = []
        self._events: list[dict[str, Any]] = []
        self._book: list[dict[str, Any]] = []
        self._pos: list[dict[str, Any]] = []
        self._seq = 0
        self.hist_calls = 0
        self.reject_symbols: set[str] = set()

    @property
    def capabilities(self) -> tuple[str, ...]:
        return ("orders.market", "orders.limit", "orders.stop", "account.funds")

    def connect(self) -> None: ...
    def disconnect(self) -> None: ...
    def health(self) -> tuple[bool, str]:
        return True, "ok"

    def order_stream_health(self) -> tuple[bool, str]:
        return True, "ok"

    def account(self) -> dict[str, Any]:
        return {"account_id": "ACC1", "mode": "LIVE"}

    def funds(self) -> dict[str, Any]:
        return {"available": 500_000.0, "used": 0.0, "total": 500_000.0}

    def positions(self) -> list[dict[str, Any]]:
        return list(self._pos)

    def open_orders(self) -> list[dict[str, Any]]:
        return list(self._book)

    def history(self, vsym: str, res: str, rfrom: int, rto: int) -> list[Any]:
        self.hist_calls += 1
        if res == "D":
            return list(self.daily.get(vsym, ()))
        return list(self.minute.get((vsym, rfrom, rto), ()))

    def place_order(self, plan: OrderPlan, client_order_id: str) -> str:
        self.placed.append(plan)
        self._seq += 1
        oid = f"FY-{self._seq:04d}"
        if plan.symbol in self.reject_symbols:
            self._events.append(
                {
                    "type": "ack",
                    "client_order_id": client_order_id,
                    "broker_order_id": oid,
                    "broker_status": "REJECTED",
                    "rejection_reason": "SL-M not permitted",
                    "confirmation_source": "ws_on_orders",
                }
            )
            return oid
        self._book.append(
            {
                "client_order_id": client_order_id,
                "broker_order_id": oid,
                "symbol": f"{plan.symbol}-EQ",
                "side": plan.side,
                "order_type": plan.order_type,
                "status": "OPEN",
                "quantity": plan.quantity,
                "filled_qty": 0.0,
                "remaining_qty": plan.quantity,
                "trigger_price": plan.stop_price,
            }
        )
        # WS ack carries real broker-confirmed trigger price (omitted for ROUTE -> REST verify).
        if plan.symbol != "NSE:ROUTE":
            self._events.append(
                {
                    "type": "ack",
                    "client_order_id": client_order_id,
                    "broker_order_id": oid,
                    "broker_status": "OPEN",
                    "accepted_order_type": plan.order_type,
                    "accepted_trigger_price": plan.stop_price,
                    "accepted_quantity": plan.quantity,
                    "pending_quantity": plan.quantity,
                    "filled_quantity": 0.0,
                    "confirmation_source": "ws_on_orders",
                }
            )
        return oid

    def cancel_order(self, bid: str) -> bool:
        self.cancelled.append(bid)
        return True

    def modify_order(self, _bid: str, _qty: float | None, _px: float | None) -> bool:
        return True

    def stream_events(self) -> tuple[dict[str, Any], ...]:
        out = tuple(self._events)
        self._events.clear()
        return out

    def on_market_price(self, _s: str, _p: float, _t: str) -> None: ...
    def reference_spread(self, _s: str) -> float | None:
        return None


class _ProviderAdapter:
    capabilities = ("candles",)

    def __init__(self, md: FyersLiveMarketData) -> None:
        self._md = md
        self._q: list[CandleEvent] = []
        self.overflow_dropped = 0
        self.last_overflow_mono: float | None = None
        self.consumer_dropped = 0
        self.last_drop_mono: float | None = None

    def open(self, _syms: tuple[str, ...], _tf: str) -> None: ...
    def feed(self, ev: CandleEvent) -> None:
        self._q.append(ev)

    def poll(self) -> tuple[CandleEvent, ...]:
        out = tuple(self._q)
        self._q.clear()
        return out

    def market_snapshot(self, sym: str) -> SymbolMarketState | None:
        return self._md.market_snapshot(sym)


def test_combined_21_stock_simulated_session(monkeypatch: Any, tmp_path: Path) -> None:
    monkeypatch.setattr("execution.runtime.session.ist_session_date", lambda: "2026-12-24")
    cal = SmartNseCalendar()
    cal._holidays = {
        "2026-12-25": HolidayRecord(
            date_iso="2026-12-25",
            name="Christmas",
            source="test",
            circular_ref="TEST",
            source_url="https://example.invalid",
            verification_status="VERIFIED",
            verified_at="2026-12-24",
        )
    }
    cal._holiday_isos = frozenset(cal._holidays)
    cal._classify_cache.clear()
    cal._year_cache.clear()
    cal._from_date = datetime.date(2025, 1, 1)
    cal._through_date = datetime.date(2027, 12, 31)

    daily: dict[str, Any] = {}
    minute: dict[Any, Any] = {}
    for i, sym in enumerate(MONITORED_21):
        pc = 100.0 + i * 10.0
        vs = f"{sym}-EQ"
        daily[vs] = [(_ep(PREV_DAY, 0, 0), pc, pc + 1.0, pc - 1.0, pc, 5000)]
        if i == 0:
            # Exact IEEE-754 boundary inside 21-stock session: 100.00 -> 100.35 / 100.45
            minute[(vs, _ep(DAY, 9, 15), _ep(DAY, 9, 44))] = _win_1m(
                DAY, 9, 15, 9, 45, base=pc, hi=100.35, lo=100.00
            )
            minute[(vs, _ep(DAY, 10, 15), _ep(DAY, 10, 44))] = _win_1m(
                DAY, 10, 15, 10, 45, base=pc, hi=pc + 0.8, lo=pc - 0.4
            )
            minute[(vs, _ep(DAY, 10, 45), _ep(DAY, 11, 14))] = _win_1m(
                DAY, 10, 45, 11, 15, base=pc, hi=100.45, lo=100.00
            )
        else:
            minute[(vs, _ep(DAY, 9, 15), _ep(DAY, 9, 44))] = _win_1m(
                DAY, 9, 15, 9, 45, base=pc, hi=pc + 1.0, lo=pc - 0.5
            )
            minute[(vs, _ep(DAY, 10, 15), _ep(DAY, 10, 44))] = _win_1m(
                DAY, 10, 15, 10, 45, base=pc, hi=pc + 0.8, lo=pc - 0.4
            )
            minute[(vs, _ep(DAY, 10, 45), _ep(DAY, 11, 14))] = _win_1m(
                DAY, 10, 45, 11, 15, base=pc - 0.5, hi=pc + 0.7, lo=pc - 1.2
            )

    broker = _CombinedBroker(daily, minute)
    sockets: list[_MockSocket] = []
    md = FyersLiveMarketData(
        app_id="APP",
        access_token="TOK",
        socket_factory=lambda **kw: sockets.append(_MockSocket(**kw)) or sockets[-1],
    )
    md.connect()
    md.subscribe(MONITORED_21, owner="live")

    pc_mgr = VerifiedPrevCloseManager(calendar=cal, cache_path=tmp_path / "pc_cache.json")
    candle_svc = ObrBrokerCandleService(calendar=cal, prev_close_manager=pc_mgr)

    sessions: dict[str, LiveSession] = {}
    providers: dict[str, _ProviderAdapter] = {}
    for sym in MONITORED_21:
        prov = _ProviderAdapter(md)
        logic = RealObrStrategy()
        logic.SUPPORTS_LIVE = True  # type: ignore[attr-defined]
        sess = LiveSession(
            SessionConfig(
                mode=ExecutionMode.LIVE,
                journal_path=str(tmp_path / f"{sym.replace(':', '_')}.jsonl"),
                memory_path=None,
                shared_account_symbols=tuple(s for s in MONITORED_21 if s != sym),
            ),
            prov,  # type: ignore[arg-type]
            RiskPolicy(),
            request_id=f"e2e-{sym}",
            tick_size_for=lambda _s: 0.05,
            obr_candle_service=candle_svc,
        )
        sess._mode = ExecutionMode.LIVE
        sess._armed = LiveArm.ARMED
        sess._broker = broker  # type: ignore[assignment]
        sess._subscribed_symbols = (sym,)
        sess._active_trading_date = DAY.isoformat()
        for st in (
            LifecycleState.VALIDATING,
            LifecycleState.WARMING_UP,
            LifecycleState.READY,
            LifecycleState.RUNNING,
        ):
            sess._lifecycle.transition(st, reason="e2e")
        ctx = StrategyContext(
            strategy_id="OBR C1C4",
            strategy_version="1",
            logic=logic,
            params=StrategyParameters({}),
            contract=StrategyRuntimeContract(
                strategy_id="OBR C1C4", strategy_version="1", instruments=(sym,)
            ),
        )
        for st in (
            LifecycleState.VALIDATING,
            LifecycleState.WARMING_UP,
            LifecycleState.READY,
            LifecycleState.RUNNING,
        ):
            ctx.lifecycle.transition(st, reason="e2e")
        sess._contexts["OBR C1C4:1"] = ctx
        sessions[sym] = sess
        providers[sym] = prov

    # 1. Pre-market Daily Close + C1/C3/C4 broker 1m verification for ALL 21 symbols
    now_1115 = datetime.datetime(2026, 12, 24, 11, 15, tzinfo=VENUE_TZ)
    snaps = {
        sym: sessions[sym].sync_obr_broker_candles(sym, now_dt=now_1115) for sym in MONITORED_21
    }
    assert all(s.status == "VERIFIED" and s.meta_pass for s in snaps.values())
    # Exact API budget: 21 daily + 21*3 (C1, C3, C4) = 84 historical calls total!
    assert broker.hist_calls == 84

    # 2. Chart subscribes, switches & unsubscribes SAGILITY-EQ during LIVE (BUG-01)
    md.subscribe(("NSE:SAGILITY-EQ",), owner="market_chart")
    md.unsubscribe(("NSE:SAGILITY-EQ",), owner="market_chart")
    assert len(sockets[0].subscribed) == 1  # zero duplicates!
    assert sockets[0].unsubscribed == []  # zero LIVE drops!

    # Connection interruption + reconnect preserves all 21 LIVE subscriptions
    if sockets[0].on_close is not None:
        sockets[0].on_close()
    md.connect()
    assert len(sockets) >= 2 and sockets[-1].subscribed

    # Fresh ticks arrive for all 21 stocks
    for i, sym in enumerate(MONITORED_21):
        pc = 100.0 + i * 10.0
        md._on_message(
            {"symbol": f"{sym}-EQ", "ltp": pc - 0.5, "last_traded_time": _ep(DAY, 11, 14, 50)}
        )
        assert md.market_snapshot(sym).price == pc - 0.5  # type: ignore[union-attr]

    # 3. Drive WAAREERTL (SL-M + partial/full fill + SL), ROUTE (REST), KEC (cancel),
    #    VIKRAN (broker reject -> no LIMIT fallback), SAGILITY (stale -> blocked)
    broker.reject_symbols.add("NSE:VIKRAN")
    for sym in ("NSE:WAAREERTL", "NSE:ROUTE", "NSE:KEC", "NSE:VIKRAN", "NSE:SAGILITY"):
        s = snaps[sym]
        sess = sessions[sym]
        prov = providers[sym]
        for idx, (wc, h, m) in enumerate(
            ((s.c1, 9, 15), (s.c3_ref, 9, 45), (s.c3_ref, 10, 15), (s.c4, 10, 45)), start=1
        ):
            assert wc is not None
            prov.feed(
                CandleEvent(
                    symbol=sym,
                    timestamp=datetime.datetime(2026, 12, 24, h, m, tzinfo=VENUE_TZ).isoformat(),
                    seq=idx,
                    source="broker_history_1m",
                    open=wc.open,
                    high=wc.high,
                    low=wc.low,
                    close=wc.close,
                    volume=wc.volume,
                    timeframe="30m",
                    is_closed=True,
                )
            )
            if sym == "NSE:SAGILITY" and idx == 4:
                # Freeze SAGILITY market state age to verify BUG-02 blocks & never emits LIMIT
                md._market_state._entries["NSE:SAGILITY-EQ"].recv_mono = time.monotonic() - 4337.5
            sess.step(_ep(DAY, h, m) + 1800)

    # WAAREERTL, ROUTE, KEC, VIKRAN placed SELL STOP_MARKET; SAGILITY blocked stale
    by_sym: dict[str, list[OrderPlan]] = {}
    for p in broker.placed:
        by_sym.setdefault(p.symbol, []).append(p)
    assert by_sym["NSE:WAAREERTL"][0].order_type == "STOP_MARKET"
    assert by_sym["NSE:ROUTE"][0].order_type == "STOP_MARKET"
    assert by_sym["NSE:KEC"][0].order_type == "STOP_MARKET"
    # VIKRAN rejected SL-M must NOT fall back to LIMIT or MARKET!
    assert [p.order_type for p in by_sym["NSE:VIKRAN"]] == ["STOP_MARKET"]
    v_recs = sessions["NSE:VIKRAN"].order_audit.all_records()
    assert len(v_recs) == 1 and v_recs[0].verification_state == VerificationState.REJECTED
    assert "NSE:SAGILITY" not in by_sym

    # KEC ref_high touch cancels pending SL-M
    kec_ord = sessions["NSE:KEC"].engine.open_orders()[0]
    sessions["NSE:KEC"]._maybe_cancel_invalidated_entry("NSE:KEC", snaps["NSE:KEC"].ref_high)
    assert kec_ord.broker_order_id in broker.cancelled

    # WAAREERTL entry partial fill -> PARTIALLY_FILLED -> remaining fill -> COMPLETED + SL
    w_ord = sessions["NSE:WAAREERTL"].engine.open_orders()[0]
    half_qty = max(1.0, float(int(w_ord.quantity // 2)))
    rem_qty = float(w_ord.quantity) - half_qty
    if rem_qty > 0.0:
        broker._events.append(
            {
                "type": "fill",
                "client_order_id": w_ord.client_order_id,
                "fill": Fill(
                    w_ord.client_order_id,
                    w_ord.broker_order_id,
                    "NSE:WAAREERTL",
                    "SELL",
                    half_qty,
                    float(w_ord.stop_price or 0.0),
                    0.0,
                    "2026-12-24T11:20:00+05:30",
                    partial=True,
                    fill_id="PF-1",
                ),
            }
        )
        sessions["NSE:WAAREERTL"]._process_broker_stream()
        w_rec_mid = sessions["NSE:WAAREERTL"].order_audit.get(w_ord.client_order_id)
        assert w_rec_mid is not None and w_rec_mid.verification_state == (
            VerificationState.PARTIALLY_FILLED
        )
        broker._events.append(
            {
                "type": "fill",
                "client_order_id": w_ord.client_order_id,
                "fill": Fill(
                    w_ord.client_order_id,
                    w_ord.broker_order_id,
                    "NSE:WAAREERTL",
                    "SELL",
                    rem_qty,
                    float(w_ord.stop_price or 0.0),
                    0.0,
                    "2026-12-24T11:20:05+05:30",
                    partial=False,
                    fill_id="PF-2",
                ),
            }
        )
    else:
        broker._events.append(
            {
                "type": "fill",
                "client_order_id": w_ord.client_order_id,
                "fill": Fill(
                    w_ord.client_order_id,
                    w_ord.broker_order_id,
                    "NSE:WAAREERTL",
                    "SELL",
                    w_ord.quantity,
                    float(w_ord.stop_price or 0.0),
                    0.0,
                    "2026-12-24T11:20:00+05:30",
                    fill_id="PF-FULL",
                ),
            }
        )
    sessions["NSE:WAAREERTL"]._process_broker_stream()
    w_sl_plans = [p for p in broker.placed if p.symbol == "NSE:WAAREERTL" and p.side == "BUY"]
    assert len(w_sl_plans) == 1 and w_sl_plans[0].order_type == "STOP_MARKET"
    w_rec = sessions["NSE:WAAREERTL"].order_audit.get(w_ord.client_order_id)
    assert w_rec is not None and w_rec.verification_state == VerificationState.COMPLETED

    # ROUTE had lost WS ack -> remains PENDING_CONFIRMATION until REST reconcile verifies it!
    r_ord = sessions["NSE:ROUTE"].engine.open_orders()[0]
    r_rec_before = sessions["NSE:ROUTE"].order_audit.get(r_ord.client_order_id)
    assert (
        r_rec_before is not None
        and r_rec_before.verification_state == VerificationState.PENDING_CONFIRMATION
    )
    sessions["NSE:ROUTE"].reconcile_truth()
    r_rec_after = sessions["NSE:ROUTE"].order_audit.get(r_ord.client_order_id)
    assert (
        r_rec_after is not None
        and r_rec_after.verification_state == VerificationState.VERIFIED_MATCH
    )

    # Mid-session restart checkpoint round-trip preserves order_audit & slm_done
    cp = sessions["NSE:WAAREERTL"].checkpoint()
    assert "order_audit" in cp
    assert cp["slm_done"] == ["NSE:WAAREERTL|2026-12-24"]

    # Daily rollover clears pinned prev_close
    sessions["NSE:WAAREERTL"]._reset_engine_for_new_day()
    w_ctx = next(iter(sessions["NSE:WAAREERTL"]._contexts.values()))
    w_eng = getattr(w_ctx.logic, "engine")  # noqa: B009
    assert w_eng.verifiedPrevDayClose is None
    md.close()
