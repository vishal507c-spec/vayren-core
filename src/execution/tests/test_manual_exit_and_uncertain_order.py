"""Scenario tests for FYERS manual exits, cancelled-vs-filled exits, and uncertain orders."""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from broker.order_tag import to_broker_tag
from broker.providers.fyers.session_adapter import FyersSessionAdapter
from broker.vocab import BrokerError, ErrorCode
from execution.models.intent import ExecutionIntent
from execution.models.order import BrokerOrder, Fill, OrderPlan, OrderState
from execution.modes import ExecutionMode, ModeGates
from execution.portfolio.ledger import PositionLedger
from execution.runtime.session import LiveSession, SessionConfig, ist_session_date
from risk import RiskPolicy
from risk.sizing import BrokerCapital, size_position
from strategy import StrategyParameters
from strategy.obr_c1c4_engine import Strategy as ObrC1C4Strategy

ALL_LIVE_GATES = ModeGates(
    live_trading_enabled=True,
    broker_live_enabled=True,
    account_confirmed=True,
    risk_limits_valid=True,
    kill_switch_off=True,
)


class _FakeFyersVenue:
    def __init__(self) -> None:
        self.net_positions: list[dict[str, Any]] = []
        self.order_book: list[dict[str, Any]] = []
        self.trade_book: list[dict[str, Any]] = []
        self.placed: list[dict[str, Any]] = []
        self.post_errors: list[Exception] = []
        self.account_id = "XV29244"
        self.seq = 0

    def get_json(self, url: str, headers: dict[str, str] | None = None) -> dict[str, Any]:
        _ = headers
        if "profile" in url:
            return {"s": "ok", "code": 200, "data": {"fy_id": self.account_id, "name": "Test"}}
        if "funds" in url:
            return {
                "s": "ok",
                "code": 200,
                "fund_limit": [
                    {"id": 10, "title": "Available Balance", "equityAmount": 50000.0},
                    {"id": 1, "title": "Total Balance", "equityAmount": 50000.0},
                ],
            }
        if "positions" in url:
            return {"s": "ok", "code": 200, "netPositions": list(self.net_positions)}
        if "tradebook" in url:
            return {"s": "ok", "code": 200, "tradeBook": list(self.trade_book)}
        if "orders" in url:
            return {"s": "ok", "code": 200, "orderBook": list(self.order_book)}
        return {"s": "ok", "code": 200}

    def post_json(
        self, url: str, payload: dict[str, Any], headers: dict[str, str] | None = None
    ) -> dict[str, Any]:
        _ = headers
        if "margin" in url:
            return {
                "s": "ok",
                "code": 200,
                "data": {"margin_avail": 50000.0, "margin_new_order": 50.0},
            }
        if self.post_errors:
            raise self.post_errors.pop(0)
        self.seq += 1
        self.placed.append(dict(payload))
        return {"s": "ok", "code": 200, "id": f"FYS-{self.seq}"}

    def put_json(
        self, url: str, payload: dict[str, Any], headers: dict[str, str] | None = None
    ) -> dict[str, Any]:
        _ = url, payload, headers
        return {"s": "ok", "code": 200}

    def delete_json(
        self, url: str, payload: dict[str, Any], headers: dict[str, str] | None = None
    ) -> dict[str, Any]:
        _ = url, headers
        bid = str(payload.get("id") or "")
        for row in self.order_book:
            if str(row.get("id")) == bid:
                row["status"] = 1
        return {"s": "ok", "code": 200, "id": bid}


def _new_session(tmp_path: Path, journal_name: str, request_id: str) -> LiveSession:
    dummy_feed: Any = SimpleNamespace(
        capabilities=("candles", "candle-close"),
        open=lambda *_a: None,
        poll=lambda: (),
    )

    def _live_obr() -> ObrC1C4Strategy:
        logic = ObrC1C4Strategy()
        logic.SUPPORTS_LIVE = True  # type: ignore[attr-defined]
        return logic

    sess = LiveSession(
        SessionConfig(
            mode=ExecutionMode.LIVE,
            gates=ALL_LIVE_GATES,
            journal_path=str(tmp_path / journal_name),
            adapter_name="fyers",
            account_id="XV29244",
            product="INTRADAY",
        ),
        dummy_feed,
        RiskPolicy(max_order_qty=100.0, max_position_qty=100.0),
        request_id=request_id,
    )
    sess.register_strategy("obr-c1c4", "1", _live_obr, StrategyParameters({}))
    return sess


def _seed_vikran_short_session(
    monkeypatch: Any,
    tmp_path: Path,
    transport: _FakeFyersVenue,
    *,
    fill_qty: float = 3.0,
) -> tuple[LiveSession, FyersSessionAdapter, Path]:
    adapter = FyersSessionAdapter(
        app_id="APP1",
        access_token="TOK1",
        transport=transport,
        enable_order_ws=False,
    )
    adapter.connect()
    monkeypatch.setattr(
        "execution.runtime.session.resolve_broker",
        lambda *_a, **_kw: (adapter, ExecutionMode.LIVE, ()),
    )
    jpath = tmp_path / "vikran_journal.jsonl"
    sess = _new_session(tmp_path, "vikran_journal.jsonl", "req-vikran")
    report = sess.start(("NSE:VIKRAN",), "30m")
    assert report.ready, report.reasons
    sess.arm("test")

    ts_iso = f"{ist_session_date()}T10:15:00+05:30"
    entry_plan = OrderPlan(
        intent_id="obr-entry-1",
        symbol="NSE:VIKRAN",
        side="SELL",
        quantity=fill_qty,
        order_type="MARKET",
        price=100.0,
    )
    bid = adapter.place_order(entry_plan, "obr-entry-1:o1")
    from execution.models.order import BrokerOrder, Fill

    tracked = BrokerOrder(
        client_order_id="obr-entry-1:o1",
        intent_id="obr-entry-1",
        symbol="NSE:VIKRAN",
        side="SELL",
        quantity=fill_qty,
        order_type="MARKET",
        broker_order_id=bid,
        session_date=ist_session_date(),
    )
    sess.engine.create(tracked)
    tracked = sess.engine.transition("obr-entry-1:o1", OrderState.VALIDATED, reason="ok")
    tracked = sess.engine.transition(
        "obr-entry-1:o1", OrderState.SUBMITTED, reason="sent", broker_order_id=bid
    )
    tracked = sess.engine.transition("obr-entry-1:o1", OrderState.ACKNOWLEDGED, reason="ack")
    sess._entry_stop_prices["obr-entry-1"] = 104.0
    sess._apply_fill(
        tracked,
        Fill(
            client_order_id="obr-entry-1:o1",
            broker_order_id=bid,
            symbol="NSE:VIKRAN",
            side="SELL",
            fill_qty=fill_qty,
            fill_price=100.0,
            commission=0.0,
            timestamp=ts_iso,
        ),
        fill_id="trade:ENTRY-1",
    )
    assert sess.ledger.position("NSE:VIKRAN").quantity == -fill_qty
    return sess, adapter, jpath


