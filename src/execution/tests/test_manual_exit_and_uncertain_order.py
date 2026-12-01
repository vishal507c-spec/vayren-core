"""Scenario tests for FYERS manual exits, cancelled-vs-filled exits, and uncertain orders."""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from broker.order_tag import to_broker_tag
from broker.providers.fyers.session_adapter import FyersSessionAdapter
from broker.vocab import BrokerError, ErrorCode
from execution.models.intent import ExecutionIntent
from execution.models.order import OrderPlan, OrderState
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
        }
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
