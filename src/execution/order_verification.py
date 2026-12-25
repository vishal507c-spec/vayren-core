"""Four-stage order verification & protective SL audit tracker (BUG-04).

Every live order is traced strictly from independent evidence stages:
  Stage 1: Strategy intent (expected trigger, SL, qty, ref candle)
  Stage 2: Actual outgoing submission (after normalization/tick check; immutable)
  Stage 3: Broker confirmation (ONLY values actually returned by broker — NEVER
           copied from submission fields)
  Stage 4: Actual execution fills (trade_id, partial fills, avg px, slippage)

Comparison uses exact ``Decimal`` arithmetic (never float epsilon guesswork)
and distinguishes ``0`` vs ``None`` (missing/unknown) vs non-applicable.
Low-load by construction: zero polling loops, zero extra WebSocket connections,
and deduplicated REST verification hints only when WS confirmation is missing.
"""

from __future__ import annotations

import logging
import math
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any

logger = logging.getLogger(__name__)


class VerificationState(StrEnum):
    VERIFIED_MATCH = "VERIFIED_MATCH"
    VERIFIED_MISMATCH = "VERIFIED_MISMATCH"
    PENDING_CONFIRMATION = "PENDING_CONFIRMATION"
    UNVERIFIED = "UNVERIFIED"
    REJECTED = "REJECTED"
    CANCELLED = "CANCELLED"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    COMPLETED = "COMPLETED"


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _to_decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return d if d.is_finite() else None


def _to_opt_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _sym_equiv(left: str, right: str) -> bool:
    l_s = str(left or "").strip().upper()
    r_s = str(right or "").strip().upper()
    if not l_s or not r_s:
        return False
    if l_s == r_s:
        return True

    def _split(sym: str) -> tuple[str, str, str]:
        if ":" in sym:
            ex, _, t = sym.partition(":")
        else:
            ex, t = "", sym
        if t.endswith("-EQ") and len(t) > 3:
            return ex, t[:-3], "EQ"
        if "-" in t:
            b, _, ser = t.rpartition("-")
            return ex, b, ser
        return ex, t, "EQ"

    le, lb, ls = _split(l_s)
    re, rb, rs = _split(r_s)
    if lb != rb or ls != rs:
        return False
    if le and re:
        return le == re
    return (le in ("", "NSE")) and (re in ("", "NSE"))


def compare_price_exact(expected: Any, actual: Any, tick_size: Any = None) -> tuple[str, str]:
    """Compare expected vs broker-confirmed price with exact ``Decimal`` math.

    Returns ``(verdict, detail)`` where verdict is one of:
    ``"MATCH" | "MISMATCH" | "MISSING_ACTUAL" | "MISSING_EXPECTED"``.
    Distinguishes zero (``0.0``) from missing (``None``).
    """
    exp_d = _to_decimal(expected)
    act_d = _to_decimal(actual)
    if exp_d is None:
        return "MISSING_EXPECTED", "expected price absent"
    if act_d is None:
        return "MISSING_ACTUAL", "broker confirmation missing price"
    if act_d == exp_d:
        return "MATCH", f"{act_d} == {exp_d}"
    tick_d = _to_decimal(tick_size)
    if tick_d is not None and tick_d > 0:
        diff = act_d - exp_d
        return "MISMATCH", f"broker={act_d} != expected={exp_d} (diff={diff}, tick={tick_d})"
    return "MISMATCH", f"broker={act_d} != expected={exp_d} (diff={act_d - exp_d})"


@dataclass(frozen=True)
class StrategyIntentEvidence:
    strategy_name: str
    strategy_version: str
    symbol: str
    venue_symbol: str
    signal_timestamp: str
    expected_entry_trigger: float | None
    expected_protective_sl: float | None
    expected_order_type: str
    expected_quantity: float
    ref_candle_timestamp: str = ""
    ref_high: float | None = None
    ref_low: float | None = None


@dataclass(frozen=True)
class OrderSubmissionEvidence:
    client_order_id: str
    broker: str
    symbol: str
    side: str
    order_type: str
    quantity: float
    limit_price: float | None
    trigger_price: float | None
    product_type: str
    submitted_at: str


@dataclass(frozen=True)
class BrokerConfirmationEvidence:
    broker_order_id: str
    broker_status: str
    accepted_order_type: str | None
    accepted_trigger_price: float | None
    accepted_limit_price: float | None
    accepted_quantity: float | None
    pending_quantity: float | None
    filled_quantity: float | None
    rejection_reason: str
    broker_timestamp: str
    confirmation_source: str  # ws_on_orders | rest_order_book | broker_response