def test_vikran_manual_exit_reconciled_once_across_sync_and_restart(
    monkeypatch: Any, tmp_path: Path
) -> None:
    transport = _FakeFyersVenue()
    sess, adapter, _jpath = _seed_vikran_short_session(monkeypatch, tmp_path, transport)
    placed_before_recon = len(transport.placed)

    # Simulate user closing short -3 manually on FYERS (`orderTag="SCT"`), SL cancelled, netQty=0
    compact_day = ist_session_date().replace("-", "")
    vik_sl_cid = f"sl:NSE:VIKRAN:{compact_day}:1:o1"
    sl_ord = sess.engine.get(vik_sl_cid)
    assert sl_ord is not None
    sl_bid = str(sl_ord.broker_order_id or "FYS-2")
    transport.net_positions = [
        {"symbol": "NSE:VIKRAN-EQ", "netQty": 0, "productType": "INTRADAY", "fy_id": "XV29244"}
    ]
    transport.order_book = [
        {
            "id": "SCT-ORD-1",
            "symbol": "NSE:VIKRAN-EQ",
            "status": 2,
            "side": 1,
            "qty": 3,
            "filledQty": 3,
            "tradedPrice": 98.0,
            "productType": "INTRADAY",
            "orderTag": "SCT",
            "orderDateTime": f"{ist_session_date()} 11:05:00",
        },
        {
            "id": sl_bid,
            "symbol": "NSE:VIKRAN-EQ",
            "status": 1,  # CANCELLED, filledQty=0 confirmed at broker
            "side": 1,
            "qty": 3,
            "filledQty": 0,
            "tradedPrice": 0.0,
            "productType": "INTRADAY",
            "orderTag": f"1:{to_broker_tag(vik_sl_cid)}",
            "orderDateTime": f"{ist_session_date()} 11:05:02",
        },
    ]
    transport.trade_book = [
        {
            "tradeNumber": "FT-VIKRAN-1",
            "orderNumber": "SCT-ORD-1",
            "symbol": "NSE:VIKRAN-EQ",
            "side": 1,
            "tradedQty": 3,
            "tradePrice": 98.0,
            "productType": "INTRADAY",
            "orderTag": "SCT",
            "fy_id": "XV29244",
            "orderDateTime": f"{ist_session_date()} 11:05:00",
        }
    ]

    verdict1 = sess.reconcile_now()
    assert not verdict1.blocks_live, verdict1.verdict().reasons
    assert sess.ledger.position("NSE:VIKRAN").flat is True
    assert sess.ledger.snapshot().day_pnl == 6.0  # (100 - 98) * 3 = +6.0 realized
    assert "NSE:VIKRAN" not in sess._sl_attention
    # Never place counter BUY/SELL orders to reconcile
    assert len(transport.placed) == placed_before_recon

    # Repeated resyncs must NEVER double-count qty or P&L
    verdict2 = sess.reconcile_now()
    verdict3 = sess.reconcile_now()
    assert not verdict2.blocks_live and not verdict3.blocks_live
    assert sess.ledger.position("NSE:VIKRAN").quantity == 0.0
    assert sess.ledger.snapshot().day_pnl == 6.0

    # App restart + recover with same FYERS tradeBook must STILL avoid double counting
    cp = sess.checkpoint()
    assert "trade:FT-VIKRAN-1" in cp["recorded_fill_ids"]
    restarted = _new_session(tmp_path, "vikran_journal.jsonl", "req-vikran-restarted")
    restarted.recover(cp)
    assert restarted.reconcile_now().blocks_live is False
    assert restarted.ledger.position("NSE:VIKRAN").quantity == 0.0
    assert restarted.ledger.snapshot().day_pnl == 6.0
    assert len(transport.placed) == placed_before_recon


def test_cancelled_order_not_confused_with_manual_exit(monkeypatch: Any, tmp_path: Path) -> None:
    transport = _FakeFyersVenue()
    sess, _adapter, _ = _seed_vikran_short_session(monkeypatch, tmp_path, transport)
    transport.net_positions = []
    # Cancelled order with filledQty=0 must NEVER fold as an exit fill
    transport.order_book = [
        {
            "id": "CANC-1",
            "symbol": "NSE:VIKRAN-EQ",
            "status": 1,  # CANCELLED
            "side": 1,
            "qty": 3,
            "filledQty": 0,
            "tradedPrice": 0.0,
            "productType": "INTRADAY",
            "orderTag": "SCT",
        }
    ]
    transport.trade_book = []

    rec = sess.reconcile_now()
    assert rec.blocks_live is True
    assert sess.ledger.position("NSE:VIKRAN").quantity == -3.0


def test_account_and_product_scope_blocks_wrong_product_or_account_fill(
    monkeypatch: Any, tmp_path: Path
) -> None:
    transport = _FakeFyersVenue()
    sess, _adapter, _ = _seed_vikran_short_session(monkeypatch, tmp_path, transport)
    transport.net_positions = []
    transport.trade_book = [
        {
            "tradeNumber": "FT-WRONG-PROD",
            "orderNumber": "ORD-CNC",
            "symbol": "NSE:VIKRAN-EQ",
            "side": 1,
            "tradedQty": 3,
            "tradePrice": 98.0,
            "productType": "CNC",  # Wrong product!
            "orderTag": "SCT",
            "fy_id": "XV29244",
        },
        {
            "tradeNumber": "FT-WRONG-ACCT",
            "orderNumber": "ORD-OTHER-ACC",
            "symbol": "NSE:VIKRAN-EQ",
            "side": 1,
            "tradedQty": 3,
            "tradePrice": 98.0,
            "productType": "INTRADAY",
            "orderTag": "SCT",
            "fy_id": "OTHER99",  # Wrong account!
        },
    ]

    rec = sess.reconcile_now()
    assert rec.blocks_live is True
    assert sess.ledger.position("NSE:VIKRAN").quantity == -3.0


