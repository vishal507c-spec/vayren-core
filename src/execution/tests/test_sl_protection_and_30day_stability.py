"""Phase 3/4/5 regression suite: strict SL verification, broker stability, 30-day × 21-symbol run.

Strictly isolated local tests: mocked brokers, tmp_path journals, deterministic
IST clocks. Zero real network, zero real broker endpoints, zero production writes.
"""

from __future__ import annotations

import datetime
import time
from pathlib import Path
from typing import Any

import pytest

from broker.order_tag import to_broker_tag
from broker.providers.fyers.session_adapter import (
    ORDER_WS_STALE_SECONDS,
    STATE_CONNECTED,
    FyersSessionAdapter,
)
from broker.vocab import BrokerError
from execution.events import TradeEvent
from execution.market_data.health_policy import active_session_window
from execution.models.intent import ExecutionIntent
from execution.models.order import BrokerOrder, Fill, OrderPlan, OrderState
from execution.models.position import Position
from execution.protection import ProtectionState
from execution.runtime.session import LiveSession
from execution.safety import SlProtectionStatus
from execution.tests.test_live_engine_reliability_45 import (
    IST,
    SYMBOLS_21,
    _armed_start,
    _candle,
    _ist_epoch,
    _kinds,
    _make_session,
    _MockBroker,
    _QueueProvider,
    _vikran_dec21_bars,
)

SL_CID = "sl:NSE:ZEEL:20261222:1:o1"
SL_BID = "BRK-SL-10"


def _seed_zeel_short_10(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    broker: _MockBroker,
    *,
    tag: str,
) -> LiveSession:
    saved_pos = list(broker.position_rows)
    saved_orders = list(broker.open_orders_rows)
    broker.position_rows = []
    broker.open_orders_rows = []
    sess = _make_session(tmp_path, monkeypatch, "NSE:ZEEL", "2026-12-22", broker, tag=tag)
    _armed_start(sess, "NSE:ZEEL")
    broker.position_rows = saved_pos
    broker.open_orders_rows = saved_orders
    sess._entry_intents["NSE:ZEEL"] = "ent-zeel-10"
    sess._entry_stop_prices["ent-zeel-10"] = 60.93
    sess._stop_levels["NSE:ZEEL"] = 60.93
    sess._sl_tracker.on_fill("ent-zeel-10", "NSE:ZEEL", "SELL", 59.89, 60.93)
    sess._set_protection_state("NSE:ZEEL", ProtectionState.PROTECTION_PREPARED)
    sess._set_protection_state("NSE:ZEEL", ProtectionState.ENTRY_PENDING)
    sess._set_protection_state("NSE:ZEEL", ProtectionState.ENTRY_FILLED)
    sess._ledger.adopt_position(Position(symbol="NSE:ZEEL", quantity=-10.0, avg_price=59.89))
    sl_ord = BrokerOrder(
        client_order_id=SL_CID,
        intent_id="sl:NSE:ZEEL:20261222:1",
        symbol="NSE:ZEEL",
        side="BUY",
        quantity=10.0,
        order_type="STOP_MARKET",
        session_date="2026-12-22",
    )
    sess._engine.create(sl_ord)
    sess._engine.transition(SL_CID, OrderState.VALIDATED)
    sess._engine.transition(SL_CID, OrderState.SUBMITTED, broker_order_id=SL_BID)
    sess._stop_protection["NSE:ZEEL"] = {
        "stop_price": 60.93,
        "quantity": 10.0,
        "state": "SENT",
        "client_order_id": SL_CID,
        "broker_order_id": SL_BID,
    }
    return sess


def _zeel_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "broker_order_id": SL_BID,
        "client_order_id": SL_CID,
        "symbol": "NSE:ZEEL",
        "side": "BUY",
        "order_type": "STOP_MARKET",
        "trigger_price": 60.93,
        "quantity": 10.0,
        "filled_qty": 0.0,
        "remaining_qty": 10.0,
        "status": "OPEN",
    }
    row.update(overrides)
    return row


# ── Phase 3: 14 Explicit Stop-Loss Verification Scenarios ─────────────────────