@dataclass(frozen=True)
class ExecutionFillEvidence:
    trade_id: str
    execution_price: float
    fill_qty: float
    execution_timestamp: str
    side: str


@dataclass
class OrderAuditRecord:
    client_order_id: str
    intent_id: str
    is_protective_sl: bool
    intent: StrategyIntentEvidence | None = None
    submission: OrderSubmissionEvidence | None = None
    confirmations: list[BrokerConfirmationEvidence] = field(default_factory=list)
    fills: list[ExecutionFillEvidence] = field(default_factory=list)
    modifications: list[dict[str, Any]] = field(default_factory=list)
    verification_state: VerificationState = VerificationState.PENDING_CONFIRMATION
    mismatches: list[str] = field(default_factory=list)
    history: list[dict[str, Any]] = field(default_factory=list)
    exit_reason: str = ""
    gross_pnl: float | None = None
    charges: float | None = None
    net_pnl: float | None = None
    _seen_conf_keys: set[tuple[Any, ...]] = field(default_factory=set)
    _seen_fill_keys: set[str] = field(default_factory=set)

    @property
    def latest_confirmation(self) -> BrokerConfirmationEvidence | None:
        return self.confirmations[-1] if self.confirmations else None

    @property
    def total_filled_qty(self) -> float:
        return float(sum((_to_decimal(f.fill_qty) or Decimal(0)) for f in self.fills))

    @property
    def avg_execution_price(self) -> float | None:
        if not self.fills:
            return None
        tot_qty = Decimal(0)
        tot_val = Decimal(0)
        for f in self.fills:
            q = _to_decimal(f.fill_qty)
            p = _to_decimal(f.execution_price)
            if q is not None and p is not None and q > 0:
                tot_qty += q
                tot_val += q * p
        if tot_qty <= 0:
            return None
        return float(tot_val / tot_qty)

    @property
    def entry_slippage(self) -> float | None:
        avg_px = self.avg_execution_price
        if avg_px is None or self.submission is None or self.is_protective_sl:
            return None
        trig = _to_decimal(self.submission.trigger_price)
        if trig is None or trig <= 0:
            return None
        avg_d = _to_decimal(avg_px)
        assert avg_d is not None
        # Signed execution minus trigger (SELL filled below trigger < 0 adverse).
        return float(avg_d - trig)

    def to_dict(self) -> dict[str, Any]:
        return {
            "client_order_id": self.client_order_id,
            "intent_id": self.intent_id,
            "is_protective_sl": self.is_protective_sl,
            "intent": asdict(self.intent) if self.intent is not None else None,
            "submission": asdict(self.submission) if self.submission is not None else None,
            "confirmations": [asdict(c) for c in self.confirmations],
            "fills": [asdict(f) for f in self.fills],
            "modifications": list(self.modifications),
            "verification_state": self.verification_state.value,
            "mismatches": list(self.mismatches),
            "history": list(self.history),
            "exit_reason": self.exit_reason,
            "gross_pnl": self.gross_pnl,
            "charges": self.charges,
            "net_pnl": self.net_pnl,
        }