def test_uncertain_order_timeout_checks_tradebook_and_blocks_duplicate_resend(
    monkeypatch: Any, tmp_path: Path
) -> None:
    # Part A: FyersSessionAdapter resolves timeout via tradebook even when orderBook omits row
    transport = _FakeFyersVenue()
    adapter = FyersSessionAdapter(
        app_id="APP1", access_token="TOK1", transport=transport, enable_order_ws=False
    )
    adapter.connect()
    cid = "obr-timeout-1:o1"
    tag = to_broker_tag(cid)
    plan = OrderPlan(
        intent_id="obr-timeout-1",
        symbol="NSE:INFY",
        side="BUY",
        quantity=2.0,
        order_type="MARKET",
        price=1500.0,
    )
    transport.post_errors = [TimeoutError("read timed out")]
    transport.order_book = []
    transport.trade_book = [
        {
            "tradeNumber": "TR-TO-1",
            "orderNumber": "FY-TO-999",
            "symbol": "NSE:INFY-EQ",
            "side": 1,
            "tradedQty": 2,
            "tradePrice": 1500.0,
            "productType": "INTRADAY",
            "orderTag": f"1:{tag}",
        }
    ]
    resolved_bid = adapter.place_order(plan, cid)
    assert resolved_bid == "FY-TO-999"
    assert len(transport.placed) == 0  # Resolved from tradebook without sending second order!

    # Part B: LiveSession UNKNOWN state -> Hindi "ऑर्डर की पुष्टि बाकी", blocks resend until proven
    monkeypatch.setattr(
        "execution.runtime.session.resolve_broker",
        lambda *_a, **_kw: (adapter, ExecutionMode.LIVE, ()),
    )
    sess = _new_session(tmp_path, "unknown_journal.jsonl", "req-unknown")
    assert sess.start(("NSE:INFY",), "30m").ready
    sess.arm("test")

    # Simulate timeout where broker has NOT yet surfaced row on orderBook/tradebook
    transport.trade_book = []
    transport.order_book = []
    transport.post_errors = [
        BrokerError("network drop while submitting", code=ErrorCode.NETWORK_ERROR)
    ]

    now = time.time()
    verdict = size_position(
        broker_capital=BrokerCapital(available=500_000.0, fetched_epoch=now, source="broker"),
        entry_price=1500.0,
        stop_price=1490.0,
        now_epoch=now,
    )
    assert verdict.ready, verdict.reason
    sess._sized_risk["uncertain-1"] = verdict

    intent1 = ExecutionIntent(
        intent_id="uncertain-1",
        strategy_id="obr-c1c4",
        strategy_version="1",
        signal_id="sig-1",
        timestamp=f"{ist_session_date()}T10:20:00+05:30",
        event_seq=1,
        symbol="NSE:INFY",
        side="BUY",
        target_position_qty=2.0,
        quantity=2.0,
        reason="entry",
    )
    plan1 = OrderPlan(
        intent_id="uncertain-1",
        symbol="NSE:INFY",
        side="BUY",
        quantity=2.0,
        order_type="MARKET",
        price=1500.0,
    )
    sess._submit(intent1, plan1, now_epoch=1700000000.0)
    tracked = sess.engine.get("uncertain-1:o1")
    assert tracked is not None and tracked.state == OrderState.UNKNOWN
    assert "uncertain-1:o1" in sess.uncertain_orders
    assert "ऑर्डर की पुष्टि बाकी" in sess.uncertain_orders["uncertain-1:o1"]["message"]

    # Automatic retry / second order MUST be refused with exact Hindi+cause message
    sess._sized_risk["uncertain-retry"] = verdict
    blocked = sess._pre_order_checks(
        ExecutionIntent(
            intent_id="uncertain-retry",
            strategy_id="obr-c1c4",
            strategy_version="1",
            signal_id="sig-2",
            timestamp=f"{ist_session_date()}T10:21:00+05:30",
            event_seq=2,
            symbol="NSE:INFY",
            side="BUY",
            target_position_qty=2.0,
            quantity=2.0,
            reason="retry",
        ),
        OrderPlan(
            intent_id="uncertain-retry",
            symbol="NSE:INFY",
            side="BUY",
            quantity=2.0,
            order_type="MARKET",
            price=1500.0,
        ),
    )
    assert blocked is not None
    assert blocked[0] == "ORDER_BLOCKED"
    assert "ऑर्डर की पुष्टि बाकी" in blocked[1]

    # Reconcile while broker still shows nothing -> stays UNKNOWN and BLOCKED
    rec_unproven = sess.reconcile_now()
    assert rec_unproven.blocks_live is True
    assert sess.engine.get("uncertain-1:o1").state == OrderState.UNKNOWN  # type: ignore[union-attr]

    # Later broker reveals the fill in tradeBook (and position +2) -> folds once cleanly!
    retry_tag = to_broker_tag("uncertain-1:o1")
    transport.net_positions = [
        {"symbol": "NSE:INFY-EQ", "netQty": 2, "productType": "INTRADAY", "fy_id": "XV29244"}
    ]
    transport.trade_book = [
        {
            "tradeNumber": "TR-LATE-1",
            "orderNumber": "FY-LATE-1",
            "symbol": "NSE:INFY-EQ",
            "side": 1,
            "tradedQty": 2,
            "tradePrice": 1500.0,
            "productType": "INTRADAY",
            "orderTag": f"1:{retry_tag}",
            "fy_id": "XV29244",
        }
    ]
    rec_resolved = sess.reconcile_now()
    assert sess.engine.get("uncertain-1:o1").state == OrderState.FILLED  # type: ignore[union-attr]
    assert sess.ledger.position("NSE:INFY").quantity == 2.0
    assert sess.uncertain_orders == {}
    _ = rec_resolved


def test_ledger_idempotent_fill_id_dedup() -> None:
    from execution.models.order import Fill

    ledger = PositionLedger(100_000.0)
    fill = Fill(
        client_order_id="c1",
        broker_order_id="b1",
        symbol="NSE:VIKRAN",
        side="BUY",
        fill_qty=3.0,
        fill_price=98.0,
        commission=0.0,
        timestamp="2026-12-01T10:00:00+05:30",
    )
    ledger.apply_fill(Fill("c0", "b0", "NSE:VIKRAN", "SELL", 3.0, 100.0, 0.0, "t0"), fill_id="F0")
    pos1 = ledger.apply_fill(fill, fill_id="FT-1")
    pos2 = ledger.apply_fill(fill, fill_id="FT-1")
    assert pos1.quantity == 0.0
    assert pos2.quantity == 0.0
    assert ledger.snapshot().day_pnl == 6.0


