"""BUG-04 regression tests: 4-stage order verification & protective SL audit.

Covers all 15 scenarios using isolated temp paths and mocked broker payloads:
1. Correct entry order
2. Correct protective SL
3. Incorrect broker-confirmed SL price
4. Missing broker trigger price
5. Incorrect quantity
6. Partial fill
7. SL rejection
8. SL modification (original Stage 2 preserved)
9. Order cancellation
10. Duplicate WebSocket updates
11. Lost WebSocket confirmation recovered via REST reconciliation
12. Restart during verification
13. Out-of-order broker responses
14. Journal/storage write failure visibility
15. Normal execution slippage (NOT misclassified as trigger mismatch)
Plus WAAREERTL/SAGILITY/ROUTE reference scenarios & lightweight overhead check.
"""

from __future__ import annotations

import time
from pathlib import Path

from broker.providers.fyers.session_adapter import FyersSessionAdapter
from execution.journal import ExecutionJournal
from execution.order_verification import (
    OrderAuditTracker,
    OrderSubmissionEvidence,
    StrategyIntentEvidence,
    VerificationState,
    compare_price_exact,
)


def _seed(
    tracker: OrderAuditTracker,
    cid: str,
    symbol: str,
    side: str,
    qty: float,
    trigger: float,
    *,
    is_sl: bool = False,
    expected_sl: float | None = None,
) -> None:
    tracker.record_intent_and_submission(
        client_order_id=cid,
        intent_id=cid.rsplit(":", 1)[0],
        is_protective_sl=is_sl,
        intent=StrategyIntentEvidence(
            strategy_name="OBR C1C4",
            strategy_version="1",
            symbol=symbol,
            venue_symbol=f"{symbol}-EQ",
            signal_timestamp="2026-12-24T11:15:00+05:30",
            expected_entry_trigger=None if is_sl else trigger,
            expected_protective_sl=trigger if is_sl else expected_sl,
            expected_order_type="STOP_MARKET",
            expected_quantity=qty,
            ref_candle_timestamp="2026-12-24T10:15:00+05:30",
            ref_high=trigger if is_sl else expected_sl,
            ref_low=None,
        ),
        submission=OrderSubmissionEvidence(
            client_order_id=cid,
            broker="fyers",
            symbol=symbol,
            side=side,
            order_type="STOP_MARKET",
            quantity=qty,
            limit_price=None,
            trigger_price=trigger,
            product_type="INTRADAY",
            submitted_at="2026-12-24T11:15:01+05:30",
        ),
    )


def test_correct_entry_sl_slippage_and_reference_symbols() -> None:
    t = OrderAuditTracker()
    # WAAREERTL entry + normal execution slippage (NOT a trigger mismatch!)
    _seed(t, "waaree:o1", "NSE:WAAREERTL", "SELL", 1.0, 620.00, expected_sl=624.95)
    t.record_broker_confirmation(
        "waaree:o1",
        broker_order_id="FY-W1",
        broker_status="OPEN",
        accepted_order_type="STOP_MARKET",
        accepted_trigger_price=620.00,
        accepted_quantity=1.0,
        pending_quantity=1.0,
        filled_quantity=0.0,
        confirmation_source="ws_on_orders",
    )
    rec_w = t.get("waaree:o1")
    assert rec_w is not None and rec_w.verification_state == VerificationState.VERIFIED_MATCH
    # Zero extra REST call needed when WS already verified!
    assert t.should_request_rest_confirmation("waaree:o1", time.monotonic()) is False

    t.record_execution(
        "waaree:o1",
        trade_id="TR-W1",
        execution_price=619.85,  # -0.15 normal slippage
        fill_qty=1.0,
        execution_timestamp="2026-12-24T11:20:00+05:30",
        side="SELL",
    )
    assert rec_w.verification_state == VerificationState.COMPLETED
    assert round(rec_w.entry_slippage or 0.0, 2) == -0.15
    assert rec_w.charges is None and rec_w.net_pnl is None  # never fabricated!

    # ROUTE protective SL exact match
    _seed(t, "sl:route:o1", "NSE:ROUTE", "BUY", 2.0, 912.50, is_sl=True)
    t.record_broker_confirmation(
        "sl:route:o1",
        broker_order_id="FY-R-SL",
        broker_status="TRIGGER_PENDING",
        accepted_order_type="STOP_MARKET",
        accepted_trigger_price=912.50,
        accepted_quantity=2.0,
        pending_quantity=2.0,
        filled_quantity=0.0,
        confirmation_source="ws_on_orders",
    )
    assert t.get("sl:route:o1").verification_state == VerificationState.VERIFIED_MATCH  # type: ignore[union-attr]