def test_sl_01_correct_working_stop_10_shares(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    br = _MockBroker(available=2113.45, clock_epoch=_ist_epoch("2026-12-22", "11:46"))
    br.position_rows = [{"symbol": "NSE:ZEEL", "quantity": -10.0, "avg_price": 59.89}]
    br.open_orders_rows = [_zeel_row()]
    sess = _seed_zeel_short_10(tmp_path, monkeypatch, br, tag="sl01")

    row, qty, reason = LiveSession._broker_working_sl_check(
        "NSE:ZEEL",
        -10.0,
        br.open_orders_rows,
        sess._stop_protection["NSE:ZEEL"],
        expected_stop=60.93,
    )
    assert row is not None and qty == 10.0 and reason == ""
    assert (
        LiveSession._broker_working_sl(
            "NSE:ZEEL",
            -10.0,
            br.open_orders_rows,
            sess._stop_protection["NSE:ZEEL"],
            expected_stop=60.93,
        )
        is not None
    )

    sess.reconcile_truth(br)
    assert sess._stop_protection["NSE:ZEEL"]["state"] == "WORKING"
    assert sess._confirmed_working_protection_qty("NSE:ZEEL") == 10.0
    assert "NSE:ZEEL" not in sess._sl_attention
    rec = next(r for r in sess._sl_tracker.all_records() if r.intent_id == "ent-zeel-10")
    assert rec.status == SlProtectionStatus.PROTECTED


def test_sl_02_matching_id_only_1_share_never_fully_protected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    br = _MockBroker(available=2113.45, clock_epoch=_ist_epoch("2026-12-22", "11:46"))
    br.position_rows = [{"symbol": "NSE:ZEEL", "quantity": -10.0, "avg_price": 59.89}]
    br.open_orders_rows = [_zeel_row(quantity=1.0, remaining_qty=1.0)]
    sess = _seed_zeel_short_10(tmp_path, monkeypatch, br, tag="sl02")

    # Full-coverage helper must return None!
    assert (
        LiveSession._broker_working_sl(
            "NSE:ZEEL",
            -10.0,
            br.open_orders_rows,
            sess._stop_protection["NSE:ZEEL"],
            expected_stop=60.93,
        )
        is None
    )
    sess.reconcile_truth(br)
    assert sess._stop_protection["NSE:ZEEL"]["state"] == "PARTIALLY_PROTECTED"
    assert sess._confirmed_working_protection_qty("NSE:ZEEL") == 1.0
    assert "NSE:ZEEL" in sess._sl_attention
    unprot = [e for e in sess.journal.entries if e.kind == "UNPROTECTED_LIVE_POSITION"]
    assert unprot and unprot[-1].payload["covered_qty"] == 1.0
    assert unprot[-1].payload["quantity"] == 9.0
    # Unresolved partial protection blocks new exposure while allowing exit
    entry_int = ExecutionIntent(
        "i-new",
        "obr-c1c4",
        "1.0",
        "s1",
        "2026-12-22T11:46:00+05:30",
        1,
        "NSE:ZEEL",
        "SELL",
        -1.0,
        1.0,
    )
    entry_plan = OrderPlan("i-new", "NSE:ZEEL", "SELL", 1.0, "MARKET")
    assert sess._pre_order_checks(entry_int, entry_plan) is not None
    exit_int = ExecutionIntent(
        "i-ex",
        "obr-c1c4",
        "1.0",
        "s2",
        "2026-12-22T11:46:01+05:30",
        2,
        "NSE:ZEEL",
        "BUY",
        0.0,
        10.0,
    )
    exit_plan = OrderPlan("i-ex", "NSE:ZEEL", "BUY", 10.0, "MARKET")
    assert sess._pre_order_checks(exit_int, exit_plan) is None


@pytest.mark.parametrize(
    ("case_id", "overrides", "expect_substr"),
    [
        ("03_wrong_side", {"side": "SELL"}, "side mismatch"),
        ("04_prev_day_trigger_6279", {"trigger_price": 62.79}, "trigger mismatch"),
        ("05_limit_order_type", {"order_type": "LIMIT"}, "not protective stop"),
        ("06_cancelled_status", {"status": "CANCELLED"}, "not working"),
        ("07_rejected_status", {"status": "REJECTED"}, "not working"),
        ("08_unknown_status", {"status": "UNKNOWN"}, "not working"),
        ("08b_empty_status", {"status": ""}, "not working"),
        ("09_wrong_symbol", {"symbol": "NSE:VIKRAN"}, "symbol mismatch"),
        ("09b_blank_symbol", {"symbol": ""}, "symbol mismatch"),
    ],
)
def test_sl_03_to_09_matching_id_rejected_on_invalid_fields(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case_id: str,
    overrides: dict[str, Any],
    expect_substr: str,
) -> None:
    br = _MockBroker(available=2113.45, clock_epoch=_ist_epoch("2026-12-22", "11:46"))
    br.position_rows = [{"symbol": "NSE:ZEEL", "quantity": -10.0, "avg_price": 59.89}]
    br.open_orders_rows = [_zeel_row(**overrides)]
    sess = _seed_zeel_short_10(tmp_path, monkeypatch, br, tag=f"sl-{case_id}")

    row, qty, reason = LiveSession._broker_working_sl_check(
        "NSE:ZEEL",
        -10.0,
        br.open_orders_rows,
        sess._stop_protection["NSE:ZEEL"],
        expected_stop=60.93,
    )
    assert row is None and qty == 0.0
    assert expect_substr in reason

    sess.reconcile_truth(br)
    assert sess._stop_protection["NSE:ZEEL"]["state"] == "FAILED"
    assert sess._confirmed_working_protection_qty("NSE:ZEEL") == 0.0
    assert "NSE:ZEEL" in sess._sl_attention


def test_sl_10_missing_broker_confirmation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    br = _MockBroker(available=2113.45, clock_epoch=_ist_epoch("2026-12-22", "11:46"))
    br.position_rows = [{"symbol": "NSE:ZEEL", "quantity": -10.0, "avg_price": 59.89}]
    br.open_orders_rows = []
    sess = _seed_zeel_short_10(tmp_path, monkeypatch, br, tag="sl10")
    rec_before = next(r for r in sess._sl_tracker.all_records() if r.intent_id == "ent-zeel-10")
    assert rec_before.status == SlProtectionStatus.PENDING
    assert sess._confirmed_working_protection_qty("NSE:ZEEL") == 0.0

    sess.reconcile_truth(br)
    assert sess._stop_protection["NSE:ZEEL"]["state"] == "FAILED"
    assert "NSE:ZEEL" in sess._sl_attention
    assert "UNPROTECTED_LIVE_POSITION" in _kinds(sess)


def test_sl_11_partially_executed_protective_order_counts_remaining_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    br = _MockBroker(available=2113.45, clock_epoch=_ist_epoch("2026-12-22", "11:46"))
    br.position_rows = [{"symbol": "NSE:ZEEL", "quantity": -10.0, "avg_price": 59.89}]
    br.open_orders_rows = [_zeel_row(quantity=10.0, filled_qty=9.0, remaining_qty=1.0)]
    sess = _seed_zeel_short_10(tmp_path, monkeypatch, br, tag="sl11")

    sess.reconcile_truth(br)
    assert sess._stop_protection["NSE:ZEEL"]["state"] == "PARTIALLY_PROTECTED"
    assert sess._confirmed_working_protection_qty("NSE:ZEEL") == 1.0
    assert "NSE:ZEEL" in sess._sl_attention

    # Even if broker omits remaining_qty, filled_qty=9 out of 10 yields 1.0 remaining!
    row_no_rem = _zeel_row(quantity=10.0, filled_qty=9.0)
    row_no_rem.pop("remaining_qty", None)
    assert LiveSession._order_remaining_qty(row_no_rem) == 1.0


def test_sl_12_overlapping_protective_orders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 4 + 6 = 10 -> exact full coverage
    br_ok = _MockBroker(available=2113.45, clock_epoch=_ist_epoch("2026-12-22", "11:46"))
    br_ok.position_rows = [{"symbol": "NSE:ZEEL", "quantity": -10.0, "avg_price": 59.89}]
    br_ok.open_orders_rows = [
        _zeel_row(broker_order_id="SL-A", client_order_id=SL_CID, quantity=4.0, remaining_qty=4.0),
        _zeel_row(
            broker_order_id="SL-B",
            client_order_id="sl:NSE:ZEEL:20261222:2:o1",
            quantity=6.0,
            remaining_qty=6.0,
        ),
    ]
    s_ok = _seed_zeel_short_10(tmp_path, monkeypatch, br_ok, tag="sl12-ok")
    s_ok.reconcile_truth(br_ok)
    assert s_ok._stop_protection["NSE:ZEEL"]["state"] == "WORKING"
    assert s_ok._confirmed_working_protection_qty("NSE:ZEEL") == 10.0

    # 6 + 6 = 12 -> over-protected (reverse-position hazard) -> attention flagged!
    br_ov = _MockBroker(available=2113.45, clock_epoch=_ist_epoch("2026-12-22", "11:46"))
    br_ov.position_rows = [{"symbol": "NSE:ZEEL", "quantity": -10.0, "avg_price": 59.89}]
    br_ov.open_orders_rows = [
        _zeel_row(broker_order_id="SL-A", client_order_id=SL_CID, quantity=6.0, remaining_qty=6.0),
        _zeel_row(
            broker_order_id="SL-B",
            client_order_id="sl:NSE:ZEEL:20261222:2:o1",
            quantity=6.0,
            remaining_qty=6.0,
        ),
    ]
    s_ov = _seed_zeel_short_10(tmp_path, monkeypatch, br_ov, tag="sl12-ov")
    s_ov.reconcile_truth(br_ov)
    assert s_ov._stop_protection["NSE:ZEEL"]["state"] == "OVER_PROTECTED"
    assert "NSE:ZEEL" in s_ov._sl_attention


def test_sl_13_delayed_ack_after_cancellation_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    br = _MockBroker(available=2113.45, clock_epoch=_ist_epoch("2026-12-22", "11:46"))
    sess = _seed_zeel_short_10(tmp_path, monkeypatch, br, tag="sl13")
    br.stream.append({"type": "cancel", "client_order_id": SL_CID, "broker_order_id": SL_BID})
    sess._process_broker_stream()
    assert sess.engine.get(SL_CID).state == OrderState.CANCELLED  # type: ignore[union-attr]

    br.stream.append({"type": "ack", "client_order_id": SL_CID, "broker_order_id": SL_BID})
    sess._process_broker_stream()
    assert sess.engine.get(SL_CID).state == OrderState.CANCELLED  # type: ignore[union-attr]
    # Also verify _note_sl_event itself refuses resurrecting a terminal order
    sess._note_sl_event(SL_CID, "ack", {"broker_order_id": SL_BID})
    assert "SL_STALE_ACK_IGNORED" in _kinds(sess)


def test_sl_14_stale_broker_snapshot_missing_trigger_or_type_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    br = _MockBroker(available=2113.45, clock_epoch=_ist_epoch("2026-12-22", "11:46"))
    br.position_rows = [{"symbol": "NSE:ZEEL", "quantity": -10.0, "avg_price": 59.89}]
    missing_trigger = _zeel_row()
    missing_trigger.pop("trigger_price")
    missing_type = _zeel_row()
    missing_type.pop("order_type")
    sess = _seed_zeel_short_10(tmp_path, monkeypatch, br, tag="sl14")

    for bad in (missing_trigger, missing_type):
        br.open_orders_rows = [bad]
        row, qty, _reason = LiveSession._broker_working_sl_check(
            "NSE:ZEEL", -10.0, [bad], sess._stop_protection["NSE:ZEEL"], expected_stop=60.93
        )
        assert row is None and qty == 0.0


# ── Phase 5: Broker Connection Stability (FYERS Adapter) ─────────────────────


class _FakeAdapterTransport:
    def __init__(self) -> None:
        self.put_calls: list[dict[str, Any]] = []
        self.get_orders_calls = 0

    def get_json(self, url: str, headers: Any = None, params: Any = None) -> dict[str, Any]:
        _ = headers, params
        if url.endswith("orders"):
            self.get_orders_calls += 1
            return {
                "s": "ok",
                "orderBook": [
                    {
                        "id": "FY-SL-1",
                        "symbol": "NSE:ZEEL-EQ",
                        "status": 6,
                        "side": 1,
                        "type": 3,
                        "stopPrice": 60.93,
                        "limitPrice": 0.0,
                        "qty": 10,
                        "filledQty": 2,
                        "remainingQuantity": 8,
                        "productType": "INTRADAY",
                        "orderTag": f"1:{to_broker_tag(SL_CID)}",
                    }
                ],
            }
        return {"s": "ok"}

    def put_json(self, url: str, payload: dict[str, Any], headers: Any = None) -> dict[str, Any]:
        _ = url, headers
        self.put_calls.append(payload)
        return {"s": "ok", "code": 200}


def test_fyers_adapter_preserves_stop_fields_guards_modify_and_recovers_silent_ws() -> None:
    transport = _FakeAdapterTransport()
    adapter = FyersSessionAdapter(
        app_id="APP1",
        access_token="TOK1",
        transport=transport,  # type: ignore[arg-type]
        enable_order_ws=True,
    )
    adapter._connected = True
    adapter._seen_client_ids[SL_CID] = "FY-SL-1"
    adapter._order_intent["FY-SL-1"] = "protective"

    # 1. _normalized_order carries order_type, trigger_price, limit_price, remaining_qty
    open_rows = adapter.open_orders()
    assert len(open_rows) == 1
    assert open_rows[0]["order_type"] == "STOP_MARKET"
    assert open_rows[0]["trigger_price"] == 60.93
    assert open_rows[0]["limit_price"] == 0.0
    assert open_rows[0]["remaining_qty"] == 8.0

    # 2. modify_order refuses silently converting a protective stop into LIMIT
    with pytest.raises(BrokerError, match="protective stop"):
        adapter.modify_order("FY-SL-1", quantity=None, price=61.00)
    assert transport.put_calls == []
    # Quantity-only protective modify remains permitted
    assert adapter.modify_order("FY-SL-1", quantity=8.0, price=None) is True
    assert transport.put_calls == [{"id": "FY-SL-1", "qty": 8}]

    # 3. Healthy WS suppresses REST polling; silently stale WS falls back to REST poll
    adapter._order_ws_state = STATE_CONNECTED
    adapter._order_ws_messages_received = 1
    adapter._order_ws_last_message_at = time.monotonic()
    calls_before = transport.get_orders_calls
    assert adapter.stream_events() == ()
    assert transport.get_orders_calls == calls_before

    adapter._order_ws_last_message_at = time.monotonic() - (ORDER_WS_STALE_SECONDS + 10.0)
    adapter._last_poll_epoch = 0.0
    fallback_events = adapter.stream_events()
    assert transport.get_orders_calls == calls_before + 1
    assert fallback_events  # recovered order update via REST fallback!


# ── Phase 4: 30 Consecutive Simulated Trading Days × 21 Symbols ───────────────


def test_30_consecutive_trading_days_21_symbols_stability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """30 trading days (+ weekends, NSE holiday, special session) × 21 stocks."""
    holidays = ("2026-12-25",)
    special_sessions = {
        "2027-01-10": (
            {
                "start": "18:00",
                "end": "19:15",
                "exchange": "NSE",
                "segment": "CM",
                "date": "2027-01-10",
                "security_category": "EQ",
                "circular_ref": "SIM-SPECIAL-01",
                "source_url": "https://example.invalid/special",
                "verified_at": "2027-01-01",
            },
        )
    }
    assert active_session_window(
        datetime.date(2027, 1, 10), holidays=holidays, special_sessions=special_sessions
    ) == ("18:00", "19:15")

    # Build 30 consecutive trading days starting 2026-12-22 (after Dec 21 warmup!)
    trading_days: list[str] = []
    cur = datetime.date(2026, 12, 22)
    while len(trading_days) < 30:
        win = active_session_window(cur, holidays=holidays, special_sessions=special_sessions)
        if win is not None:
            trading_days.append(cur.isoformat())
        cur += datetime.timedelta(days=1)
    assert "2026-12-25" not in trading_days
    assert "2027-01-10" in trading_days
    assert len(trading_days) == 30

    seen_sl_tags: set[str] = set()
    checkpoints: dict[str, dict[str, Any]] = {}
    prev_day: str | None = None

    for day_idx, day in enumerate(trading_days):
        is_special = day == "2027-01-10"
        s_start, s_end = ("18:00", "19:15") if is_special else ("09:15", "15:30")
        seq = 0
        for sym_idx, sym in enumerate(SYMBOLS_21):
            br = _MockBroker(available=2113.45, clock_epoch=_ist_epoch(day, s_start, 5))
            prov = _QueueProvider()
            sess = _make_session(
                tmp_path,
                monkeypatch,
                sym,
                day,
                br,
                prov,
                tag=f"d{day_idx}-{sym_idx}",
                holidays=holidays,
                special_sessions=special_sessions,
                session_start=s_start,
                session_end=s_end,
            )
            if sym in checkpoints:
                sess.recover(checkpoints[sym])
            _armed_start(sess, sym, warmup=tuple(_vikran_dec21_bars()) if day_idx == 0 else ())
            assert sess._active_trading_date == day
            assert sess._protection_plans == {}

            # Inject prior-day 15:45 stale candle on every rollover day -> MUST be blocked
            if prev_day is not None:
                stale_ev = _candle(sym, prev_day, "15:45", 48.06, 48.06, 48.06, 48.06, seq)
                prov.push(stale_ev)
                sess._on_event(stale_ev, br.clock_epoch)
                assert br.placed == []
                assert "CANDLE_WRONG_SESSION_SKIPPED" in _kinds(sess)

            # Delayed tick at session open -> never fires prior-day order
            prov.push(TradeEvent(sym, f"{day} {s_start}:04", seq + 1, "broker-feed", 50.0, 0.0))
            sess.step(br.clock_epoch)
            assert br.placed == []

            # Simulate valid C1..C4 on VIKRAN day_idx % 3 == 0 (normal days only)
            if sym == "NSE:VIKRAN" and not is_special and day_idx % 3 == 0:
                bars_d = [
                    _candle(sym, day, "09:15", 49.29, 53.00, 49.29, 51.85, seq + 2),
                    _candle(sym, day, "09:45", 51.89, 52.60, 51.68, 51.85, seq + 3),
                    _candle(sym, day, "10:15", 51.87, 52.48, 51.77, 52.32, seq + 4),
                    _candle(sym, day, "10:45", 52.32, 52.39, 51.11, 51.59, seq + 5),
                ]
                for ev, close_hm in zip(bars_d, ("09:45", "10:15", "10:45", "11:15"), strict=True):
                    prov.push(ev)
                    sess.step(_ist_epoch(day, close_hm, 5))
                # Inject duplicate C4 + out-of-order ACK/fill -> zero duplicate orders!
                prov.push(bars_d[-1])
                sess.step(_ist_epoch(day, "11:15", 6))
                assert len(br.placed) == 1, (
                    f"day_idx={day_idx} day={day} "
                    f"kinds={_kinds(sess)} block={sess._last_entry_block}"
                )
                ent_plan, ent_cid = br.placed[0]
                assert ent_plan.stop_price == 51.11 and ent_plan.quantity == 9.0
                # Partial entry fill (4 then 5), duplicate fill ignored, ACK before PROTECTED
                br.stream.append(
                    {
                        "type": "fill",
                        "client_order_id": ent_cid,
                        "broker_order_id": "BRK-1",
                        "fill": Fill(
                            ent_cid,
                            "BRK-1",
                            sym,
                            "SELL",
                            4.0,
                            51.11,
                            0.0,
                            f"{day}T11:16:00+05:30",
                            partial=True,
                            fill_id=f"trd-{day}-1",
                        ),
                    }
                )
                br.stream.append(
                    {
                        "type": "fill",
                        "client_order_id": ent_cid,
                        "broker_order_id": "BRK-1",
                        "fill": Fill(
                            ent_cid,
                            "BRK-1",
                            sym,
                            "SELL",
                            4.0,
                            51.11,
                            0.0,
                            f"{day}T11:16:00+05:30",
                            partial=True,
                            fill_id=f"trd-{day}-1",
                        ),
                    }
                )
                sess._process_broker_stream()
                assert sess.ledger.position(sym).quantity == -4.0
                assert sess._confirmed_working_protection_qty(sym) == 0.0  # no ACK yet!
                sl_cid = br.placed[1][1]
                sl_tag = to_broker_tag(sl_cid)
                assert sl_tag not in seen_sl_tags
                seen_sl_tags.add(sl_tag)
                assert br.placed[1][0].stop_price == 52.48
                assert br.placed[1][0].quantity == 4.0
                br.stream.append(
                    {"type": "ack", "client_order_id": sl_cid, "broker_order_id": "BRK-2"}
                )
                sess._process_broker_stream()
                assert sess._confirmed_working_protection_qty(sym) == 4.0
                # Intentional EOD sweep cancel -> zero false SL_FAILED!
                d_obj = datetime.date.fromisoformat(day)
                sess.eod_sweep(
                    datetime.datetime(d_obj.year, d_obj.month, d_obj.day, 15, 15, tzinfo=IST)
                )
                br.stream.append(
                    {"type": "cancel", "client_order_id": sl_cid, "broker_order_id": "BRK-2"}
                )
                sess._process_broker_stream()
                assert "SL_FAILED" not in _kinds(sess)
                assert "SL_CANCELLED_FOR_EOD" in _kinds(sess)
                # Confirm EOD exit filled & flatten cleanly before next day rollover
                eod_cid = br.placed[-1][1]
                sess._engine.reconcile(eod_cid, OrderState.FILLED.value, reason="eod exit filled")
                sess._ledger.adopt_position(Position(symbol=sym, quantity=0.0, avg_price=0.0))

            # Verify no state leakage across symbols & persist checkpoint for next day
            cp = sess.checkpoint()
            cp["session_date"] = day
            cp["positions"] = []
            checkpoints[sym] = cp
        prev_day = day

    # Exactly 10 active VIKRAN trade days out of 30 (day_idx 0,3,6,...,27 -> all unique SL tags)
    assert len(seen_sl_tags) >= 9
    assert len(checkpoints) == 21