def _seed_multi_symbol_short_session(
    monkeypatch: Any,
    tmp_path: Path,
    transport: _FakeFyersVenue,
    entries: dict[str, tuple[float, float, float]],
    *,
    journal_name: str = "dec1_journal.jsonl",
) -> tuple[LiveSession, FyersSessionAdapter, Path]:
    """Seed one multi-symbol short LIVE session with protective SLs."""
    adapter = FyersSessionAdapter(
        app_id="APP1",
        access_token="TOK1",
        transport=transport,
        enable_order_ws=False,
    )
    adapter.connect()
    monkeypatch.setattr(
        "execution.runtime.session.resolve_broker",
        lambda *_a, **_kw: (adapter, ExecutionMode.LIVE, ()),
    )
    jpath = tmp_path / journal_name
    sess = _new_session(tmp_path, journal_name, f"req-{journal_name}")
    syms = tuple(entries.keys())
    report = sess.start(syms, "30m")
    assert report.ready, report.reasons
    sess.arm("operator")
    ts_iso = f"{ist_session_date()}T10:00:00+05:30"
    for idx, (sym, (qty, entry_px, stop_px)) in enumerate(entries.items(), start=1):
        intent = f"obr-entry-{idx}"
        cid = f"{intent}:o1"
        bid = f"FY-ENT-{idx}"
        ord_obj = BrokerOrder(
            client_order_id=cid,
            intent_id=intent,
            symbol=sym,
            side="SELL",
            quantity=qty,
            session_date=ist_session_date(),
        )
        sess.engine.create(ord_obj)
        sess.engine.transition(cid, OrderState.VALIDATED, reason="ok")
        sess.engine.transition(cid, OrderState.SUBMITTED, reason="sent", broker_order_id=bid)
        tracked = sess.engine.transition(cid, OrderState.ACKNOWLEDGED, reason="ack")
        sess._entry_stop_prices[intent] = stop_px
        sess._apply_fill(
            tracked,
            Fill(
                client_order_id=cid,
                broker_order_id=bid,
                symbol=sym,
                side="SELL",
                fill_qty=qty,
                fill_price=entry_px,
                commission=0.0,
                timestamp=ts_iso,
            ),
            fill_id=f"trade:ENT-{idx}",
        )
    return sess, adapter, jpath