def test_mismatch_missing_trigger_qty_and_exact_decimal_distinction() -> None:
    assert compare_price_exact(624.95, 625.35, 0.05)[0] == "MISMATCH"
    assert compare_price_exact(624.95, None, 0.05)[0] == "MISSING_ACTUAL"
    assert compare_price_exact(624.95, 0.0, 0.05)[0] == "MISMATCH"  # 0 != None!
    assert compare_price_exact(624.95, 624.95, 0.05)[0] == "MATCH"

    t = OrderAuditTracker()
    # Incorrect broker-confirmed SL price
    _seed(t, "sl:badpx:o1", "NSE:WAAREERTL", "BUY", 1.0, 624.95, is_sl=True)
    t.record_broker_confirmation(
        "sl:badpx:o1",
        broker_order_id="FY-BAD",
        broker_status="OPEN",
        accepted_order_type="STOP_MARKET",
        accepted_trigger_price=625.35,
        accepted_quantity=1.0,
        confirmation_source="ws_on_orders",
    )
    rec = t.get("sl:badpx:o1")
    assert rec is not None and rec.verification_state == VerificationState.VERIFIED_MISMATCH
    assert any("TRIGGER_MISMATCH" in m for m in rec.mismatches)

    # Missing broker trigger price (SAGILITY reference: never copied from submitted!)
    _seed(t, "sl:sag:o1", "NSE:SAGILITY", "BUY", 5.0, 42.80, is_sl=True)
    t.record_broker_confirmation(
        "sl:sag:o1",
        broker_order_id="FY-SAG",
        broker_status="OPEN",
        accepted_order_type="STOP_MARKET",
        accepted_trigger_price=None,
        accepted_quantity=5.0,
        confirmation_source="ws_on_orders",
    )
    rec_s = t.get("sl:sag:o1")
    assert rec_s is not None and rec_s.verification_state == VerificationState.UNVERIFIED
    assert rec_s.latest_confirmation is not None
    assert rec_s.latest_confirmation.accepted_trigger_price is None

    # Protective SL verifier checks qty, duplicate, missing trigger, reject, cancel
    st_bad, issues_bad = OrderAuditTracker.verify_protective_sl(
        symbol="NSE:WAAREERTL",
        position_qty=-2.0,
        expected_stop_price=624.95,
        broker_orders=[
            {
                "symbol": "NSE:WAAREERTL-EQ",
                "side": "BUY",
                "order_type": "STOP_MARKET",
                "status": "OPEN",
                "quantity": 1.0,
                "filled_qty": 0.0,
                "trigger_price": 624.95,
            }
        ],
    )
    assert st_bad == VerificationState.VERIFIED_MISMATCH
    assert any("UNPROTECTED_REMAINING_QTY" in i for i in issues_bad)

    st_dup, issues_dup = OrderAuditTracker.verify_protective_sl(
        symbol="NSE:WAAREERTL",
        position_qty=-1.0,
        expected_stop_price=624.95,
        broker_orders=[
            {
                "symbol": "NSE:WAAREERTL-EQ",
                "side": "BUY",
                "order_type": "STOP_MARKET",
                "status": "OPEN",
                "quantity": 1.0,
                "trigger_price": 624.95,
            },
            {
                "symbol": "NSE:WAAREERTL-EQ",
                "side": "BUY",
                "order_type": "STOP_MARKET",
                "status": "OPEN",
                "quantity": 1.0,
                "trigger_price": 624.95,
            },
        ],
    )
    assert st_dup == VerificationState.VERIFIED_MISMATCH
    assert any("DUPLICATE_PROTECTIVE_SL" in i for i in issues_dup)