class OrderAuditTracker:
    """In-memory + checkpoint-persistable 4-stage verification engine."""

    def __init__(self) -> None:
        self._records: dict[str, OrderAuditRecord] = {}
        self._last_rest_check_mono: dict[str, float] = {}

    def get(self, client_order_id: str) -> OrderAuditRecord | None:
        return self._records.get(str(client_order_id or "").strip())

    def all_records(self) -> tuple[OrderAuditRecord, ...]:
        return tuple(self._records.values())

    def record_intent_and_submission(
        self,
        *,
        client_order_id: str,
        intent_id: str,
        is_protective_sl: bool,
        intent: StrategyIntentEvidence | None,
        submission: OrderSubmissionEvidence,
    ) -> OrderAuditRecord:
        cid = str(client_order_id).strip()
        existing = self._records.get(cid)
        if existing is not None and existing.submission is not None:
            # Never overwrite original submission evidence on retry/recovery!
            return existing
        rec = existing or OrderAuditRecord(
            client_order_id=cid,
            intent_id=str(intent_id),
            is_protective_sl=bool(is_protective_sl),
        )
        if rec.intent is None and intent is not None:
            rec.intent = intent
        if rec.submission is None:
            rec.submission = submission
            rec.history.append(
                {
                    "stage": "SUBMISSION",
                    "ts": submission.submitted_at,
                    "order_type": submission.order_type,
                    "trigger_price": submission.trigger_price,
                    "limit_price": submission.limit_price,
                    "quantity": submission.quantity,
                }
            )
        self._records[cid] = rec
        return rec

    def record_modification(
        self,
        client_order_id: str,
        *,
        new_quantity: float | None = None,
        new_trigger_price: float | None = None,
        new_limit_price: float | None = None,
        reason: str = "",
        timestamp: str = "",
    ) -> OrderAuditRecord | None:
        """Append modification event without ever erasing original submission."""
        rec = self._records.get(str(client_order_id).strip())
        if rec is None:
            return None
        ev = {
            "ts": timestamp or _utc_now(),
            "new_quantity": _to_opt_float(new_quantity),
            "new_trigger_price": _to_opt_float(new_trigger_price),
            "new_limit_price": _to_opt_float(new_limit_price),
            "reason": str(reason or ""),
        }
        rec.modifications.append(ev)
        rec.history.append({"stage": "MODIFICATION", **ev})
        return rec

    def record_broker_confirmation(
        self,
        client_order_id: str,
        *,
        broker_order_id: str = "",
        broker_status: str = "",
        accepted_order_type: str | None = None,
        accepted_trigger_price: float | None = None,
        accepted_limit_price: float | None = None,
        accepted_quantity: float | None = None,
        pending_quantity: float | None = None,
        filled_quantity: float | None = None,
        rejection_reason: str = "",
        broker_timestamp: str = "",
        confirmation_source: str = "ws_on_orders",
        tick_size: float | None = None,
    ) -> OrderAuditRecord | None:
        """Record ONLY independently broker-returned confirmation fields.

        Deduplicates repeated WS frames cleanly and never downgrades a terminal
        confirmation when an out-of-order frame arrives later.
        """
        cid = str(client_order_id or "").strip()
        rec = self._records.get(cid)
        if rec is None:
            return None
        status_up = str(broker_status or "").strip().upper()
        conf = BrokerConfirmationEvidence(
            broker_order_id=str(broker_order_id or ""),
            broker_status=status_up,
            accepted_order_type=(
                str(accepted_order_type).strip().upper()
                if accepted_order_type is not None and str(accepted_order_type).strip()
                else None
            ),
            accepted_trigger_price=_to_opt_float(accepted_trigger_price),
            accepted_limit_price=_to_opt_float(accepted_limit_price),
            accepted_quantity=_to_opt_float(accepted_quantity),
            pending_quantity=_to_opt_float(pending_quantity),
            filled_quantity=_to_opt_float(filled_quantity),
            rejection_reason=str(rejection_reason or ""),
            broker_timestamp=str(broker_timestamp or ""),
            confirmation_source=str(confirmation_source or "unknown"),
        )
        conf_key = (
            conf.broker_order_id,
            conf.broker_status,
            conf.accepted_order_type,
            conf.accepted_trigger_price,
            conf.accepted_limit_price,
            conf.accepted_quantity,
            conf.pending_quantity,
            conf.filled_quantity,
            conf.confirmation_source,
        )
        if conf_key in rec._seen_conf_keys:
            return rec
        rec._seen_conf_keys.add(conf_key)

        # Ignore stale working frames arriving after a terminal state.
        was_terminal = rec.verification_state in (
            VerificationState.REJECTED,
            VerificationState.CANCELLED,
            VerificationState.COMPLETED,
        )
        rec.confirmations.append(conf)
        rec.history.append(
            {
                "stage": "BROKER_CONFIRMATION",
                "ts": conf.broker_timestamp or _utc_now(),
                "source": conf.confirmation_source,
                "status": conf.broker_status,
                "order_type": conf.accepted_order_type,
                "trigger_price": conf.accepted_trigger_price,
                "quantity": conf.accepted_quantity,
                "filled_qty": conf.filled_quantity,
            }
        )
        if was_terminal and status_up in (
            "OPEN",
            "WORKING",
            "PENDING",
            "TRIGGER_PENDING",
            "ACKNOWLEDGED",
            "TRANSIT",
        ):
            return rec

        self._evaluate_confirmation(rec, conf, tick_size=tick_size)
        return rec

    def _evaluate_confirmation(
        self,
        rec: OrderAuditRecord,
        conf: BrokerConfirmationEvidence,
        *,
        tick_size: float | None = None,
    ) -> None:
        mismatches: list[str] = []
        sub = rec.submission
        st = conf.broker_status
        if st in ("REJECTED", "REJECT"):
            rec.verification_state = VerificationState.REJECTED
            if conf.rejection_reason:
                mismatches.append(f"REJECTED: {conf.rejection_reason}")
            rec.mismatches = mismatches
            return
        if st in ("CANCELLED", "CANCELED", "EXPIRED"):
            rec.verification_state = VerificationState.CANCELLED
            rec.mismatches = mismatches
            return

        # Determine latest expected trigger/quantity (respecting confirmed modifications).
        exp_trigger = sub.trigger_price if sub is not None else None
        exp_qty = sub.quantity if sub is not None else None
        exp_otype = sub.order_type if sub is not None else None
        for mod in rec.modifications:
            if mod.get("new_trigger_price") is not None:
                exp_trigger = float(mod["new_trigger_price"])
            if mod.get("new_quantity") is not None:
                exp_qty = float(mod["new_quantity"])

        if exp_otype in ("STOP_MARKET", "STOP_LIMIT", "SL-M", "SL"):
            verdict, detail = compare_price_exact(
                exp_trigger, conf.accepted_trigger_price, tick_size
            )
            if verdict == "MISMATCH":
                mismatches.append(f"TRIGGER_MISMATCH: {detail}")
            elif verdict == "MISSING_ACTUAL":
                mismatches.append("MISSING_BROKER_TRIGGER")
        if exp_otype and conf.accepted_order_type and conf.accepted_order_type != exp_otype:
            mismatches.append(
                f"ORDER_TYPE_MISMATCH: broker={conf.accepted_order_type} != submitted={exp_otype}"
            )
        if (
            exp_qty is not None
            and conf.accepted_quantity is not None
            and _to_decimal(conf.accepted_quantity) != _to_decimal(exp_qty)
        ):
            mismatches.append(
                f"QTY_MISMATCH: broker={conf.accepted_quantity} != submitted={exp_qty}"
            )

        rec.mismatches = mismatches
        if any(
            m.startswith(("TRIGGER_MISMATCH", "ORDER_TYPE_MISMATCH", "QTY_MISMATCH"))
            for m in mismatches
        ):
            rec.verification_state = VerificationState.VERIFIED_MISMATCH
            return
        # Initial synchronous HTTP broker ack only returns order_id/status (no
        # trigger/order_type fields yet); keep PENDING_CONFIRMATION until WS or
        # REST order-book confirmation arrives instead of falsely marking UNVERIFIED.
        if conf.confirmation_source == "broker_response" and conf.accepted_trigger_price is None:
            rec.mismatches = [m for m in mismatches if m != "MISSING_BROKER_TRIGGER"]
            rec.verification_state = VerificationState.PENDING_CONFIRMATION
            return
        if "MISSING_BROKER_TRIGGER" in mismatches:
            rec.verification_state = VerificationState.UNVERIFIED
            return
        if st in ("FILLED", "TRADED", "COMPLETE"):
            rec.verification_state = VerificationState.COMPLETED
            return
        if st in ("PARTIALLY_FILLED", "PARTIAL") or (
            conf.filled_quantity is not None
            and conf.filled_quantity > 0.0
            and exp_qty is not None
            and conf.filled_quantity < exp_qty
        ):
            rec.verification_state = VerificationState.PARTIALLY_FILLED
            return
        if sub is not None and exp_otype in ("STOP_MARKET", "STOP_LIMIT", "SL-M", "SL"):
            if conf.accepted_trigger_price is not None and conf.accepted_order_type is not None:
                rec.verification_state = VerificationState.VERIFIED_MATCH
            else:
                rec.verification_state = VerificationState.UNVERIFIED
        else:
            rec.verification_state = VerificationState.VERIFIED_MATCH

    def record_execution(
        self,
        client_order_id: str,
        *,
        trade_id: str,
        execution_price: float,
        fill_qty: float,
        execution_timestamp: str,
        side: str,
        exit_reason: str = "",
        charges: float | None = None,
    ) -> OrderAuditRecord | None:
        """Record actual fill (Stage 4); execution slippage != trigger mismatch."""
        rec = self._records.get(str(client_order_id).strip())
        if rec is None:
            return None
        key = str(trade_id or f"{execution_timestamp}:{fill_qty}:{execution_price}")
        if key in rec._seen_fill_keys:
            return rec
        rec._seen_fill_keys.add(key)
        fill = ExecutionFillEvidence(
            trade_id=str(trade_id or ""),
            execution_price=float(execution_price),
            fill_qty=float(fill_qty),
            execution_timestamp=str(execution_timestamp or ""),
            side=str(side or "").upper(),
        )
        rec.fills.append(fill)
        if exit_reason:
            rec.exit_reason = exit_reason
        if charges is not None:
            rec.charges = float(charges)
        rec.history.append(
            {
                "stage": "EXECUTION",
                "ts": fill.execution_timestamp or _utc_now(),
                "trade_id": fill.trade_id,
                "price": fill.execution_price,
                "qty": fill.fill_qty,
                "side": fill.side,
            }
        )
        # Preserve VERIFIED_MISMATCH if a trigger defect was already detected!
        if rec.verification_state != VerificationState.VERIFIED_MISMATCH:
            exp_qty = rec.submission.quantity if rec.submission is not None else None
            if exp_qty is not None and rec.total_filled_qty + 1e-9 < exp_qty:
                rec.verification_state = VerificationState.PARTIALLY_FILLED
            else:
                rec.verification_state = VerificationState.COMPLETED
        return rec

    def should_request_rest_confirmation(
        self, client_order_id: str, now_mono: float, *, cooldown_s: float = 5.0
    ) -> bool:
        """Rate-limited dedupe gate: WS-verified orders trigger 0 REST calls."""
        rec = self._records.get(str(client_order_id).strip())
        if rec is None:
            return False
        if rec.verification_state in (
            VerificationState.VERIFIED_MATCH,
            VerificationState.VERIFIED_MISMATCH,
            VerificationState.REJECTED,
            VerificationState.CANCELLED,
            VerificationState.COMPLETED,
        ):
            return False
        last = self._last_rest_check_mono.get(client_order_id, float("-inf"))
        if now_mono - last < max(0.0, cooldown_s):
            return False
        self._last_rest_check_mono[client_order_id] = now_mono
        return True

    @staticmethod
    def verify_protective_sl(
        *,
        symbol: str,
        position_qty: float,
        expected_stop_price: float | None,
        broker_orders: list[dict[str, Any]],
        tick_size: float | None = None,
    ) -> tuple[VerificationState, tuple[str, ...]]:
        """Verify live protective SL coverage strictly from broker order rows."""
        if abs(position_qty) <= 1e-9:
            return VerificationState.VERIFIED_MATCH, ()
        required_side = "SELL" if position_qty > 0 else "BUY"
        required_qty = abs(position_qty)
        working_statuses = frozenset(
            {"OPEN", "WORKING", "PENDING", "TRIGGER_PENDING", "ACKNOWLEDGED", "TRANSIT", "6"}
        )
        stop_types = frozenset({"STOP_MARKET", "SL-M", "SL", "STOP_LIMIT", "SL-L", "3", "4"})
        issues: list[str] = []
        matched_working: list[dict[str, Any]] = []
        for row in broker_orders:
            rsym = str(row.get("symbol") or "")
            if not _sym_equiv(symbol, rsym):
                continue
            otype = str(row.get("order_type") or row.get("type") or "").strip().upper()
            if otype not in stop_types:
                continue
            side_raw = str(row.get("side") or "").strip().upper()
            side = {"1": "BUY", "-1": "SELL"}.get(side_raw, side_raw)
            if side != required_side:
                continue
            status = str(row.get("status") or "").strip().upper()
            if status in ("REJECTED", "REJECT"):
                issues.append(f"REJECTED_SL:{row.get('broker_order_id', '')}")
                continue
            if status in ("CANCELLED", "CANCELED", "EXPIRED"):
                issues.append(f"UNEXPECTED_CANCELLATION:{row.get('broker_order_id', '')}")
                continue
            if status not in working_statuses:
                continue
            matched_working.append(row)

        if not matched_working:
            if not issues:
                issues.append("MISSING_SL")
            return VerificationState.UNVERIFIED, tuple(issues)

        if len(matched_working) > 1:
            issues.append(f"DUPLICATE_PROTECTIVE_SL:count={len(matched_working)}")

        total_rem = Decimal(0)
        has_mismatch = False
        has_missing_trigger = False
        for row in matched_working:
            qty = _to_decimal(row.get("quantity", row.get("qty"))) or Decimal(0)
            filled = _to_decimal(row.get("filled_qty", row.get("filledQty"))) or Decimal(0)
            rem = _to_decimal(row.get("remaining_qty", row.get("remainingQuantity")))
            if rem is None:
                rem = max(Decimal(0), qty - filled)
            total_rem += max(Decimal(0), rem)
            raw_trig = row.get("trigger_price") if "trigger_price" in row else row.get("stopPrice")
            verdict, detail = compare_price_exact(expected_stop_price, raw_trig, tick_size)
            if verdict == "MISSING_ACTUAL":
                has_missing_trigger = True
                issues.append("MISSING_BROKER_TRIGGER")
            elif verdict == "MISMATCH":
                has_mismatch = True
                issues.append(f"INCORRECT_SL_PRICE:{detail}")

        req_d = _to_decimal(required_qty) or Decimal(0)
        if total_rem < req_d:
            has_mismatch = True
            issues.append(f"UNPROTECTED_REMAINING_QTY:covered={total_rem}<required={req_d}")
        elif total_rem > req_d:
            has_mismatch = True
            issues.append(f"INCORRECT_QUANTITY:covered={total_rem}>required={req_d}")

        if has_mismatch or len(matched_working) > 1:
            return VerificationState.VERIFIED_MISMATCH, tuple(issues)
        if has_missing_trigger:
            return VerificationState.UNVERIFIED, tuple(issues)
        return VerificationState.VERIFIED_MATCH, ()

    def export_state(self) -> dict[str, dict[str, Any]]:
        return {cid: rec.to_dict() for cid, rec in self._records.items()}

    def restore_state(self, data: dict[str, Any]) -> None:
        if not isinstance(data, dict):
            return
        for cid, raw in data.items():
            if not isinstance(raw, dict):
                continue
            intent_raw = raw.get("intent")
            sub_raw = raw.get("submission")
            intent = StrategyIntentEvidence(**intent_raw) if isinstance(intent_raw, dict) else None
            submission = OrderSubmissionEvidence(**sub_raw) if isinstance(sub_raw, dict) else None
            confs = [
                BrokerConfirmationEvidence(**c)
                for c in (raw.get("confirmations") or ())
                if isinstance(c, dict)
            ]
            fills = [
                ExecutionFillEvidence(**f) for f in (raw.get("fills") or ()) if isinstance(f, dict)
            ]
            try:
                vstate = VerificationState(
                    str(raw.get("verification_state") or "PENDING_CONFIRMATION")
                )
            except ValueError:
                vstate = VerificationState.PENDING_CONFIRMATION
            rec = OrderAuditRecord(
                client_order_id=str(raw.get("client_order_id") or cid),
                intent_id=str(raw.get("intent_id") or ""),
                is_protective_sl=bool(raw.get("is_protective_sl", False)),
                intent=intent,
                submission=submission,
                confirmations=confs,
                fills=fills,
                modifications=list(raw.get("modifications") or ()),
                verification_state=vstate,
                mismatches=list(raw.get("mismatches") or ()),
                history=list(raw.get("history") or ()),
                exit_reason=str(raw.get("exit_reason") or ""),
                gross_pnl=_to_opt_float(raw.get("gross_pnl")),
                charges=_to_opt_float(raw.get("charges")),
                net_pnl=_to_opt_float(raw.get("net_pnl")),
            )
            for c in confs:
                rec._seen_conf_keys.add(
                    (
                        c.broker_order_id,
                        c.broker_status,
                        c.accepted_order_type,
                        c.accepted_trigger_price,
                        c.accepted_limit_price,
                        c.accepted_quantity,
                        c.pending_quantity,
                        c.filled_quantity,
                        c.confirmation_source,
                    )
                )
            for f in fills:
                rec._seen_fill_keys.add(
                    str(f.trade_id or f"{f.execution_timestamp}:{f.fill_qty}:{f.execution_price}")
                )
            self._records[rec.client_order_id] = rec


__all__ = [
    "BrokerConfirmationEvidence",
    "ExecutionFillEvidence",
    "OrderAuditRecord",
    "OrderAuditTracker",
    "OrderSubmissionEvidence",
    "StrategyIntentEvidence",
    "VerificationState",
    "compare_price_exact",
]