def test_dec1_three_symbol_exits_and_sl_cancels_heal_to_zero(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """Dec 1 incident: VIKRAN -3, DCW -1, SAGILITY -1 external exits + 3 cancelled SLs."""
    transport = _FakeFyersVenue()
    entries = {
        "NSE:VIKRAN": (3.0, 100.0, 104.0),
        "NSE:DCW": (1.0, 50.0, 53.0),
        "NSE:SAGILITY": (1.0, 40.0, 42.0),
    }
    sess, _adapter, _ = _seed_multi_symbol_short_session(monkeypatch, tmp_path, transport, entries)
    placed_before = len(transport.placed)

    # Fresh FYERS adapter (simulating empty _seen_client_ids / hashed orderTag recovery)
    fresh_adapter = FyersSessionAdapter(
        app_id="APP1",
        access_token="TOK1",
        transport=transport,
        enable_order_ws=False,
    )
    fresh_adapter.connect()
    sess.update_broker(fresh_adapter)

    today = ist_session_date()
    transport.net_positions = [
        {"symbol": "NSE:VIKRAN-EQ", "netQty": 0, "productType": "INTRADAY", "fy_id": "XV29244"},
        {"symbol": "NSE:DCW-EQ", "netQty": 0, "productType": "INTRADAY", "fy_id": "XV29244"},
        {"symbol": "NSE:SAGILITY-EQ", "netQty": 0, "productType": "INTRADAY", "fy_id": "XV29244"},
    ]
    sl_orders = []
    compact_day = today.replace("-", "")
    for idx, sym in enumerate(entries.keys(), start=1):
        sl_cid = f"sl:{sym}:{compact_day}:{idx}:o1"
        sl_ord = sess.engine.get(sl_cid)
        assert sl_ord is not None
        sl_orders.append(
            {
                "id": str(sl_ord.broker_order_id),
                "symbol": f"{sym}-EQ",
                "status": 1,  # CANCELLED, filledQty=0
                "side": 1,
                "qty": int(sl_ord.quantity),
                "filledQty": 0,
                "tradedPrice": 0.0,
                "productType": "INTRADAY",
                "orderTag": f"1:{to_broker_tag(sl_cid)}",
                "orderDateTime": f"{today} 11:20:0{idx}",
            }
        )
    transport.order_book = [
        {
            "id": "SCT-VIK-1",
            "symbol": "NSE:VIKRAN-EQ",
            "status": 2,
            "side": 1,
            "qty": 3,
            "filledQty": 3,
            "tradedPrice": 98.0,
            "productType": "INTRADAY",
            "orderTag": "SCT",
            "orderDateTime": f"{today} 11:19:00",
        },
        {
            "id": "SCT-DCW-1",
            "symbol": "NSE:DCW-EQ",
            "status": 2,
            "side": 1,
            "qty": 1,
            "filledQty": 1,
            "tradedPrice": 48.0,
            "productType": "INTRADAY",
            "orderTag": "SCT",
            "orderDateTime": f"{today} 11:19:10",
        },
        {
            "id": "SCT-SAG-1",
            "symbol": "NSE:SAGILITY-EQ",
            "status": 2,
            "side": 1,
            "qty": 1,
            "filledQty": 1,
            "tradedPrice": 39.0,
            "productType": "INTRADAY",
            "orderTag": "SCT",
            "orderDateTime": f"{today} 11:19:20",
        },
        *sl_orders,
    ]
    transport.trade_book = [
        {
            "tradeNumber": "FT-VIK-1",
            "orderNumber": "SCT-VIK-1",
            "symbol": "NSE:VIKRAN-EQ",
            "side": 1,
            "tradedQty": 3,
            "tradePrice": 98.0,
            "productType": "INTRADAY",
            "orderTag": "SCT",
            "fy_id": "XV29244",
            "orderDateTime": f"{today} 11:19:00",
        },
        {
            "tradeNumber": "FT-DCW-1",
            "orderNumber": "SCT-DCW-1",
            "symbol": "NSE:DCW-EQ",
            "side": 1,
            "tradedQty": 1,
            "tradePrice": 48.0,
            "productType": "INTRADAY",
            "orderTag": "SCT",
            "fy_id": "XV29244",
            "orderDateTime": f"{today} 11:19:10",
        },
        {
            "tradeNumber": "FT-SAG-1",
            "orderNumber": "SCT-SAG-1",
            "symbol": "NSE:SAGILITY-EQ",
            "side": 1,
            "tradedQty": 1,
            "tradePrice": 39.0,
            "productType": "INTRADAY",
            "orderTag": "SCT",
            "fy_id": "XV29244",
            "orderDateTime": f"{today} 11:19:20",
        },
    ]

    # Read-only reconcile_truth NEVER places or cancels orders
    verdict = sess.reconcile_truth()
    assert not verdict.blocks_live, verdict.verdict().reasons
    for idx, sym in enumerate(entries.keys(), start=1):
        assert sess.ledger.position(sym).quantity == 0.0
        sl_ord = sess.engine.get(f"sl:{sym}:{compact_day}:{idx}:o1")
        assert sl_ord is not None and sl_ord.state == OrderState.CANCELLED
        assert sl_ord.filled_qty == 0.0
    assert sess.engine.open_orders() == ()
    assert sess.ledger.snapshot().day_pnl == 9.0  # (100-98)*3 + (50-48)*1 + (40-39)*1 = 6+2+1
    assert len(transport.placed) == placed_before


def test_dcw_flat_sl_never_assumed_cancelled_without_proof(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """Position == 0 alone must NEVER mark an unconfirmed SL as CANCELLED."""
    transport = _FakeFyersVenue()
    entries = {"NSE:DCW": (1.0, 50.0, 53.0)}
    sess, _adapter, _ = _seed_multi_symbol_short_session(
        monkeypatch, tmp_path, transport, entries, journal_name="dcw_noproof.jsonl"
    )
    today = ist_session_date()
    dcw_sl_cid = f"sl:NSE:DCW:{today.replace('-', '')}:1:o1"
    transport.net_positions = [
        {"symbol": "NSE:DCW-EQ", "netQty": 0, "productType": "INTRADAY", "fy_id": "XV29244"}
    ]
    # External exit confirmed, but DCW SL row missing/unconfirmed from orderBook
    transport.order_book = [
        {
            "id": "SCT-DCW-ONLY",
            "symbol": "NSE:DCW-EQ",
            "status": 2,
            "side": 1,
            "qty": 1,
            "filledQty": 1,
            "tradedPrice": 48.0,
            "productType": "INTRADAY",
            "orderTag": "SCT",
            "orderDateTime": f"{today} 11:19:10",
        }
    ]
    transport.trade_book = [
        {
            "tradeNumber": "FT-DCW-ONLY",
            "orderNumber": "SCT-DCW-ONLY",
            "symbol": "NSE:DCW-EQ",
            "side": 1,
            "tradedQty": 1,
            "tradePrice": 48.0,
            "productType": "INTRADAY",
            "orderTag": "SCT",
            "fy_id": "XV29244",
            "orderDateTime": f"{today} 11:19:10",
        }
    ]
    verdict = sess.reconcile_truth()
    assert sess.ledger.position("NSE:DCW").quantity == 0.0
    sl_ord = sess.engine.get(dcw_sl_cid)
    assert sl_ord is not None and sl_ord.state != OrderState.CANCELLED
    assert verdict.blocks_live is True
    joined_reasons = " ".join(verdict.verdict().reasons)
    assert dcw_sl_cid in joined_reasons
    assert "पुष्टि बाकी" in joined_reasons


def test_replay_twice_and_shuffled_order_produces_identical_state(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """Replaying same Dec 1 events twice and in reversed order yields identical final state."""
    results: list[tuple[dict[str, float], dict[str, str], float]] = []
    for run_idx, reverse_rows in enumerate((False, True)):
        transport = _FakeFyersVenue()
        entries = {
            "NSE:VIKRAN": (3.0, 100.0, 104.0),
            "NSE:DCW": (1.0, 50.0, 53.0),
            "NSE:SAGILITY": (1.0, 40.0, 42.0),
        }
        sess, _adapter, _ = _seed_multi_symbol_short_session(
            monkeypatch,
            tmp_path,
            transport,
            entries,
            journal_name=f"perm_{run_idx}.jsonl",
        )
        today = ist_session_date()
        order_rows = [
            {
                "id": "SCT-VIK-1",
                "symbol": "NSE:VIKRAN-EQ",
                "status": 2,
                "side": 1,
                "qty": 3,
                "filledQty": 3,
                "tradedPrice": 98.0,
                "productType": "INTRADAY",
                "orderTag": "SCT",
                "orderDateTime": f"{today} 11:19:00",
            },
            {
                "id": "SCT-DCW-1",
                "symbol": "NSE:DCW-EQ",
                "status": 2,
                "side": 1,
                "qty": 1,
                "filledQty": 1,
                "tradedPrice": 48.0,
                "productType": "INTRADAY",
                "orderTag": "SCT",
                "orderDateTime": f"{today} 11:19:10",
            },
            {
                "id": "SCT-SAG-1",
                "symbol": "NSE:SAGILITY-EQ",
                "status": 2,
                "side": 1,
                "qty": 1,
                "filledQty": 1,
                "tradedPrice": 39.0,
                "productType": "INTRADAY",
                "orderTag": "SCT",
                "orderDateTime": f"{today} 11:19:20",
            },
        ]
        for idx, sym in enumerate(entries.keys(), start=1):
            sl_cid = f"sl:{sym}:{today.replace('-', '')}:{idx}:o1"
            sl_ord = sess.engine.get(sl_cid)
            assert sl_ord is not None
            order_rows.append(
                {
                    "id": str(sl_ord.broker_order_id),
                    "symbol": f"{sym}-EQ",
                    "status": 1,
                    "side": 1,
                    "qty": int(sl_ord.quantity),
                    "filledQty": 0,
                    "tradedPrice": 0.0,
                    "productType": "INTRADAY",
                    "orderTag": f"1:{to_broker_tag(sl_cid)}",
                    "orderDateTime": f"{today} 11:20:0{idx}",
                }
            )
        trade_rows = [
            {
                "tradeNumber": "FT-VIK-1",
                "orderNumber": "SCT-VIK-1",
                "symbol": "NSE:VIKRAN-EQ",
                "side": 1,
                "tradedQty": 3,
                "tradePrice": 98.0,
                "productType": "INTRADAY",
                "orderTag": "SCT",
                "fy_id": "XV29244",
                "orderDateTime": f"{today} 11:19:00",
            },
            {
                "tradeNumber": "FT-DCW-1",
                "orderNumber": "SCT-DCW-1",
                "symbol": "NSE:DCW-EQ",
                "side": 1,
                "tradedQty": 1,
                "tradePrice": 48.0,
                "productType": "INTRADAY",
                "orderTag": "SCT",
                "fy_id": "XV29244",
                "orderDateTime": f"{today} 11:19:10",
            },
            {
                "tradeNumber": "FT-SAG-1",
                "orderNumber": "SCT-SAG-1",
                "symbol": "NSE:SAGILITY-EQ",
                "side": 1,
                "tradedQty": 1,
                "tradePrice": 39.0,
                "productType": "INTRADAY",
                "orderTag": "SCT",
                "fy_id": "XV29244",
                "orderDateTime": f"{today} 11:19:20",
            },
        ]
        if reverse_rows:
            order_rows.reverse()
            trade_rows.reverse()
        transport.net_positions = []
        transport.order_book = order_rows
        transport.trade_book = trade_rows

        v1 = sess.reconcile_truth()
        v2 = sess.reconcile_truth()
        assert not v1.blocks_live and not v2.blocks_live
        pos_map = {sym: sess.ledger.position(sym).quantity for sym in entries}
        ord_map = {
            o.client_order_id: o.state.value
            for o in sorted(sess.engine._orders.values(), key=lambda x: x.client_order_id)
        }
        results.append((pos_map, ord_map, sess.ledger.snapshot().day_pnl))

    assert results[0] == results[1]
    assert results[0][0] == {"NSE:VIKRAN": 0.0, "NSE:DCW": 0.0, "NSE:SAGILITY": 0.0}
    assert results[0][2] == 9.0


def test_crash_between_fill_and_checkpoint_save_next_day_recovery(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """Next-day reopen rebuilds from preserved journal proof; incomplete proof blocks."""
    day1 = "2026-12-01"
    day2 = "2026-12-02"
    monkeypatch.setattr("execution.runtime.session.ist_session_date", lambda: day1)
    transport = _FakeFyersVenue()
    sess, _adapter, _jpath = _seed_vikran_short_session(monkeypatch, tmp_path, transport)
    stale_checkpoint = sess.checkpoint()
    # App crashed after writing FYERS exit fill & SL cancel to journal, BEFORE saving checkpoint
    sess.journal.record(
        "MANUAL_BROKER_EXIT_RECORDED",
        timestamp=f"{day1}T11:05:00+05:30",
        symbol="NSE:VIKRAN",
        fill_id="trade:FT-VIK-CRASH",
        broker_order_id="SCT-CRASH",
        side="BUY",
        fill_qty=3.0,
        fill_price=98.0,
    )
    day1_sl_cid = f"sl:NSE:VIKRAN:{day1.replace('-', '')}:1:o1"
    sess.journal.record(
        "SL_CANCELLED",
        timestamp=f"{day1}T11:05:01+05:30",
        symbol="NSE:VIKRAN",
        client_order_id=day1_sl_cid,
        reason="confirmed before crash",
    )

    # Next day opens with empty FYERS day-2 orderBook
    monkeypatch.setattr("execution.runtime.session.ist_session_date", lambda: day2)
    transport.net_positions = []
    transport.order_book = []
    transport.trade_book = []
    fresh_adapter = FyersSessionAdapter(
        app_id="APP1", access_token="TOK1", transport=transport, enable_order_ws=False
    )
    fresh_adapter.connect()
    monkeypatch.setattr(
        "execution.runtime.session.resolve_broker",
        lambda *_a, **_kw: (fresh_adapter, ExecutionMode.LIVE, ()),
    )

    reopened = _new_session(tmp_path, "vikran_journal.jsonl", "req-day2-ok")
    reopened.recover(stale_checkpoint)
    assert reopened.ledger.position("NSE:VIKRAN").quantity == 0.0
    assert reopened.ledger.snapshot().day_pnl == 6.0
    sl_ord = reopened.engine.get(day1_sl_cid)
    assert sl_ord is not None and sl_ord.state == OrderState.CANCELLED
    verdict_ok = reopened.reconcile_truth(fresh_adapter)
    assert not verdict_ok.blocks_live, verdict_ok.verdict().reasons

    # Part B: incomplete proof (no journal exit/cancel proof preserved before crash) -> BLOCKED
    incomplete = _new_session(tmp_path, "empty_incomplete_journal.jsonl", "req-day2-missing")
    incomplete.recover(stale_checkpoint)
    incomplete.update_broker(fresh_adapter)
    verdict_missing = incomplete.reconcile_truth(fresh_adapter)
    assert verdict_missing.blocks_live is True
    missing_text = " ".join(verdict_missing.verdict().reasons)
    assert day1 in missing_text
    assert day1_sl_cid in missing_text or "NSE:VIKRAN" in missing_text


def test_sl_partial_fill_one_of_three_then_cancel_and_late_working_ignored(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """3-share SL fills 1 share, remaining 2 cancel -> 1 once, -2 remaining, late ACK ignored."""
    transport = _FakeFyersVenue()
    sess, adapter, _ = _seed_vikran_short_session(monkeypatch, tmp_path, transport, fill_qty=3.0)
    today = ist_session_date()
    sl_cid = f"sl:NSE:VIKRAN:{today.replace('-', '')}:1:o1"
    sl_ord = sess.engine.get(sl_cid)
    assert sl_ord is not None
    sl_bid = str(sl_ord.broker_order_id or "FYS-2")

    # Step 1: 1 share of SL fills then rest cancelled (reported by REST CANCELLED + filledQty=1)
    transport.net_positions = [
        {"symbol": "NSE:VIKRAN-EQ", "netQty": -2, "productType": "INTRADAY", "fy_id": "XV29244"}
    ]
    transport.order_book = [
        {
            "id": sl_bid,
            "symbol": "NSE:VIKRAN-EQ",
            "status": 1,  # CANCELLED after 1-share fill
            "side": 1,
            "qty": 3,
            "filledQty": 1,
            "tradedPrice": 104.0,
            "productType": "INTRADAY",
            "orderTag": f"1:{to_broker_tag(sl_cid)}",
            "orderDateTime": f"{today} 11:30:00",
        }
    ]
    transport.trade_book = [
        {
            "tradeNumber": "FT-SL-PART-1",
            "orderNumber": sl_bid,
            "symbol": "NSE:VIKRAN-EQ",
            "side": 1,
            "tradedQty": 1,
            "tradePrice": 104.0,
            "productType": "INTRADAY",
            "orderTag": f"1:{to_broker_tag(sl_cid)}",
            "fy_id": "XV29244",
            "orderDateTime": f"{today} 11:30:00",
        }
    ]

    v1 = sess.reconcile_truth()
    v2 = sess.reconcile_truth()  # idempotency check
    assert not v1.blocks_live and not v2.blocks_live
    updated_sl = sess.engine.get(sl_cid)
    assert updated_sl is not None
    assert updated_sl.state == OrderState.CANCELLED
    assert updated_sl.filled_qty == 1.0
    assert sess.ledger.position("NSE:VIKRAN").quantity == -2.0
    assert sess.ledger.snapshot().day_pnl == -4.0  # (100 - 104) * 1 = -4.0
    assert sess._stop_protection["NSE:VIKRAN"]["state"] == "PARTIALLY_FILLED_UNPROTECTED"
    assert "NSE:VIKRAN" in sess._sl_attention

    # Step 2: Late old WORKING WS frame must NEVER reactivate confirmed CANCELLED SL
    adapter._on_ws_orders(
        {
            "orders": {
                "id": sl_bid,
                "status": 6,  # PENDING / WORKING
                "filledQty": 0,
                "symbol": "NSE:VIKRAN-EQ",
                "orderTag": f"1:{to_broker_tag(sl_cid)}",
            }
        }
    )
    events = adapter.stream_events()
    assert not any(ev.get("type") == "ack" for ev in events)
    sess._dispatch_broker_event(
        {"type": "ack", "client_order_id": sl_cid, "broker_order_id": sl_bid}
    )
    assert sess.engine.get(sl_cid).state == OrderState.CANCELLED  # type: ignore[union-attr]

    # Step 3: Lost response resend -> if already FILLED on FYERS, place_order adopts (POST == 0)
    fresh = FyersSessionAdapter(
        app_id="APP1", access_token="TOK1", transport=transport, enable_order_ws=False
    )
    fresh.connect()
    retry_cid = "obr-lost-resp:o1"
    transport.order_book = [
        {
            "id": "FY-FILLED-FIRST",
            "symbol": "NSE:VIKRAN-EQ",
            "status": 2,
            "side": 1,
            "qty": 1,
            "filledQty": 1,
            "tradedPrice": 100.0,
            "productType": "INTRADAY",
            "orderTag": f"1:{to_broker_tag(retry_cid)}",
        }
    ]
    posted_before = len(transport.placed)
    adopted_bid = fresh.place_order(
        OrderPlan(
            intent_id="obr-lost-resp",
            symbol="NSE:VIKRAN",
            side="BUY",
            quantity=1.0,
            order_type="MARKET",
            price=100.0,
        ),
        client_order_id=retry_cid,
    )
    assert adopted_bid == "FY-FILLED-FIRST"
    assert len(transport.placed) == posted_before


def test_fyers_partial_response_midcheck_and_ambiguous_two_strategy_exit(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """Incomplete payload blocks; ambiguous 2-strategy exit preserves real qty & blocks."""

    # Part A: Incomplete / partial FYERS payload must NEVER look like empty synced account
    class _PartialTransport(_FakeFyersVenue):
        def __init__(self) -> None:
            super().__init__()
            self.return_partial = False

        def get_json(self, url: str, headers: dict[str, str] | None = None) -> dict[str, Any]:
            if self.return_partial and "orders" in url:
                return {"s": "partial", "orderBook": [], "partial": True}
            return super().get_json(url, headers)

    pt = _PartialTransport()
    sess_p, _pad, _ = _seed_vikran_short_session(monkeypatch, tmp_path, pt, fill_qty=3.0)
    pt.return_partial = True
    verdict_partial = sess_p.reconcile_truth()
    assert verdict_partial.blocks_live is True
    assert "incomplete" in " ".join(verdict_partial.verdict().reasons).lower()

    # Part B: Mid-check new fill triggers immediate re-check before finalizing
    transport = _FakeFyersVenue()
    sess_m, adapter_m, _ = _seed_vikran_short_session(
        monkeypatch, tmp_path, transport, fill_qty=3.0
    )
    today = ist_session_date()
    mid_sl_cid = f"sl:NSE:VIKRAN:{today.replace('-', '')}:1:o1"
    sl_ord = sess_m.engine.get(mid_sl_cid)
    assert sl_ord is not None
    sl_bid = str(sl_ord.broker_order_id or "FYS-2")
    orig_snapshot = adapter_m.reconciliation_snapshot
    snap_calls = {"n": 0}

    def _racy_snapshot() -> tuple[list[dict[str, Any]], ...]:
        snap_calls["n"] += 1
        if snap_calls["n"] == 1:
            # New fill settles while the first reconciliation check is in flight
            transport.net_positions = []
            transport.order_book = [
                {
                    "id": sl_bid,
                    "symbol": "NSE:VIKRAN-EQ",
                    "status": 1,
                    "side": 1,
                    "qty": 3,
                    "filledQty": 0,
                    "productType": "INTRADAY",
                    "orderTag": f"1:{to_broker_tag(mid_sl_cid)}",
                }
            ]
            transport.trade_book = [
                {
                    "tradeNumber": "FT-MIDCHECK-1",
                    "orderNumber": "SCT-MID",
                    "symbol": "NSE:VIKRAN-EQ",
                    "side": 1,
                    "tradedQty": 3,
                    "tradePrice": 98.0,
                    "productType": "INTRADAY",
                    "orderTag": "SCT",
                    "fy_id": "XV29244",
                    "orderDateTime": f"{today} 11:45:00",
                }
            ]
            adapter_m._order_ws_messages_received += 1
            return ([{"symbol": "NSE:VIKRAN-EQ", "netQty": -3, "productType": "INTRADAY"}], [], [])
        return orig_snapshot()

    adapter_m.reconciliation_snapshot = _racy_snapshot  # type: ignore[method-assign]
    v_mid = sess_m.reconcile_truth()
    assert snap_calls["n"] == 2
    assert not v_mid.blocks_live
    assert sess_m.ledger.position("NSE:VIKRAN").quantity == 0.0
    assert sess_m.ledger.snapshot().day_pnl == 6.0

    # Part C: Two strategies open on same symbol -> unattributed exit preserves real qty & blocks
    t2 = _FakeFyersVenue()
    adapter2 = FyersSessionAdapter(
        app_id="APP1", access_token="TOK1", transport=t2, enable_order_ws=False
    )
    adapter2.connect()
    monkeypatch.setattr(
        "execution.runtime.session.resolve_broker",
        lambda *_a, **_kw: (adapter2, ExecutionMode.LIVE, ()),
    )
    s2 = _new_session(tmp_path, "two_strat.jsonl", "req-two-strat")

    def _live_strat_b() -> ObrC1C4Strategy:
        logic = ObrC1C4Strategy()
        logic.SUPPORTS_LIVE = True  # type: ignore[attr-defined]
        return logic

    s2.register_strategy(
        "strat-b",
        "1",
        _live_strat_b,
        StrategyParameters({}),
    )
    assert s2.start(("NSE:VIKRAN",), "30m").ready
    s2.arm("operator")
    for idx, (sid, qty, px) in enumerate(
        (("obr-c1c4", 2.0, 100.0), ("strat-b", 1.0, 101.0)), start=1
    ):
        intent = f"{sid}:i{idx}"
        cid = f"{intent}:o1"
        o = BrokerOrder(
            client_order_id=cid,
            intent_id=intent,
            symbol="NSE:VIKRAN",
            side="SELL",
            quantity=qty,
            session_date=today,
        )
        s2.engine.create(o)
        s2.engine.transition(cid, OrderState.VALIDATED, reason="ok")
        s2.engine.transition(
            cid, OrderState.SUBMITTED, reason="sent", broker_order_id=f"FY-2S-{idx}"
        )
        tr = s2.engine.transition(cid, OrderState.ACKNOWLEDGED, reason="ack")
        s2._entry_stop_prices[intent] = 105.0
        s2._apply_fill(
            tr,
            Fill(
                cid, f"FY-2S-{idx}", "NSE:VIKRAN", "SELL", qty, px, 0.0, f"{today}T10:00:00+05:30"
            ),
            fill_id=f"trade:2S-ENT-{idx}",
        )
    assert s2.ledger.position("NSE:VIKRAN").quantity == -3.0
    placed_before = len(t2.placed)
    # External BUY 1 happens on FYERS without identifying strat-a vs strat-b
    compact_today = today.replace("-", "")
    sl_existing = s2.engine.get(f"sl:NSE:VIKRAN:{compact_today}:1:o1") or s2.engine.get(
        f"sl:NSE:VIKRAN:{compact_today}:2:o1"
    )
    sl_bid2 = str(sl_existing.broker_order_id or "") if sl_existing else ""
    t2.net_positions = [
        {"symbol": "NSE:VIKRAN-EQ", "netQty": -2, "productType": "INTRADAY", "fy_id": "XV29244"}
    ]
    t2.order_book = (
        [
            {
                "id": sl_bid2,
                "symbol": "NSE:VIKRAN-EQ",
                "status": 6,
                "side": 1,
                "qty": 3,
                "filledQty": 0,
                "productType": "INTRADAY",
                "orderTag": f"1:{to_broker_tag(sl_existing.client_order_id)}",
            }
        ]
        if sl_existing
        else []
    )
    t2.trade_book = [
        {
            "tradeNumber": "FT-2S-AMBIG-1",
            "orderNumber": "SCT-2S-1",
            "symbol": "NSE:VIKRAN-EQ",
            "side": 1,
            "tradedQty": 1,
            "tradePrice": 98.0,
            "productType": "INTRADAY",
            "orderTag": "SCT",
            "fy_id": "XV29244",
            "orderDateTime": f"{today} 12:00:00",
        }
    ]
    v_ambig = s2.reconcile_truth()
    assert v_ambig.blocks_live is True  # NEVER fake SYNCED
    assert s2.ledger.position("NSE:VIKRAN").quantity == -2.0  # Real account qty shown!
    assert "NSE:VIKRAN" in s2._pending_strategy_attributions
    # Individual strategy P&Ls must NOT be guessed or corrupted
    assert s2._strategy_positions["NSE:VIKRAN"]["obr-c1c4"]["realized_pnl"] == 0.0
    assert s2._strategy_positions["NSE:VIKRAN"]["strat-b"]["realized_pnl"] == 0.0
    assert len(t2.placed) == placed_before  # ZERO counter orders placed!


def test_submit_empty_broker_id_marks_order_unknown(monkeypatch: Any, tmp_path: Path) -> None:
    """Missing/empty broker order id on submit must mark OrderState.UNKNOWN cleanly."""
    empty_bid_broker = SimpleNamespace(
        name="stub",
        connected=True,
        account_id="XV29244",
        capabilities=("orders.market", "account.positions", "account.open_orders"),
        positions=lambda: [],
        open_orders=lambda: [],
        trades=lambda: [],
        funds=lambda: {"available": 500_000.0},
        health=lambda: (True, "ok"),
        place_order=lambda *_a, **_kw: "",
    )
    monkeypatch.setattr(
        "execution.runtime.session.resolve_broker",
        lambda *_a, **_kw: (empty_bid_broker, ExecutionMode.LIVE, ()),
    )
    sess = _new_session(tmp_path, "empty_bid.jsonl", "req-empty-bid")
    assert sess.start(("NSE:VIKRAN",), "30m").ready
    sess.arm("operator")
    now = time.time()
    verdict = size_position(
        broker_capital=BrokerCapital(available=500_000.0, fetched_epoch=now, source="broker"),
        entry_price=100.0,
        stop_price=98.0,
        now_epoch=now,
    )
    assert verdict.ready, verdict.reason
    sess._sized_risk["empty-bid-1"] = verdict
    intent = ExecutionIntent(
        intent_id="empty-bid-1",
        signal_id="sig-empty-bid",
        strategy_id="obr-c1c4",
        strategy_version="1",
        symbol="NSE:VIKRAN",
        side="BUY",
        target_position_qty=2.0,
        quantity=2.0,
        reason="entry",
        timestamp=f"{ist_session_date()}T10:00:00+05:30",
        event_seq=1,
    )
    plan = OrderPlan(
        intent_id="empty-bid-1",
        symbol="NSE:VIKRAN",
        side="BUY",
        quantity=2.0,
        order_type="MARKET",
        price=100.0,
    )
    sess._submit(intent, plan, now)
    ord_obj = sess.engine.get("empty-bid-1:o1")
    assert ord_obj is not None and ord_obj.state == OrderState.UNKNOWN
    assert "empty-bid-1:o1" in sess.uncertain_orders
    assert sess.reconcile_truth().blocks_live is True


def test_large_journal_binary_tail_recovery_and_read_only_mode(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """Large multi-month journals recover tail fills fast without disk writes in read-only mode."""
    day1 = "2026-12-01"
    monkeypatch.setattr("execution.runtime.session.ist_session_date", lambda: day1)
    transport = _FakeFyersVenue()
    sess, _adapter, jpath = _seed_vikran_short_session(monkeypatch, tmp_path, transport)
    stale_checkpoint = sess.checkpoint()

    # Prepend >320 KB of older historical noise lines before day1's exit/cancel entries
    noise_line = (
        '{"kind": "BROKER_STREAM_ERROR", "ts": "2026-10-15T06:00:00+00:00", '
        '"reason": "historical order ws disconnect noise padding for tail search test"}\n'
    )
    prefix = noise_line * 2400
    assert len(prefix) > 300_000
    existing = jpath.read_text(encoding="utf-8") if jpath.exists() else ""
    tail_rows = (
        json.dumps(
            {
                "kind": "MANUAL_BROKER_EXIT_RECORDED",
                "ts": f"{day1}T11:05:00+05:30",
                "symbol": "NSE:VIKRAN",
                "fill_id": "trade:FT-VIK-TAIL",
                "broker_order_id": "SCT-TAIL",
                "side": "BUY",
                "fill_qty": 3.0,
                "fill_price": 98.0,
            }
        )
        + "\n"
        + json.dumps(
            {
                "kind": "SL_CANCELLED",
                "ts": f"{day1}T11:05:01+05:30",
                "symbol": "NSE:VIKRAN",
                "client_order_id": f"sl:NSE:VIKRAN:{day1.replace('-', '')}:1:o1",
                "reason": "confirmed cancel",
            }
        )
        + "\n"
    )
    jpath.write_text(prefix + existing + tail_rows, encoding="utf-8")
    size_before = jpath.stat().st_size

    dummy_feed: Any = SimpleNamespace(
        capabilities=("candles", "candle-close"),
        open=lambda *_a: None,
        poll=lambda: (),
    )
    ro_sess = LiveSession(
        SessionConfig(
            mode=ExecutionMode.LIVE,
            gates=ALL_LIVE_GATES,
            journal_path=str(jpath),
            journal_read_only=True,
            session_start="09:15",
            session_end="15:30",
            account_id="XV29244",
            product="INTRADAY",
        ),
        dummy_feed,
        RiskPolicy(max_order_qty=None, max_position_qty=None, allowed_symbols=("NSE:VIKRAN",)),
        request_id="req-tail-ro",
    )
    t0 = time.monotonic()
    ro_sess.recover(stale_checkpoint)
    elapsed = time.monotonic() - t0
    assert elapsed < 1.0, f"expected fast binary tail recover, took {elapsed:.2f}s"
    assert ro_sess.ledger.position("NSE:VIKRAN").quantity == 0.0
    assert ro_sess.ledger.snapshot().day_pnl == 6.0
    sl_ord = ro_sess.engine.get(f"sl:NSE:VIKRAN:{day1.replace('-', '')}:1:o1")
    assert sl_ord is not None and sl_ord.state == OrderState.CANCELLED
    # journal_read_only=True must never append IDEMPOTENCY_RESTORED/RECONCILED lines to disk
    assert jpath.stat().st_size == size_before