def test_partial_reject_modify_cancel_dup_lost_ws_ooo_restart() -> None:
    t = OrderAuditTracker()
    _seed(t, "ord1:o1", "NSE:ROUTE", "SELL", 10.0, 900.00, expected_sl=912.50)

    # Partial fill
    t.record_execution(
        "ord1:o1",
        trade_id="T1",
        execution_price=899.5,
        fill_qty=4.0,
        execution_timestamp="11:16",
        side="SELL",
    )
    assert t.get("ord1:o1").verification_state == VerificationState.PARTIALLY_FILLED  # type: ignore[union-attr]

    # Duplicate WS confirmation deduplicated
    for _ in range(3):
        t.record_broker_confirmation(
            "ord1:o1",
            broker_order_id="B1",
            broker_status="OPEN",
            accepted_order_type="STOP_MARKET",
            accepted_trigger_price=900.00,
            accepted_quantity=10.0,
            filled_quantity=4.0,
            confirmation_source="ws_on_orders",
        )
    assert len(t.get("ord1:o1").confirmations) == 1  # type: ignore[union-attr]

    # Modification preserves ORIGINAL submission evidence!
    t.record_modification("ord1:o1", new_quantity=8.0, new_trigger_price=899.00, reason="resize")
    assert t.get("ord1:o1").submission.trigger_price == 900.00  # type: ignore[union-attr]
    assert t.get("ord1:o1").submission.quantity == 10.0  # type: ignore[union-attr]
    assert len(t.get("ord1:o1").modifications) == 1  # type: ignore[union-attr]

    # Rejection & cancellation states
    _seed(t, "rej:o1", "NSE:KEC", "BUY", 1.0, 810.0, is_sl=True)
    t.record_broker_confirmation(
        "rej:o1", broker_order_id="BR", broker_status="REJECTED", rejection_reason="margin"
    )
    assert t.get("rej:o1").verification_state == VerificationState.REJECTED  # type: ignore[union-attr]
    # Out-of-order stale OPEN after REJECTED must not resurrect!
    t.record_broker_confirmation(
        "rej:o1",
        broker_order_id="BR",
        broker_status="OPEN",
        accepted_order_type="STOP_MARKET",
        accepted_trigger_price=810.0,
    )
    assert t.get("rej:o1").verification_state == VerificationState.REJECTED  # type: ignore[union-attr]

    _seed(t, "can:o1", "NSE:DCW", "BUY", 1.0, 46.80, is_sl=True)
    t.record_broker_confirmation("can:o1", broker_order_id="BC", broker_status="CANCELLED")
    assert t.get("can:o1").verification_state == VerificationState.CANCELLED  # type: ignore[union-attr]

    # Lost WS confirmation -> rate-limited REST dedupe allows one check, blocks immediate repeat
    _seed(t, "lost:o1", "NSE:IFCI", "BUY", 2.0, 58.0, is_sl=True)
    assert t.should_request_rest_confirmation("lost:o1", 100.0, cooldown_s=5.0) is True
    assert t.should_request_rest_confirmation("lost:o1", 101.0, cooldown_s=5.0) is False

    # Restart recovery preserves original evidence & pending confirmation
    exported = t.export_state()
    t2 = OrderAuditTracker()
    t2.restore_state(exported)
    assert t2.get("ord1:o1").submission.trigger_price == 900.00  # type: ignore[union-attr]
    assert t2.get("lost:o1").verification_state == VerificationState.PENDING_CONFIRMATION  # type: ignore[union-attr]
    t2.record_broker_confirmation(
        "lost:o1",
        broker_order_id="BL",
        broker_status="OPEN",
        accepted_order_type="STOP_MARKET",
        accepted_trigger_price=58.0,
        accepted_quantity=2.0,
        confirmation_source="rest_order_book",
    )
    assert t2.get("lost:o1").verification_state == VerificationState.VERIFIED_MATCH  # type: ignore[union-attr]


def test_fyers_ws_parser_emits_real_stop_price_only_when_present() -> None:
    adapter = FyersSessionAdapter.__new__(FyersSessionAdapter)
    adapter._seen_client_ids = {"sl:NSE:ROUTE:1:o1": "FY-1"}
    adapter._order_total_qty = {}
    adapter._order_cum_filled = {}
    adapter._seen_fills = set()
    adapter._tag_candidates = lambda: ("sl:NSE:ROUTE:1:o1",)  # type: ignore[method-assign]
    adapter._is_confirmed_terminal = lambda _t, _o: None  # type: ignore[method-assign]
    adapter._remember_terminal_order = lambda *_a: None  # type: ignore[method-assign]
    adapter._canonical_order_symbol = lambda _t, s: s  # type: ignore[method-assign]

    evs_with = adapter._parse_ws_order_event(
        {"id": "FY-1", "status": 6, "type": 3, "stopPrice": 912.5, "qty": 2, "filledQty": 0}
    )
    assert evs_with[0]["accepted_trigger_price"] == 912.5
    assert evs_with[0]["accepted_order_type"] == "STOP_MARKET"
    assert evs_with[0]["confirmation_source"] == "ws_on_orders"

    evs_missing = adapter._parse_ws_order_event({"id": "FY-1", "status": 6, "type": 3, "qty": 2})
    assert "accepted_trigger_price" not in evs_missing[0]  # NEVER fabricated!


def test_journal_write_failure_is_visible(tmp_path: Path) -> None:
    # Point journal at an existing directory so open(..., "a") raises OSError.
    bad_path = tmp_path / "dir_not_file"
    bad_path.mkdir()
    j = ExecutionJournal(bad_path)
    j.record("ORDER_PLANNED", symbol="NSE:SAGILITY", trigger_price=41.50)
    assert j.write_errors >= 1
    assert j.last_write_error != ""


def test_audit_tracker_overhead_is_negligible() -> None:
    t = OrderAuditTracker()
    t0 = time.perf_counter()
    for i in range(500):
        cid = f"perf:{i}:o1"
        _seed(t, cid, "NSE:SAGILITY", "SELL", 1.0, 41.50, expected_sl=42.80)
        t.record_broker_confirmation(
            cid,
            broker_order_id=f"B-{i}",
            broker_status="OPEN",
            accepted_order_type="STOP_MARKET",
            accepted_trigger_price=41.50,
            accepted_quantity=1.0,
            confirmation_source="ws_on_orders",
        )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 250.0, f"500 4-stage audits took {elapsed_ms:.2f}ms"


def test_fyers_v3_orderbook_and_ws_compatibility_with_audit_tracker() -> None:
    """Verify FYERS v3 official/raw field aliases and None-vs-0.0 trigger semantics."""
    adapter = FyersSessionAdapter.__new__(FyersSessionAdapter)
    adapter._account_id = "FY12345"
    adapter._seen_client_ids = {"sl:NSE:ROUTE:20261224:1:o1": "26122400375494"}
    adapter._known_client_ids = set()
    adapter._order_total_qty = {}
    adapter._order_cum_filled = {}
    adapter._seen_fills = set()
    adapter._tag_candidates = lambda: ("sl:NSE:ROUTE:20261224:1:o1",)  # type: ignore[method-assign]
    adapter._is_confirmed_terminal = lambda _t, _o: None  # type: ignore[method-assign]
    adapter._remember_terminal_order = lambda *_a: None  # type: ignore[method-assign]
    adapter._canonical_order_symbol = lambda _t, s: s  # type: ignore[method-assign]

    # 1. REST _normalized_order parses all FYERS v3 aliases and preserves None vs 0.0
    norm_full = adapter._normalized_order(
        {
            "id": "26122400375494",
            "symbol": "NSE:ROUTE-EQ",
            "org_ord_status": 6,
            "side": 1,
            "type": 3,
            "stopPrice": 415.55,
            "limitPrice": 0.0,
            "qty": 10,
            "qty_filled": 2,
            "qty_remaining": 8,
            "tradedPrice": 413.10,
            "productType": "INTRADAY",
            "time_oms": "24-Dec-2026 13:17:52",
            "oms_msg": "accepted by exchange",
            "orderTag": "1:sl:NSE:ROUTE:20261224:1:o1",
        }
    )
    assert norm_full["status"] == "OPEN"
    assert norm_full["order_type"] == "STOP_MARKET"
    assert norm_full["trigger_price"] == 415.55
    assert norm_full["limit_price"] == 0.0
    assert norm_full["filled_qty"] == 2.0
    assert norm_full["remaining_qty"] == 8.0
    assert norm_full["traded_price"] == 413.10
    assert norm_full["order_date_time"] == "24-Dec-2026 13:17:52"
    assert norm_full["message"] == "accepted by exchange"

    # Missing stopPrice -> None (never fabricated 0.0); explicit 0.0 -> 0.0
    norm_missing = adapter._normalized_order(
        {"id": "26122400375494", "status": 6, "type": 3, "qty": 3, "remainingQty": 3}
    )
    assert norm_missing["trigger_price"] is None
    assert norm_missing["limit_price"] is None
    assert norm_missing["remaining_qty"] == 3.0

    norm_zero = adapter._normalized_order(
        {"id": "26122400375494", "status": 6, "type": 3, "stopPrice": 0.0, "qty": 3}
    )
    assert norm_zero["trigger_price"] == 0.0

    # 2. WS _parse_ws_order_event parses aliases + tradeNumber and feeds OrderAuditTracker
    ws_missing = adapter._parse_ws_order_event(
        {
            "id": "26122400375494",
            "org_ord_status": 6,
            "type": 3,
            "qty": 3,
            "qty_remaining": 3,
            "time_oms": "24-Dec-2026 13:17:52",
            "oms_msg": "pending",
        }
    )
    assert "accepted_trigger_price" not in ws_missing[0]
    assert ws_missing[0]["pending_quantity"] == 3.0
    assert ws_missing[0]["broker_timestamp"] == "24-Dec-2026 13:17:52"
    assert ws_missing[0]["rejection_reason"] == "pending"

    t = OrderAuditTracker()
    cid_missing = "sl:NSE:ROUTE:20261224:1:o1"
    _seed(t, cid_missing, "NSE:ROUTE", "BUY", 3.0, 415.55, is_sl=True)
    # Order ID alone with missing trigger stays UNVERIFIED
    t.record_broker_confirmation(
        cid_missing,
        broker_order_id=ws_missing[0]["broker_order_id"],
        broker_status=ws_missing[0]["broker_status"],
        accepted_order_type=ws_missing[0]["accepted_order_type"],
        accepted_trigger_price=ws_missing[0].get("accepted_trigger_price"),
        accepted_quantity=ws_missing[0].get("accepted_quantity"),
        pending_quantity=ws_missing[0].get("pending_quantity"),
        confirmation_source=ws_missing[0]["confirmation_source"],
    )
    assert t.get(cid_missing).verification_state == VerificationState.UNVERIFIED  # type: ignore[union-attr]

    # Explicit 0.0 stopPrice is distinct from missing and produces VERIFIED_MISMATCH
    ws_zero = adapter._parse_ws_order_event(
        {"id": "26122400375494", "status": 6, "type": 3, "stopPrice": 0.0, "qty": 3}
    )
    assert ws_zero[0]["accepted_trigger_price"] == 0.0
    t.record_broker_confirmation(
        cid_missing,
        broker_order_id="26122400375494",
        broker_status="OPEN",
        accepted_order_type=ws_zero[0]["accepted_order_type"],
        accepted_trigger_price=ws_zero[0]["accepted_trigger_price"],
        accepted_quantity=ws_zero[0]["accepted_quantity"],
        confirmation_source="ws_on_orders",
    )
    assert t.get(cid_missing).verification_state == VerificationState.VERIFIED_MISMATCH  # type: ignore[union-attr]

    # Verified partial-fill SL update with remainingQty=8 and tradeNumber
    adapter._order_cum_filled = {}
    adapter._seen_fills = set()
    ws_partial = adapter._parse_ws_order_event(
        {
            "id": "26122400375494",
            "symbol": "NSE:ROUTE-EQ",
            "status": 6,
            "side": 1,
            "type": 3,
            "stopPrice": 415.55,
            "qty": 10,
            "filledQty": 2,
            "remainingQty": 8,
            "tradedPrice": 415.60,
            "tradeNumber": "TR-9001",
            "orderDateTime": "24-Dec-2026 13:18:05",
        }
    )
    assert ws_partial[0]["accepted_trigger_price"] == 415.55
    assert ws_partial[0]["filled_quantity"] == 2.0
    assert ws_partial[0]["pending_quantity"] == 8.0
    assert ws_partial[1]["type"] == "fill"
    assert ws_partial[1]["fill_id"] == "trade:26122400375494-TR-9001"
    assert ws_partial[1]["fill"].partial is True
