"""LiveSession — the composed execution pipeline (one instance, one mode).

Pipeline per market event (synchronous, deterministic):

    provider.poll → normalizer → attention → driver.on_candle
      → signal → intent → risk → planner → engine → broker
      → fills → portfolio → journal (+ optional bus events)

Startup order is enforced: RECOVER → RECONCILE → VALIDATE → WARMUP → READY.
Orders are impossible before READY. Multi-strategy: one StrategyContext per
registration, isolated state, shared deterministic clock sequence.
"""

from __future__ import annotations

import json
import math
import threading
import time
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta, timezone
from math import ceil, floor
from pathlib import Path
from typing import Any, cast

from broker.error_taxonomy import classify_exception
from broker.order_tag import from_broker_tag
from execution.adaptive.attention import AttentionConfig, AttentionFilter
from execution.adaptive.confidence import ConfidenceInput, ConfidencePolicy
from execution.adaptive.memory import Incident, LongTermMemory, WorkingMemory
from execution.broker.adapter import BrokerAdapter
from execution.broker.factory import resolve_broker
from execution.engine import ExecutionEngine
from execution.events import (
    CandleEvent,
    HeartbeatEvent,
    MarketEvent,
    OrderAcknowledged,
    OrderFill,
    OrderPlanned,
    OrderRejected,
    OrderSubmitted,
    PositionUpdated,
    RiskApproved,
    RiskDenied,
    SignalGenerated,
)
from execution.journal import ExecutionJournal, LatencyTracker
from execution.market_data.health_policy import (
    DEFAULT_SESSION_END,
    DEFAULT_SESSION_START,
    MarketDataHealthPolicy,
    active_session_window,
    is_post_session_candle,
    is_pre_session_candle,
    session_interval_index,
    venue_datetime,
)
from execution.market_data.normalizer import NormalizerConfig, StreamNormalizer
from execution.market_data.provider import MarketDataProvider
from execution.models.contract import StrategyRuntimeContract
from execution.models.intent import (
    ExecutionIntent,
    StrategySignal,
    make_session_intent_id,
)
from execution.models.order import BrokerOrder, Fill, OrderPlan, OrderState
from execution.models.position import Position
from execution.modes import ExecutionMode, LiveArm, LiveModeError, ModeGates, arm_transition
from execution.native_execution import (
    native_check_live_readiness_basic,
    native_default_quantity,
)
from execution.native_order_state import TERMINAL_STATES
from execution.order_verification import (
    OrderAuditTracker,
    OrderSubmissionEvidence,
    StrategyIntentEvidence,
    VerificationState,
)
from execution.planner import ExecutionPreferences, OrderPlanner
from execution.portfolio.ledger import PositionLedger
from execution.portfolio.reconcile import (
    ReconciliationMismatch,
    ReconciliationReport,
    ReconciliationState,
    reconcile_orders,
    reconcile_positions,
)
from execution.protection import (
    ProtectionPlan,
    ProtectionState,
    advance,
    prepare_plan,
)
from execution.recovery import RecoveryCoordinator
from execution.regime import StatisticalRegimeDetector
from execution.replay import LiveEventRecorder
from execution.runtime.inspector import inspect_strategy
from execution.runtime.lifecycle import LifecycleError, LifecycleState, StrategyLifecycle
from execution.runtime.strategy_runtime import (
    LiveStrategyDriver,
    StrategyContext,
    is_older_or_equal,
    normalize_stamp,
    parse_iso_epoch,
)
from execution.safety import SafetySnapshot, SlProtectionTracker, build_safety_snapshot
from market import Bar, timeframe_seconds
from risk import KillSwitch, RiskEngine, RiskPolicy, RiskRequest
from risk.sizing import (
    BrokerCapital,
    SizingVerdict,
    size_position,
    validate_planned_quantity,
)
from strategy import StrategyDefinition, StrategyLogic, StrategyParameters, StrategyState

VENUE_TZ = timezone(timedelta(hours=5, minutes=30))

#: Original v5.3.0 time constants (SystemConfig): EOD_TIME = 15:15; FNO_EXIT_TIME = 15:08.
_EOD_EXIT_MINUTES = 15 * 60 + 15
_FNO_EXIT_MINUTES = 15 * 60 + 8


def ist_session_date() -> str:
    """Current NSE/IST trading-session date (YYYY-MM-DD)."""
    return datetime.now(VENUE_TZ).strftime("%Y-%m-%d")


def _compact_session_date(day: str | None = None) -> str:
    """Compact YYYYMMDD token for session-qualified order identities."""
    return str(day or ist_session_date()).replace("-", "")[:8]


def _is_obr_c1c4_engine(eng: Any) -> bool:
    """True for real OBR C1C4 engine instances (v5.3.0 SELL SL-M contract)."""
    return (
        eng is not None
        and hasattr(eng, "ccSellSet")
        and hasattr(eng, "ccSellLow")
        and hasattr(eng, "refHigh")
    )


def _is_obr_c1c4_context(context: StrategyContext) -> bool:
    """True when ``context`` runs the OBR C1C4 strategy engine."""
    return _is_obr_c1c4_engine(getattr(getattr(context, "logic", None), "engine", None))


def _is_obr_entry_signal(
    context: StrategyContext, signal: StrategySignal, ledger_qty: float
) -> bool:
    """True when ``signal`` would open a new OBR C1C4 position."""
    if not _is_obr_c1c4_context(context):
        return False
    raw_side = str(getattr(signal, "side", "") or "").upper()
    if raw_side == "CLOSE":
        return False
    return ledger_qty == 0.0


def _engine_date_key_iso(eng: Any) -> str | None:
    """Normalize strategy engine ``prev_date_key`` to ``YYYY-MM-DD`` or ``None``."""
    raw = getattr(eng, "prev_date_key", None)
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw.date().isoformat()
    if hasattr(raw, "isoformat"):
        try:
            text = str(raw.isoformat())[:10]
            if len(text) == 10 and text[4] == "-" and text[7] == "-":
                return text
        except Exception:
            return None
    text = str(raw).strip()[:10]
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        return text
    return None


def _overflow_count(value: object) -> int:
    """Coerce a provider's drop counter to a non-negative int (fail closed)."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


class _RealClock:
    """Real UTC timestamps for order history (no synthetic 1970 epochs)."""

    @staticmethod
    def now_iso() -> str:
        return datetime.now(UTC).isoformat()


#: Broker-reported order states that mean the order is FINISHED at the venue.
#: A row with any other (or no) status is still worked by the venue and
#: therefore belongs to the broker's OPEN order set.
_BROKER_CLOSED_STATUSES = frozenset(
    {"FILLED", "TRADED", "COMPLETE", "REJECTED", "REJECT", "CANCELLED", "CANCELED", "EXPIRED"}
)
_BROKER_WORKING_STATUSES = frozenset(
    {"OPEN", "WORKING", "PENDING", "TRIGGER_PENDING", "ACKNOWLEDGED", "TRANSIT", "6"}
)
_STOP_ORDER_TYPES = frozenset({"STOP_MARKET", "SL-M", "SL", "STOP_LIMIT", "SL-L", "3", "4"})


def _candle_key(symbol: str, timeframe: str, timestamp: str) -> tuple[str, str, str]:
    """Stable candle identity: (symbol, timeframe, normalized_timestamp)."""
    return (
        str(symbol).strip().upper(),
        str(timeframe or "").strip().lower(),
        normalize_stamp(str(timestamp)),
    )


def _interval_clock_label(session_start: str, interval_seconds: float, slot: int) -> str:
    """Human-readable exchange-clock label for one session interval slot."""
    try:
        hour_text, minute_text = session_start.split(":", 1)
        start_seconds = int(hour_text) * 3600 + int(minute_text) * 60
    except (AttributeError, TypeError, ValueError):
        return f"slot {slot}"
    total = start_seconds + int(slot * interval_seconds)
    return f"{total // 3600:02d}:{(total % 3600) // 60:02d}"


def _validated_session_history(
    bars: Sequence[Bar],
    *,
    session_start: str,
    interval_seconds: float,
    ref_index: int,
    session_date: str,
) -> tuple[list[Bar], str]:
    """Return interval-aligned session bars, or ``([], reason)`` if a required anchor is missing.

    Selection is by exchange-session interval, never by received ordinal. A
    missing C1/reference/C4 slot is reported and never replaced by a later
    candle; a gap after C4 is tolerated (the reference is already locked).
    Validation is per symbol so a late-starting symbol can never be fed as if
    its first candle were C1.
    """
    by_symbol: dict[str, dict[int, Bar]] = {}
    for bar in bars:
        stamp = venue_datetime(bar.timestamp)
        if stamp is None or stamp.date().isoformat() != session_date:
            continue
        if is_pre_session_candle(bar.timestamp, session_start):
            continue
        slot = session_interval_index(
            bar.timestamp, session_start=session_start, interval_seconds=interval_seconds
        )
        if slot is None:
            continue
        by_symbol.setdefault(bar.symbol, {}).setdefault(slot, bar)
    if not by_symbol:
        return [], "no completed exchange-session candles recovered"
    for symbol, slots_by_index in by_symbol.items():
        last_slot = max(slots_by_index)
        required_through = min(last_slot, max(0, ref_index))
        missing = [slot for slot in range(required_through + 1) if slot not in slots_by_index]
        if missing:
            labels = ", ".join(
                _interval_clock_label(session_start, interval_seconds, slot) for slot in missing
            )
            return (
                [],
                f"missing required exchange-session candle(s) for {symbol}: {labels}",
            )
    ordered = sorted(
        (bar for slots_by_index in by_symbol.values() for bar in slots_by_index.values()),
        key=lambda b: (parse_iso_epoch(b.timestamp), str(b.timestamp), b.symbol),
    )
    return ordered, ""


def _symbol_parts(symbol: str) -> tuple[str, str]:
    """Return ``(EXCHANGE, BASE_TICKER)`` ignoring venue series suffixes like ``-EQ``."""
    raw = str(symbol or "").strip().upper()
    if not raw:
        return "", ""
    if ":" in raw:
        exchange, ticker = raw.split(":", 1)
    else:
        exchange, ticker = "", raw
    base = ticker[:-3] if ticker.endswith("-EQ") and len(ticker) > 3 else ticker
    return exchange, base


def _symbols_equivalent(left: str, right: str) -> bool:
    """True when two symbols refer to the same instrument across venue/canonical forms."""
    if not left or not right:
        return False
    if left == right:
        return True
    l_ex, l_base = _symbol_parts(left)
    r_ex, r_base = _symbol_parts(right)
    if not l_base or l_base != r_base:
        return False
    return l_ex == r_ex or not l_ex or not r_ex


def _normalize_fill_symbol(fill: Any, symbol: str) -> Fill:
    """Coerce any fill object (dataclass or SimpleNamespace) onto canonical ``symbol``."""
    return Fill(
        client_order_id=str(getattr(fill, "client_order_id", "") or ""),
        broker_order_id=getattr(fill, "broker_order_id", None),
        symbol=symbol,
        side=str(getattr(fill, "side", "") or ""),
        fill_qty=float(getattr(fill, "fill_qty", 0.0) or 0.0),
        fill_price=float(getattr(fill, "fill_price", 0.0) or 0.0),
        commission=float(getattr(fill, "commission", 0.0) or 0.0),
        timestamp=str(getattr(fill, "timestamp", "") or ""),
        partial=bool(getattr(fill, "partial", False)),
        fill_id=str(getattr(fill, "fill_id", "") or ""),
    )


def _is_uncertainty_error(exc: Exception) -> bool:
    """True when an order-submission exception leaves the broker outcome unknown."""
    kind, _ = classify_exception(exc)
    return (
        kind in ("TIMEOUT", "NETWORK", "RATE_LIMITED")
        or getattr(exc, "code", "") in ("NETWORK_ERROR", "NETWORK", "TIMEOUT", "DISCONNECTED")
        or isinstance(exc, (TimeoutError, ConnectionError, OSError))
        or any(
            token in str(exc).lower()
            for token in ("timeout", "timed out", "unreachable", "network")
        )
    )


def _extract_broker_qty(payload: dict[str, Any]) -> float:
    """Parse broker position quantity across schemas (``quantity`` or FYERS ``netQty``)."""
    raw = payload.get("quantity")
    if raw is None:
        for key in ("netQty", "qty", "netqty", "netQuantity"):
            val = payload.get(key)
            if val is not None:
                raw = val
                break
    try:
        return float(raw) if raw is not None else 0.0
    except (TypeError, ValueError):
        return 0.0


def _reconciled_order_state(status: str) -> str:
    """The local order state that matches a broker-reported status.

    The broker's word is kept — a filled order is FILLED, a rejected one is
    REJECTED, an expired one is EXPIRED. Only a status the engine cannot
    name becomes ACKNOWLEDGED (the venue still works that order).
    """
    text = str(status or "").strip().upper()
    if text in ("FILLED", "TRADED", "COMPLETE"):
        return OrderState.FILLED.value
    if text in ("REJECTED", "REJECT"):
        return OrderState.REJECTED.value
    if text in ("CANCELLED", "CANCELED"):
        return OrderState.CANCELLED.value
    if text == "EXPIRED":
        return OrderState.EXPIRED.value
    return OrderState.ACKNOWLEDGED.value


def _normalize_product(raw: Any) -> str:
    """Normalize venue product strings into comparable tokens (empty if absent)."""
    text = str(raw or "").strip().upper()
    if text in ("MIS", "INTRADAY", "INTRA"):
        return "INTRADAY"
    if text in ("CNC", "DELIVERY"):
        return "CNC"
    if text in ("NRML", "MARGIN"):
        return "MARGIN"
    return text


def _row_matches_scope(
    row: dict[str, Any],
    *,
    session_account: str,
    session_product: str,
) -> bool:
    """True when a broker row matches non-empty account and product scopes."""
    row_acct = str(row.get("account_id") or row.get("fy_id") or row.get("clientId") or "").strip()
    if session_account and row_acct and row_acct != session_account:
        return False
    row_prod = _normalize_product(row.get("product") or row.get("productType"))
    return not (session_product and row_prod and row_prod != session_product)


def _build_broker_fill_id(row: dict[str, Any], *, source: str) -> str:
    """Construct a stable broker fill identifier for idempotent reconciliation."""
    if source == "trade":
        trade_id = str(row.get("trade_id") or row.get("tradeNumber") or "").strip()
        if trade_id:
            return f"trade:{trade_id}"
        bid = str(row.get("broker_order_id") or row.get("orderNumber") or "").strip()
        ts = str(row.get("timestamp") or row.get("orderDateTime") or "").strip()
        qty = float(row.get("quantity", 0.0) or 0.0)
        if bid:
            return f"trade:{bid}:{ts}:{qty:g}"
        return ""
    bid = str(row.get("broker_order_id") or "").strip()
    cid = str(row.get("client_order_id") or "").strip()
    qty = float(row.get("filled_qty", row.get("filled_quantity", 0.0)) or 0.0)
    ident = bid or cid
    return f"order:{ident}:{qty:g}" if ident and qty > 0.0 else ""


def _parse_broker_timestamp_date(raw: Any) -> str:
    """Return ``YYYY-MM-DD`` in IST when ``raw`` has a parseable timestamp, else ``""``."""
    text = str(raw or "").strip()
    if not text:
        return ""
    for fmt in ("%d-%b-%Y %H:%M:%S", "%d-%b-%Y", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(text[:19], fmt)
            return dt.strftime("%Y-%m-%d")
        except ValueError:
            continue
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            return dt.strftime("%Y-%m-%d")
        return dt.astimezone(VENUE_TZ).strftime("%Y-%m-%d")
    except ValueError:
        return ""


def _trade_sort_key(row: dict[str, Any], index: int) -> tuple[str, str, int]:
    """Deterministic chronological/id sort key for permutation-invariant replay."""
    ts = str(row.get("timestamp") or row.get("orderDateTime") or row.get("order_date_time") or "")
    parsed_iso = ts
    for fmt in ("%d-%b-%Y %H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            parsed_iso = datetime.strptime(ts.strip()[:19], fmt).strftime("%Y-%m-%d %H:%M:%S")
            break
        except ValueError:
            continue
    fid = str(
        row.get("trade_id")
        or row.get("tradeNumber")
        or row.get("broker_order_id")
        or row.get("orderNumber")
        or ""
    )
    return (parsed_iso, fid, index)


_PRESERVED_JOURNAL_KINDS: frozenset[str] = frozenset(
    {
        "SL_SENT",
        "ORDER_SUBMITTED",
        "SL_ACKNOWLEDGED",
        "ORDER_ACK",
        "ORDER_CANCELLED",
        "SL_CANCELLED",
        "ORDER_REJECTED",
        "ORDER_EXPIRED",
        "SL_FINISHED_AT_VENUE",
        "FILL",
        "MANUAL_BROKER_EXIT_RECORDED",
    }
)
_PRESERVED_KIND_BYTES: tuple[bytes, ...] = (
    b'"SL_',
    b'"ORDER_',
    b'"FILL"',
    b'"MANUAL_BROKER_EXIT_RECORDED"',
)
_JOURNAL_TAIL_THRESHOLD_BYTES = 262_144


def _probe_journal_line_date(raw_line: bytes) -> str:
    """Return parsed IST session date for a raw JSONL journal line, or ``""``."""
    with suppress(Exception):
        obj = json.loads(raw_line)
        if isinstance(obj, dict):
            return _parse_broker_timestamp_date(obj.get("ts"))
    return ""


def _find_journal_start_offset(handle: Any, file_size: int, cutoff_date: str) -> int:
    """Locate earliest byte offset likely containing entries on or after ``cutoff_date``."""
    if not cutoff_date or file_size <= _JOURNAL_TAIL_THRESHOLD_BYTES:
        return 0
    handle.seek(0)
    first_date = _probe_journal_line_date(handle.readline())
    handle.seek(max(0, file_size - 8192))
    tail_lines = [ln for ln in handle.read().splitlines() if ln.strip()]
    last_date = _probe_journal_line_date(tail_lines[-1]) if tail_lines else ""
    handle.seek(file_size // 2)
    if file_size > 1:
        handle.readline()
    mid_date = _probe_journal_line_date(handle.readline())
    if not (first_date and last_date and mid_date and first_date <= mid_date <= last_date):
        return 0
    if last_date < cutoff_date:
        return file_size

    lo = 0
    hi = file_size
    while hi - lo > 65_536:
        mid = (lo + hi) // 2
        handle.seek(mid)
        handle.readline()
        aligned = handle.tell()
        probe_line = handle.readline()
        next_pos = handle.tell()
        if not probe_line or aligned >= hi:
            hi = mid
            continue
        pdate = _probe_journal_line_date(probe_line)
        if not pdate:
            return 0
        if pdate >= cutoff_date:
            hi = aligned
        else:
            if next_pos <= lo:
                break
            lo = next_pos
    return max(0, lo - 65_536)


class _ReconcileReadOnlyView:
    """Strictly read-only facade for reconciliation (no BUY, SELL, or CANCEL path)."""

    _ALLOWED = frozenset(
        {
            "name",
            "connected",
            "account_id",
            "capabilities",
            "positions",
            "open_orders",
            "trades",
            "reconciliation_snapshot",
            "order_state",
            "funds",
            "seed_known_orders",
            "health",
        }
    )

    def __init__(self, broker: BrokerAdapter) -> None:
        self._broker = broker

    def __getattr__(self, name: str) -> Any:
        if name not in self._ALLOWED:
            raise AttributeError(f"reconciliation cannot access mutating broker attribute {name!r}")
        return getattr(self._broker, name)


@dataclass
class StrategyRegistration:
    definition_id: str
    version: str
    logic_factory: Callable[[], StrategyLogic]
    params: StrategyParameters
    contract: StrategyRuntimeContract


@dataclass
class SessionConfig:
    mode: ExecutionMode = ExecutionMode.LIVE
    gates: ModeGates = field(default_factory=ModeGates)
    slippage_pct: float = 0.02
    commission_pct: float = 0.03
    journal_path: str | None = None
    journal_read_only: bool = False
    memory_path: str | None = None
    kill_switch_path: str | Path | None = None
    session_start: str | None = None
    session_end: str | None = None
    market_holidays: tuple[str, ...] = ()
    market_special_sessions: dict[str, Any] | None = None
    adapter_name: str = ""  # sandbox/live venue key for resolve_broker; "" = none
    shared_account_symbols: tuple[str, ...] = ()  # sibling sessions' symbols on shared broker
    account_id: str = ""
    product: str = ""
    #: Max local receive age (seconds) for a dispatch-time LTP. Configurable
    #: and documented: the LIVE feed normally delivers several ticks/minute;
    #: 120s tolerates quiet illiquid stretches without treating an old last
    #: trade as a WebSocket failure, while still refusing genuinely stale
    #: prices for NEW entries. Protective SL/exit paths are never gated.
    fresh_ltp_max_age_s: float = 120.0
    #: Max age of the EXCHANGE timestamp for dispatch-time entries. A tick
    #: received now with an old exchange stamp is NOT fresh (the 11:13 price
    #: at 11:15 problem). 120s matches the receive-age limit and is
    #: configurable; exceeding it blocks the entry with a "no recent trade"
    #: reason (distinct from a disconnected feed), never a candle-close
    #: substitute. Illiquid symbols may therefore block: fail-closed by design.
    fresh_ltp_max_exchange_age_s: float = 120.0


@dataclass(frozen=True)
class ReadinessReport:
    ready: bool
    reasons: tuple[str, ...] = ()


def check_live_readiness(
    contract: StrategyRuntimeContract,
    *,
    data_capabilities: tuple[str, ...],
    broker_capabilities: tuple[str, ...],
    warmup_bars_available: int,
    risk_policy_ok: bool,
    account_ok: bool,
    clock_ok: bool,
    reconcile_ok: bool,
    persistence_ok: bool,
    kill_ok: bool,
    observability_ok: bool,
    for_live: bool = True,
) -> ReadinessReport:
    """The 11 pre-live gates. Any failure → NOT_LIVE_READY with reasons.

    With ``for_live=False`` (paper/sandbox sessions) the live-declaration
    gate is skipped — paper support is the default — while every safety
    gate (data, warmup, risk, account, clock, reconcile, kill switch)
    still applies.
    """
    reasons: list[str] = []
    if contract.missing:
        reasons.append(f"contract incomplete: {', '.join(contract.missing)}")
    if for_live and not contract.supports_live:
        reasons.append("strategy does not declare live support (SUPPORTS_LIVE)")
    for required in contract.data_requirements:
        if required not in data_capabilities:
            reasons.append(f"data capability missing: {required}")
    for required in contract.required_broker_capabilities:
        if required not in broker_capabilities:
            reasons.append(f"broker capability missing: {required}")
    if not native_check_live_readiness_basic(
        warmup_bars_available,
        contract.warmup_bars,
        risk_policy_ok,
        account_ok,
        clock_ok,
        reconcile_ok,
        persistence_ok,
        kill_ok,
        observability_ok,
    ):
        if warmup_bars_available < contract.warmup_bars:
            reasons.append(
                f"warmup shortfall: have {warmup_bars_available}, need {contract.warmup_bars}"
            )
        if not risk_policy_ok:
            reasons.append("risk policy invalid")
        if not account_ok:
            reasons.append("account check failed")
        if not clock_ok:
            reasons.append("clock check failed")
        if not reconcile_ok:
            reasons.append("reconciliation mismatch unresolved")
        if not persistence_ok:
            reasons.append("persistence unavailable")
        if not kill_ok:
            reasons.append("kill switch engaged or unavailable")
        if not observability_ok:
            reasons.append("observability (journal) unavailable")
    return ReadinessReport(ready=not reasons, reasons=tuple(reasons))


class LiveSession:
    """Owns one live/paper run: lifecycle, pipeline, recovery, journal."""

    def __init__(
        self,
        config: SessionConfig,
        provider: MarketDataProvider,
        risk_policy: RiskPolicy | None = None,
        request_id: str = "live-1",
        order_gate: Callable[[Any, Any], str | None] | None = None,
        checkpoint_saver: Callable[[dict[str, Any]], None] | None = None,
        tick_size_for: Callable[[str], float | None] | None = None,
        tick_metadata_version: Callable[[], int] | None = None,
        obr_candle_service: Any = None,
    ) -> None:
        if risk_policy is None:
            risk_policy = RiskPolicy()
        self._config = config
        self._provider = provider
        self._request_id = request_id
        self._kill_switch = KillSwitch(config.kill_switch_path)
        self._risk = RiskEngine(risk_policy, self._kill_switch)
        self._planner = OrderPlanner()
        self._engine = ExecutionEngine(clock=_RealClock())
        self._journal = ExecutionJournal(
            config.journal_path, read_only=bool(getattr(config, "journal_read_only", False))
        )
        self._latency = LatencyTracker()
        self._normalizer = StreamNormalizer(NormalizerConfig())
        self._attention = AttentionFilter(AttentionConfig())
        self._working_memory = WorkingMemory()
        self._long_term_memory = LongTermMemory(config.memory_path)
        self._confidence = ConfidencePolicy()
        self._regime = StatisticalRegimeDetector()
        self._recorder = LiveEventRecorder()
        self._ledger = PositionLedger(1_000_000.0)
        self._reconciliation = ReconciliationState()
        self._contexts: dict[str, StrategyContext] = {}
        self._registrations: dict[str, StrategyRegistration] = {}
        self._broker: BrokerAdapter | None = None
        # Phase-7 eligibility gate (optional, app-wired): called with
        # (intent, plan) after every existing gate and before ORDER_PLANNED.
        # Returns None to allow or a refusal reason to block. A raising gate
        # fails closed at the call site — the tick loop never sees it.
        self._order_gate = order_gate
        self._checkpoint_saver = checkpoint_saver
        # Instrument metadata (composition root injects; None = no tick-size
        # knowledge, in which case no tick-based blocking happens).
        self._tick_size_for = tick_size_for
        self._tick_metadata_version = tick_metadata_version
        # BUG-03 & BUG-05 authoritative broker historical 1m + Daily prev-close service.
        self._obr_candle_service = obr_candle_service
        self._obr_session_candles: dict[str, Any] = {}
        # BUG-04 four-stage independent order verification & audit tracker.
        self._order_audit = OrderAuditTracker()
        # Precomputed protection plans (one immutable plan per symbol/day,
        # built when the REF candle is final at 10:45) + lifecycle states +
        # supplementary protective orders for partial-fill deltas.
        self._protection_plans: dict[str, ProtectionPlan] = {}
        self._protection_lifecycle: dict[str, str] = {}
        self._protection_retry_after: dict[str, float] = {}
        self._day_key_cache: tuple[float, str] = (0.0, "")
        self._active_trading_date: str = ""
        self._eod_cancelling_sl: set[str] = set()
        self._mode = ExecutionMode.BACKTEST
        self._armed = LiveArm.DISARMED
        # Dispatch guard: the final armed+submit sequence holds this lock so
        # a concurrent disarm() cannot interleave between the pre-order
        # check and the broker call. disarm() acquires the same lock — once
        # it returns, no new dispatch can start (an already-handed broker
        # call is accounted by the caller waiting on the lock).
        self._dispatch_lock = threading.Lock()
        self._broker_calls = 0
        self._broker_stream_errors = 0
        self._lifecycle = StrategyLifecycle()
        self._last_order_epoch: float | None = None
        self._orders_today = 0
        self._bus: Any = None
        self._sl_tracker = SlProtectionTracker()
        self._last_block_reason = ""
        self._last_risk_denial_reason = ""
        self._recovery = RecoveryCoordinator(journal=self._journal)
        # Phase-3 LIVE sizing verdicts by intent id: the final `_submit`
        # gate re-validates the planned quantity against the verdict's
        # ceiling, so even a planner-adjusted quantity can never exceed the
        # 0.15% per-stock limit. One-shot entries (popped on submit).
        self._sized_risk: dict[str, SizingVerdict] = {}
        # Original v5.3.0 tick-level invalidation: once a pending SELL is
        # cancelled because LTP re-touched ref_high, never re-attempt for
        # that symbol that day (idempotent, race-safe).
        self._invalidation_cancelled: set[str] = set()
        # Original v5.3.0 F&O 15:08 forced exit. None = classification unproven
        # (every symbol then keeps the standard 15:15 EOD exit).
        self._fno_symbols: set[str] | None = None
        self._eod_date: str = ""
        self._eod_done: set[str] = set()
        self._eod_attempts: dict[str, int] = {}
        self._eod_exit_order: dict[str, str] = {}
        # Phase-4 protective-stop state (per symbol, from the strategy's own
        # stop value — never invented): required stop price, lifecycle and
        # the active SL order. Filled quantity alone sizes protection.
        self._stop_levels: dict[str, float] = {}
        self._entry_stop_prices: dict[str, float] = {}
        self._stop_protection: dict[str, dict[str, Any]] = {}
        self._sl_seq = 0
        self._sl_attention: set[str] = set()
        # Fill ids already folded (venue retransmissions must never double
        # a position or an order's filled quantity). The key carries the
        # order's PRE-fill cumulative quantity and the venue timestamp, so
        # two genuine same-size partial prints at the same price fold
        # separately while a retransmitted message folds once.
        self._seen_fills: set[tuple[str, float, float, float, str]] = set()
        self._recorded_fill_ids: set[str] = set()
        self._uncertain_orders: dict[str, dict[str, str]] = {}
        #: Permanent local SL <-> FYERS order mapping preserved across checkpoints/days.
        self._sl_links: dict[str, dict[str, Any]] = {}
        #: Per-symbol, per-strategy position and P&L tracking for multi-strategy attribution.
        self._strategy_positions: dict[str, dict[str, dict[str, float]]] = {}
        #: Ambiguous unattributed fills when 2+ strategies hold positions on one symbol.
        self._pending_strategy_attributions: dict[str, dict[str, Any]] = {}
        #: Unresolved prior-day orders or positions lacking closing proof across rollover.
        self._unresolved_prior_day: dict[str, dict[str, str]] = {}
        #: Explicit missing-confirmation reasons naming exact order and pending check.
        self._incomplete_confirmations: dict[str, str] = {}
        self._in_readonly_reconcile: bool = False
        self._account_id: str = str(config.account_id or "").strip()
        self._product: str = _normalize_product(config.product)
        # Per-strategy initialization failures (see register_strategy): a
        # failed strategy is excluded from ticking, never from reporting.
        self._init_blockers: dict[str, str] = {}
        # Deduplication and periodic reconciliation tracking
        self._processed_signals: set[tuple[str, int]] = set()
        self._seen_candle_stamps: dict[str, str] = {}
        self._seen_candle_keys: set[tuple[str, str, str]] = set()
        # Incremental exchange-slot cache for the ordinary per-candle
        # alignment check. Rebuilt once at recovery/day rollover; updated per
        # accepted candle so normal ticks never rescan the bar window.
        self._session_slots: dict[str, set[int]] = {}
        self._session_slots_date: str = ""
        # Checkpoint ownership: only the strategy-owning live session may
        # persist candle windows / replay progress / strategy state. An
        # inspection session rebuilt for broker reconciliation is
        # execution-only and must never clobber those fields.
        self._checkpoint_authoritative: bool = True
        self._checkpoint_seq: int = 0
        # Recovery consistency: a checkpoint whose seen candles are not
        # backed by its candle window cannot be trusted as preserved state.
        self._recovery_consistency: dict[str, str] = {}
        self._rebuild_pending: bool = False
        self._entry_block_reason: str = ""
        self._last_reconcile_epoch: float = 0.0
        # Last entry intent per symbol (drives stop-protection tracker keys).
        self._entry_intents: dict[str, str] = {}
        # Venue cash truth is adopted at most once per attached broker (see
        # reconcile_now) so day PnL is never reset mid-session.
        self._capital_reseed_done = False
        # Timeframe-aware candle-completeness health. The policy is installed
        # at start() once the timeframe is known; the normalizer's staleness
        # window comes from the Rust kernel, not a 60-second literal.
        self._health_policy: MarketDataHealthPolicy | None = None
        self._freshness_epoch: dict[str, float] = {}
        self._stale_symbols: set[str] = set()
        # Venue ticks dropped before the provider can see them. Baseline is
        # captured at start(); any increase fails the live order gate closed
        # UNTIL verified recovery (clean window + reconciliation SAFE) below.
        self._overflow_baseline: int | None = None
        # v5.3.0 SLM entries already consumed for today (placed, filled,
        # cancelled-on-invalidation, or skipped-crossed), keyed
        # "SYMBOL|YYYYMMDD". Persisted in checkpoint so a restart can never
        # duplicate-place an entry the broker already holds.
        self._slm_done: set[str] = set()
        # Symbols with a working broker SL-M entry right now. Their ticks
        # are execution-critical (REF-HIGH invalidation) and must never be
        # shed by the attention filter under load.
        self._slm_pending_symbols: set[str] = set()
        # Pre-arm first-touch order per symbol|day (v5.3.0 parity): the
        # reference invalidates when price first goes DOWN below REF LOW
        # and only THEN reaches REF HIGH — even before any close arms the
        # SLM. Candle-only engines cannot see intrabar order, so the tick
        # path records it here ("UP"/"DOWN"); a DOWN→>=REF HIGH sequence
        # blocks placement exactly like the reference _quote() rule.
        self._first_touch: dict[str, str] = {}
        # Symbols whose recovered interval proved both REF HIGH and trigger
        # touches without an order: entry blocked for the day (never guessed).
        self._ambiguous_entries: set[str] = set()
        # Deferred-MetaLabel candidate queue (v5.3.0 parity): a break arms
        # a candidate that is HELD until the MetaGate reports READY, then
        # released exactly once through the full placement path. Queued
        # candidates are memory-only by design — a restart can never
        # submit a stale candidate built on pre-restart ticks.
        self._meta_candidates: dict[str, dict[str, Any]] = {}
        # Simulation/production lag switch: when True the MetaGate is not
        # ready yet even though candles are verified (external MetaLabel
        # latency). Production wiring leaves this False; verified-candle
        # readiness (candleCount>=3, no rebuild) is the normal gate.
        self._meta_force_pending: bool = False
        # Last tick price/epoch per symbol for dispatch-time crossed checks.
        self._last_tick_price: dict[str, float] = {}
        self._last_tick_epoch: dict[str, float] = {}
        self._last_tick_ts: dict[str, str] = {}
        # Bounded backoff for deferred SL-clear retries (venue cancel calls
        # at most every 2s per symbol, never per 100ms step).
        self._sl_retry_after: dict[str, float] = {}
        # This consumer's own fanout dropped-count baseline (Phase-2 data
        # safety): the global venue counter alone cannot see trading-path
        # loss, so the gate also tracks this provider's consumer_dropped.
        self._trading_drop_baseline: int | None = None
        # Last entry-block reason per symbol (pre-order gate / risk), surfaced
        # verbatim in the LIVE snapshot as ENTRY BLOCKED + reason.
        self._last_entry_block: dict[str, str] = {}
        self._last_health_sweep_epoch = 0.0
        self._last_rebase_day: dict[str, Any] = {}
        self._subscribed_symbols: tuple[str, ...] = ()
        self._strategy_events_delivered = 0

    # ── wiring ──────────────────────────────────────────────────

    def _emit(self, event: Any) -> None:
        if self._bus is not None:
            self._bus.publish(event)

    def register_strategy(
        self,
        definition_id: str,
        version: str,
        logic_factory: Callable[[], StrategyLogic],
        params: StrategyParameters,
        definition: Any = None,
    ) -> StrategyRuntimeContract:
        """Register one isolated strategy instance; returns its contract.

        **Failure isolation.** A ``logic_factory`` that raises does NOT abort
        the session: the strategy is left unregistered (so it can never tick),
        the reason is journaled and exposed through :meth:`init_blockers`, and
        every other strategy registers normally. The returned contract carries
        ``missing=("logic_creation_failed: …",)`` so every existing caller that
        checks ``contract.missing`` stays fail-closed.

        Shared critical defects still raise — an empty identity would break
        every strategy, so it is never downgraded to a per-strategy gap.
        """
        if not isinstance(definition_id, str) or not definition_id.strip():
            raise ValueError("strategy registration needs a non-empty strategy id")
        if not isinstance(version, str) or not version.strip():
            raise ValueError(f"strategy {definition_id!r} registration needs a non-empty version")
        stub = (
            definition
            if definition is not None
            else StrategyDefinition(
                id=definition_id,
                name=definition_id,
                version=version,
                kind="live",
                params=params,
            )
        )
        key = f"{definition_id}:{version}"
        try:
            logic = logic_factory()
        except Exception as exc:
            reason = f"logic_creation_failed: {str(exc).strip() or exc.__class__.__name__}"
            self._init_blockers[key] = reason
            self._journal.record(
                "STRATEGY_INIT_FAILED",
                strategy_id=definition_id,
                version=version,
                reason=reason,
            )
            return replace(inspect_strategy(stub, None), missing=(reason,))
        contract = inspect_strategy(stub, logic)
        context = StrategyContext(
            strategy_id=definition_id,
            strategy_version=version,
            logic=logic,
            params=params,
            contract=contract,
            session_start=self._config.session_start or DEFAULT_SESSION_START,
        )
        self._contexts[key] = context
        self._registrations[key] = StrategyRegistration(
            definition_id=definition_id,
            version=version,
            logic_factory=logic_factory,
            params=params,
            contract=contract,
        )
        self._init_blockers.pop(key, None)
        return contract

    def init_blockers(self) -> dict[str, str]:
        """Per-strategy initialization failures (``{id:version: reason}``).

        An entry means that strategy never registered and can never tick; it
        never means the session as a whole is ready.
        """
        return dict(self._init_blockers)

    @property
    def degraded(self) -> bool:
        """True when at least one strategy failed to initialize. Engine-wide
        execution stays live for the strategies that did register."""
        return bool(self._init_blockers)

    # ── startup sequence: RECOVER → RECONCILE → VALIDATE → WARMUP → READY ──

    def start(
        self,
        symbols: tuple[str, ...],
        timeframe: str,
        warmup_bars: dict[str, tuple[Bar, ...]] | None = None,
    ) -> ReadinessReport:
        """Bring the session to READY. Returns NOT_LIVE_READY with reasons on any failure."""
        recovering = self._lifecycle.state == LifecycleState.RECOVERING
        if self._lifecycle.state == LifecycleState.CREATED:
            self._lifecycle.transition(LifecycleState.VALIDATING, reason="start requested")
        elif recovering:
            self._lifecycle.transition(LifecycleState.RECONCILING, reason="recovered, reconciling")
        else:
            raise LifecycleError(
                f"start requires CREATED or RECOVERING, found {self._lifecycle.state.value}"
            )
        from execution.broker.adapter import NotConfiguredError

        try:
            # connect=False: the service proves the venue ONCE per run
            # (_probe_live_venue). Resolving with connect=True here ran one
            # forced profile REST + order-WS start per symbol (22x/START).
            # The shared face keeps the probe's verified state; readiness
            # still fails closed via health() + reconcile_now().
            broker, mode, notes = resolve_broker(
                self._config.mode,
                self._config.gates,
                adapter_name=self._config.adapter_name,
                connect=False,
            )
        except (NotConfiguredError, LiveModeError) as exc:
            self._journal.record("VENUE_REFUSED", reason=str(exc))
            return ReadinessReport(ready=False, reasons=(f"live venue unavailable: {exc}",))
        self._broker = broker
        self._mode = mode
        for note in notes:
            self._journal.record("MODE_DOWNGRADE", reason=note)
        if recovering or self._mode == ExecutionMode.LIVE:
            # Rebuilt idempotency and live state reconciles against broker
            # truth BEFORE validation — unresolved mismatch blocks (never
            # blind-resubmit).
            self.reconcile_now()
            if self._reconciliation.blocks_live:
                reasons = self._reconciliation.verdict().reasons or (
                    "reconciliation mismatch blocks live",
                )
                self._journal.record("NOT_LIVE_READY", reasons=list(reasons))
                return ReadinessReport(ready=False, reasons=reasons)
            if recovering:
                self._lifecycle.transition(
                    LifecycleState.VALIDATING, reason="reconciled, validating"
                )
        for context in self._contexts.values():
            lifecycle = context.lifecycle
            if lifecycle.state == LifecycleState.CREATED:
                lifecycle.transition(LifecycleState.VALIDATING, reason="session start")
        report = self._readiness(warmup_bars or {})
        if not report.ready:
            for context in self._contexts.values():
                if context.lifecycle.state == LifecycleState.VALIDATING:
                    context.lifecycle.transition(
                        LifecycleState.ERROR, reason="; ".join(report.reasons)
                    )
            self._journal.record("NOT_LIVE_READY", reasons=list(report.reasons))
            return report
        try:
            self._configure_health_policy(timeframe, symbols)
        except ValueError as exc:
            reasons = (f"market-data health policy invalid: {exc}",)
            self._journal.record("NOT_LIVE_READY", reasons=list(reasons))
            return ReadinessReport(ready=False, reasons=reasons)
        self._ensure_trading_day()
        self._provider.open(symbols, timeframe)
        self._overflow_baseline = _overflow_count(getattr(self._provider, "overflow_dropped", 0))
        self._trading_drop_baseline = _overflow_count(
            getattr(self._provider, "consumer_dropped", 0)
        )
        self._lifecycle.transition(LifecycleState.WARMING_UP, reason="warming strategies")
        for context in self._contexts.values():
            context.lifecycle.transition(LifecycleState.WARMING_UP, reason="warming")
            if not context.bars:
                bars = (warmup_bars or {}).get(context.strategy_id, ())
                LiveStrategyDriver(context).warmup(bars)
            context.lifecycle.transition(LifecycleState.READY, reason="warmed")
            context.lifecycle.transition(LifecycleState.RUNNING, reason="session running")
        self._lifecycle.transition(LifecycleState.READY, reason="strategies ready")
        self._lifecycle.transition(LifecycleState.RUNNING, reason="ready")
        self._journal.record("LIVE_READY", mode=self._mode.value, symbols=list(symbols))
        return report

    def _readiness(self, warmup_bars: dict[str, tuple[Bar, ...]]) -> ReadinessReport:
        assert self._broker is not None
        broker_caps = tuple(self._broker.capabilities)
        data_caps = tuple(self._provider.capabilities)
        reasons: list[str] = []
        for key, context in self._contexts.items():
            available = len(warmup_bars.get(context.strategy_id, ()))
            report = check_live_readiness(
                context.contract,
                data_capabilities=data_caps,
                broker_capabilities=broker_caps,
                warmup_bars_available=available,
                risk_policy_ok=True,
                account_ok=self._broker.health()[0],
                clock_ok=True,
                reconcile_ok=not self._reconciliation.blocks_live,
                persistence_ok=self._journal is not None,
                kill_ok=not self._kill_switch.is_halted(),
                observability_ok=True,
                for_live=self._mode == ExecutionMode.LIVE,
            )
            reasons.extend(f"{key}: {reason}" for reason in report.reasons)
        # A strategy that failed to initialize never ticks and its reason is
        # always named. START blocks outright only when NO strategy is left to
        # run — an engine with nothing to execute must never report ready.
        for key, reason in self._init_blockers.items():
            reasons.append(f"{key}: {reason}")
        if not self._contexts and self._init_blockers:
            reasons.append("no strategy could be initialized")
        if self._mode == ExecutionMode.LIVE and self._reconciliation.blocks_live:
            reasons.append("reconciliation mismatch blocks live")
        return ReadinessReport(ready=not reasons, reasons=tuple(reasons))

    def _configure_health_policy(self, timeframe: str, symbols: tuple[str, ...]) -> None:
        """Install the timeframe-derived health window for this run.

        The normalizer is rebuilt before the provider opens: start() is the
        only transition into a running session, and a fresh kernel has no
        pending sequence history to lose. Rust derives the numeric candle
        window; Python supplies the NSE session calendar used to freeze that
        window while the market is closed.
        """
        self._health_policy = MarketDataHealthPolicy.for_timeframe(
            timeframe,
            session_start=self._config.session_start or "09:15",
            session_end=self._config.session_end or "15:30",
            holidays=self._config.market_holidays,
        )
        self._normalizer = StreamNormalizer(
            NormalizerConfig(
                stale_after_seconds=self._health_policy.stale_after_seconds,
                heartbeat_timeout_seconds=self._health_policy.heartbeat_timeout_seconds,
            )
        )
        self._freshness_epoch.clear()
        self._stale_symbols.clear()
        # A fresh kernel has no expectation clock. The daily rebase marker
        # must be cleared with it, otherwise a same-day restart (new kernel,
        # old marker) would never rebase and could never flag a silent feed.
        self._last_rebase_day.clear()
        self._last_health_sweep_epoch = 0.0
        self._subscribed_symbols = tuple(dict.fromkeys(symbols))
        self._strategy_events_delivered = 0

    def _sweep_health(self, now_epoch: float) -> None:
        """Periodically judge candle completeness for every subscription.

        This is deliberately separate from ingestion. The old gate checked
        *before* observing and dropped the first recovered candle, so a stale
        stream could never clear its own flag (the 2026-10-22 30-minute
        incident). Here the sweep marks a quiet symbol stale for order
        gating, while a delivered event is always allowed to prove recovery.
        """
        policy = self._health_policy
        if policy is None:
            return
        if now_epoch - self._last_health_sweep_epoch < 1.0:
            return
        self._last_health_sweep_epoch = now_epoch
        if not policy.calendar.is_open(now_epoch):
            # No candle is due outside the session. A stale flag from the last
            # candle of the day must not stay on screen all night, and it must
            # not block the first order at the next open; the next open
            # rebases the expectation clock instead.
            if self._stale_symbols:
                closure = policy.calendar.closure_reason(now_epoch)
                for symbol in tuple(self._stale_symbols):
                    self._stale_symbols.discard(symbol)
                    self._normalizer.rebase_health(symbol, now_epoch)
                    self._journal.record(
                        "STALE_CLEARED",
                        symbol=symbol,
                        timeframe=policy.timeframe,
                        reason=closure,
                    )
            return
        day = policy.calendar.trading_day(now_epoch)
        for symbol in self._subscribed_symbols:
            # The first check of each trading day rebases the kernel's
            # expectation clock. Overnight/weekend/holiday time is not a
            # missing candle, so Friday's close cannot make Monday's first
            # candle look stale before it is due.
            if self._last_rebase_day.get(symbol) != day:
                self._normalizer.rebase_health(symbol, now_epoch)
                self._last_rebase_day[symbol] = day
                if symbol in self._stale_symbols:
                    self._stale_symbols.discard(symbol)
                    self._journal.record(
                        "STALE_CLEARED",
                        symbol=symbol,
                        timeframe=policy.timeframe,
                        reason="new trading session baseline",
                    )
            # The kernel's rebase is the expectation clock; do not invent a
            # delivery timestamp here. ``last_delivery_epoch`` must stay empty
            # until a candle actually arrives, otherwise the UI claims fresh
            # data for a feed that has never delivered anything.
            healthy, reason = self._normalizer.check_health(symbol, now_epoch)
            if healthy:
                if symbol in self._stale_symbols:
                    self._stale_symbols.discard(symbol)
                    self._journal.record(
                        "STALE_CLEARED",
                        symbol=symbol,
                        timeframe=policy.timeframe,
                        reason=reason,
                    )
                continue
            if symbol not in self._stale_symbols:
                self._stale_symbols.add(symbol)
                self._journal.record(
                    "STALE_DATA",
                    symbol=symbol,
                    timeframe=policy.timeframe,
                    stale_after_seconds=policy.stale_after_seconds,
                    reason=reason,
                )

    def market_data_health(self) -> dict[str, Any]:
        """Observable health split by question: transport, candles, delivery.

        Transport liveness (socket/socket quiet) is never conflated with
        candle completeness (the timeframe window) or with strategy delivery
        (events actually handed to the pipeline).
        """
        policy = self._health_policy
        transport: dict[str, Any] = {"healthy": None, "reason": "not started"}
        try:
            healthy, reason = self._provider.health()
            transport = {"healthy": bool(healthy), "reason": str(reason)}
        except Exception as exc:  # noqa: BLE001 - health must never break a snapshot
            transport = {"healthy": False, "reason": f"health unavailable: {type(exc).__name__}"}
        return {
            "timeframe": policy.timeframe if policy is not None else "",
            "stale_after_seconds": (policy.stale_after_seconds if policy is not None else None),
            "heartbeat_timeout_seconds": (
                policy.heartbeat_timeout_seconds if policy is not None else None
            ),
            "stale_symbols": sorted(self._stale_symbols),
            "last_delivery_epoch": dict(self._freshness_epoch),
            "events_delivered": int(self._strategy_events_delivered),
            "transport": transport,
        }

    # ── event pipeline ──────────────────────────────────────────

    def step(self, now_epoch: float) -> int:
        """Poll once; drive every deliverable event through the pipeline."""
        if self._broker is None:
            raise RuntimeError("session not started")
        if self._mode == ExecutionMode.LIVE:
            self._ensure_trading_day()
        # Periodic broker reconciliation in LIVE mode
        if self._mode == ExecutionMode.LIVE and (now_epoch - self._last_reconcile_epoch >= 30.0):
            self._last_reconcile_epoch = now_epoch
            self.reconcile_now()
        self._sweep_health(now_epoch)
        delivered = 0
        raw_events = self._provider.poll()
        under_load = len(raw_events) > 1000
        if under_load:
            self._journal.record("PIPELINE_LOAD_WARNING", pending_events=len(raw_events))
        # Preserve strict event ordering by (timestamp, symbol, seq)
        sorted_raw = sorted(
            raw_events,
            key=lambda e: (
                getattr(e, "timestamp", ""),
                getattr(e, "symbol", ""),
                getattr(e, "seq", 0),
            ),
        )
        for raw in sorted_raw:
            self._recorder.record(raw)
            if isinstance(raw, HeartbeatEvent):
                self._normalizer.observe(raw, now_epoch)
                continue
            # A replayed candle must never refresh the health clock. Duplicate
            # suppression happens before the kernel so the stale window can
            # only be moved by genuinely new data; it is not a pre-drop based
            # on a previous stale verdict, which would prevent recovery.
            if isinstance(raw, CandleEvent):
                c_key = _candle_key(raw.symbol, raw.timeframe, raw.timestamp)
                last_ts = self._seen_candle_stamps.get(raw.symbol)
                if (last_ts is not None and is_older_or_equal(raw.timestamp, last_ts)) or (
                    c_key in self._seen_candle_keys
                ):
                    self._journal.record(
                        "CANDLE_DUPLICATE_SKIPPED",
                        symbol=raw.symbol,
                        timestamp=raw.timestamp,
                        seq=raw.seq,
                    )
                    continue
            for event in self._normalizer.observe(raw, now_epoch):
                self._freshness_epoch[event.symbol] = now_epoch
                if event.symbol in self._stale_symbols:
                    self._stale_symbols.discard(event.symbol)
                    self._journal.record(
                        "STALE_CLEARED",
                        symbol=event.symbol,
                        timeframe=self._health_policy.timeframe if self._health_policy else "",
                        reason="fresh delivery",
                    )
                decision = self._attention.observe(event, under_load=under_load)
                if not decision.process:
                    # Lossless critical path (Phase-2 audit case C): a tick
                    # for a symbol with a working SL-M entry is NEVER shed —
                    # it may be the REF-HIGH invalidation touch. Run only the
                    # cheap invalidation check, not the full event pipeline.
                    # The same cheap path now also covers pre-arm first-touch
                    # tracking and dispatch-price recording for EVERY tick:
                    # a shed tick can still be the DOWN→REF-HIGH sequence or
                    # the crossed-dispatch price the parity rules depend on
                    # (verified by the deferred-meta/invalidation tests).
                    if not isinstance(event, CandleEvent):
                        self._update_market_state(event)
                    continue
                self._working_memory.note_event(type(event).__name__, event.symbol, event.seq)
                self._on_event(event, now_epoch)
                delivered += 1
                self._strategy_events_delivered += 1
        self._drain_broker(now_epoch)
        self._retry_flat_stop_clears()
        self._retry_missing_protection()
        self._release_meta_candidates()
        # Step-end group commit: ACK/FILL/etc. fsync once per step.
        self._sync_journal_durable()
        return delivered

    def _on_event(self, event: MarketEvent, now_epoch: float) -> None:
        if not isinstance(event, CandleEvent):
            if isinstance(event, HeartbeatEvent):
                return
            self._update_market_state(event)
            return
        if self._mode == ExecutionMode.LIVE and self._active_trading_date:
            parsed_ev = venue_datetime(event.timestamp)
            if parsed_ev is None:
                self._journal.record(
                    "CANDLE_WRONG_SESSION_SKIPPED",
                    symbol=event.symbol,
                    timestamp=event.timestamp,
                    reason="unparseable candle timestamp",
                )
                return
            event_day = parsed_ev.date()
            win = active_session_window(
                event_day,
                session_start=self._config.session_start or DEFAULT_SESSION_START,
                session_end=self._config.session_end or DEFAULT_SESSION_END,
                holidays=self._config.market_holidays,
                special_sessions=self._config.market_special_sessions,
            )
            if (
                event_day.isoformat() != self._active_trading_date
                or win is None
                or is_pre_session_candle(event.timestamp, win[0])
                or is_post_session_candle(event.timestamp, win[1])
            ):
                self._journal.record(
                    "CANDLE_WRONG_SESSION_SKIPPED",
                    symbol=event.symbol,
                    timestamp=event.timestamp,
                    active_date=self._active_trading_date,
                    reason="candle outside active trading session",
                )
                return
        c_key = _candle_key(event.symbol, event.timeframe, event.timestamp)
        last_ts = self._seen_candle_stamps.get(event.symbol)
        if (last_ts is not None and is_older_or_equal(event.timestamp, last_ts)) or (
            c_key in self._seen_candle_keys
        ):
            self._journal.record(
                "CANDLE_DUPLICATE_SKIPPED",
                symbol=event.symbol,
                timestamp=event.timestamp,
                seq=event.seq,
            )
            return
        if self._rebuild_pending:
            # Strategy candle state is untrusted until the validated-history
            # rebuild completes; feeding more candles would compound ordinals.
            # Entries are already blocked with an explicit recovery reason.
            return
        misalignment = self._interval_alignment_reason([(event.symbol, event.timestamp)])
        if misalignment:
            self._rebuild_pending = True
            reason = f"candle interval alignment failed: {misalignment}"
            if self._entry_block_reason != reason:
                self._entry_block_reason = reason
                self._journal.record(
                    "CANDLE_INTERVAL_MISALIGNED",
                    symbol=event.symbol,
                    timestamp=event.timestamp,
                    reason=misalignment,
                )
            return
        self._note_session_slot(event.symbol, event.timestamp)
        self._seen_candle_stamps[event.symbol] = event.timestamp
        self._seen_candle_keys.add(c_key)
        regime = self._regime.update(event.close, float(event.volume))
        self._working_memory.regime = regime.value
        for context in self._contexts.values():
            try:
                driver = LiveStrategyDriver(context)
                signal = driver.on_candle(event)
            except Exception as exc:
                # One strategy's failure must never corrupt another instance.
                self._journal.record(
                    "STRATEGY_ERROR", strategy_id=context.strategy_id, reason=str(exc)
                )
                self._long_term_memory_record(context.strategy_id, str(exc), event.timestamp)
                continue
            # A REST-recovered candle can prove BOTH levels were touched but
            # never their order: never invent a sequence, block safely.
            self._note_recovery_ambiguity(context, event)
            # Precompute the immutable protection plan the moment REF is
            # final (10:45), then place the pending stop order the moment
            # the break candle arms it (same closed bar).
            self._prepare_protection_plans(context, event)
            self._maybe_place_slm_entry(context, event, now_epoch)
            if signal is None:
                continue
            self._journal.record(
                "SIGNAL_GENERATED",
                strategy_id=signal.strategy_id,
                signal_id=signal.signal_id,
                side=str(getattr(signal, "side", "") or ""),
                event_seq=signal.event_seq,
            )
            self._emit(
                SignalGenerated(
                    self._request_id, signal.strategy_id, signal.signal_id, signal.event_seq
                )
            )
            self._working_memory.note_signal(signal.signal_id, signal.side)
            try:
                # BUG-02 permanent fix: OBR C1C4 entries are strictly SELL STOP_MARKET
                # placed by _maybe_place_slm_entry() on the break-candle close. A later
                # bar-close signal from the engine must NEVER fall back to LIMIT/MARKET.
                if self._mode == ExecutionMode.LIVE and _is_obr_entry_signal(
                    context,
                    signal,
                    self._ledger.strategy_state_for(signal.symbol)[0],
                ):
                    if self._slm_key(signal.symbol) in self._slm_done:
                        self._journal.record(
                            "ENTRY_DUPLICATE_SUPPRESSED",
                            strategy_id=context.strategy_id,
                            signal_id=signal.signal_id,
                            symbol=signal.symbol,
                            reason="SLM entry already placed/consumed for session",
                        )
                    else:
                        self._journal.record(
                            "ENTRY_OBR_BAR_CLOSE_SUPPRESSED",
                            strategy_id=context.strategy_id,
                            signal_id=signal.signal_id,
                            symbol=signal.symbol,
                            side=str(getattr(signal, "side", "") or ""),
                            reason=(
                                "OBR C1C4 entries are SELL STOP_MARKET only at break-candle "
                                "close; bar-close fallback suppressed"
                            ),
                        )
                    continue
                self._handle_signal(context, signal, now_epoch)
            except Exception as exc:
                self._journal.record(
                    "STRATEGY_ERROR", strategy_id=context.strategy_id, reason=str(exc)
                )
        # Venue-agnostic settlement AFTER submits: simulated venues fill
        # pending orders (including just-submitted) at this bar, preserving
        # same-bar fill economics. Live venues ignore the call.
        if self._broker is not None:
            self._broker.on_market_price(event.symbol, event.close, event.timestamp)
        self._process_broker_stream()

    def _long_term_memory_record(self, strategy_id: str, reason: str, timestamp: str) -> None:
        with suppress(Exception):
            self._long_term_memory.record_incident(
                Incident(
                    kind="strategy_error", detail=f"{strategy_id}: {reason}", timestamp=timestamp
                )
            )

    def _confidence_input(self, symbol: str) -> ConfidenceInput:
        """Real confidence signals. Overridable seam for tests and future models."""
        broker_ok = self._broker.health()[0] if self._broker else False
        return ConfidenceInput(
            data_stale=self._normalizer.is_stale(symbol),
            broker_unstable=not broker_ok,
        )

    def _update_market_state(self, event: MarketEvent) -> None:
        price = getattr(event, "price", None)
        if price and self._broker is not None:
            self._broker.on_market_price(event.symbol, float(price), event.timestamp)
        self._maybe_cancel_invalidated_entry(event.symbol, float(price) if price else None)
        self._note_first_touch(event.symbol, float(price) if price else None, event)
        # MetaGate release runs AFTER invalidation handling on the same
        # tick: a touch that invalidates always wins over a queued release.
        self._release_meta_candidates(event.symbol, str(getattr(event, "timestamp", "") or ""))

    def _note_first_touch(self, symbol: str, price: float | None, event: Any = None) -> None:
        """Record intrabar first-touch order; block pre-arm DOWN→REF-HIGH.

        Mirrors the v5.3.0 reference tick rule: the first touch decides —
        UP (price > REF HIGH) blocks via the normal close invalidation,
        DOWN (price < REF LOW) arms the sequence, and a later touch at or
        above REF HIGH invalidates BEFORE any candle close can arm the
        SLM. When a broker SLM is already working, the existing cancel
        path above owns the exit and this tracking stays out of the way.
        """
        if not price or self._mode != ExecutionMode.LIVE:
            return
        if symbol not in self._subscribed_symbols:
            return
        self._last_tick_price[symbol] = float(price)
        self._last_tick_ts[symbol] = str(getattr(event, "timestamp", "") or "")
        with suppress(Exception):
            self._last_tick_epoch[symbol] = parse_iso_epoch(
                str(getattr(event, "timestamp", "") or "")
            )
        key = f"{symbol}|{self._active_trading_date or ist_session_date()}"
        today = self._active_trading_date or ist_session_date()
        for ctx in self._contexts.values():
            instruments = tuple(getattr(ctx.contract, "instruments", ()) or ())
            if instruments and symbol not in instruments:
                continue
            eng = getattr(ctx.logic, "engine", None)
            if eng is None:
                continue
            ready_ok, _ = self._engine_ready_for_today(eng, today, require_c4=False)
            if not ready_ok:
                continue
            ref_high = getattr(eng, "refHigh", None)
            ref_low = getattr(eng, "refLow", None)
            if ref_high is None or ref_low is None:
                continue
            first = self._first_touch.get(key)
            if first is None:
                if float(price) > float(ref_high):
                    self._first_touch[key] = "UP"
                elif float(price) < float(ref_low):
                    self._first_touch[key] = "DOWN"
                return
            if first == "DOWN" and float(price) >= float(ref_high):
                # Queued (unreleased) candidate: discard silently — no
                # broker order exists yet, so there is nothing to cancel.
                if key in self._meta_candidates:
                    self._meta_candidates.pop(key, None)
                    self._journal.record(
                        "META_CANDIDATE_INVALIDATED",
                        symbol=symbol,
                        reason="ref_high touched while queued",
                    )
                # Working broker SLM? The cancel path owns it — do nothing.
                for order in self._engine.open_orders():
                    if (
                        order.symbol == symbol
                        and order.side == "SELL"
                        and str(order.order_type).upper() == "STOP_MARKET"
                    ):
                        return
                with suppress(Exception):
                    eng.ccSellSet = False
                    eng.ccInvalidated = True
                    eng.dayDone = True
                self._slm_done.add(key)
                self._journal.record(
                    "ENTRY_PREARM_INVALIDATED",
                    symbol=symbol,
                    reason="ref_high touched after down-touch, before any close",
                )
            return

    def _engine_ready_for_today(
        self, eng: Any, today: str, *, require_c4: bool
    ) -> tuple[bool, str]:
        """Verify engine state belongs to ``today`` and required candles finished.

        Uses the strategy's own ``refIndex`` config (no hardcoded clock hour).
        Minimal duck-typed stubs lacking engine state fields remain supported.
        """
        if hasattr(eng, "prev_date_key"):
            dk = _engine_date_key_iso(eng)
            if dk != today:
                return False, f"engine state date {dk or 'none'} != {today}"
        if hasattr(eng, "refSet") and not bool(eng.refSet):
            return False, "reference candle not complete for current session"
        ref_idx = 3
        with suppress(TypeError, ValueError):
            ref_idx = max(1, int(getattr(getattr(eng, "cfg", None), "refIndex", 3) or 3))
        if require_c4:
            if hasattr(eng, "dayDone") and bool(eng.dayDone):
                return False, "strategy day already completed"
            if hasattr(eng, "candleCount") and int(eng.candleCount or 0) < ref_idx:
                return False, f"required setup candle not complete ({eng.candleCount} < {ref_idx})"
        elif hasattr(eng, "candleCount") and int(eng.candleCount or 0) < (ref_idx - 1):
            return (
                False,
                f"reference candle index not reached ({eng.candleCount} < {ref_idx - 1})",
            )
        return True, ""

    def _max_sl_seq_for_day(self, day: str) -> int:
        """Recover highest SL/EOD sequence used for ``day`` across orders and links."""
        compact = _compact_session_date(day)
        max_seq = 0
        seen_cids: list[tuple[str, str]] = [
            (o.client_order_id, o.session_date) for o in self._engine._orders.values()
        ]
        for lcid, linfo in self._sl_links.items():
            seen_cids.append((str(lcid), str(linfo.get("session_date") or "")))
        for cid, sdate in seen_cids:
            parts = str(cid or "").split(":")
            if len(parts) >= 2 and parts[-1].startswith("o"):
                if compact in parts:
                    idx = parts.index(compact)
                    if idx + 1 < len(parts) and parts[idx + 1].isdigit():
                        max_seq = max(max_seq, int(parts[idx + 1]))
                elif sdate == day and len(parts) >= 2 and parts[-2].isdigit():
                    max_seq = max(max_seq, int(parts[-2]))
        return max_seq

    def _reset_engine_for_new_day(self) -> None:
        """Reset expired intraday strategy setup state while preserving ``lastBarClose``."""
        for ctx in self._contexts.values():
            eng = getattr(getattr(ctx, "logic", None), "engine", None)
            if eng is not None and callable(getattr(eng, "reset_for_new_day", None)):
                with suppress(Exception):
                    # Leave prev_date_key untouched (never pre-seed today) so
                    # the first candle of the new day still triggers C1 capture
                    # and prevDayClose = lastBarClose identically to replay.
                    eng.reset_for_new_day(None)
            has_open_pos = any(
                not p.flat
                for p in self._ledger.all_positions()
                if not getattr(ctx.contract, "instruments", ())
                or p.symbol in ctx.contract.instruments
            )
            if not has_open_pos:
                ctx.state = StrategyState()

    def _ensure_trading_day(self, day: str | None = None) -> str:
        """Idempotently initialize session-scoped strategy state for ``day``."""
        today = str(day or ist_session_date())
        if self._active_trading_date == today:
            return today
        prior_date = self._active_trading_date
        suffix = f"|{today}"
        self._day_key_cache = (0.0, "")
        self._slm_done = {k for k in self._slm_done if k.endswith(suffix)}
        self._meta_candidates = {
            k: v for k, v in self._meta_candidates.items() if k.endswith(suffix)
        }
        self._first_touch = {k: v for k, v in self._first_touch.items() if k.endswith(suffix)}
        self._ambiguous_entries = {k for k in self._ambiguous_entries if k.endswith(suffix)}
        self._invalidation_cancelled.clear()
        self._protection_plans = {
            k: p
            for k, p in self._protection_plans.items()
            if k.endswith(suffix) and p.trading_date == today
        }
        self._protection_lifecycle = {
            k: v for k, v in self._protection_lifecycle.items() if k.endswith(suffix)
        }
        self._last_entry_block.clear()
        open_entry_syms = {
            o.symbol
            for o in self._engine.open_orders()
            if not o.intent_id.startswith("sl:") and (o.session_date or today) == today
        }
        self._slm_pending_symbols = {s for s in self._slm_pending_symbols if s in open_entry_syms}
        if self._eod_date != today:
            has_open_eod = any(
                (t := self._engine.get(cid)) is not None and t.state not in TERMINAL_STATES
                for cid in self._eod_exit_order.values()
            )
            if not has_open_eod:
                self._eod_date = today
                self._eod_done = set()
                self._eod_attempts = {}
                self._eod_exit_order = {}
                self._eod_cancelling_sl.clear()
        if prior_date:
            # Overnight in-process rollover: clear strategy setup state without
            # disturbing open positions, working orders, or protection records.
            self._reset_engine_for_new_day()
        self._sl_seq = max(
            0 if (prior_date and self._max_sl_seq_for_day(today) == 0) else self._sl_seq,
            self._max_sl_seq_for_day(today),
        )
        self._active_trading_date = today
        self._journal.record(
            "TRADING_DAY_INITIALIZED",
            trading_date=today,
            prior_date=prior_date or "",
        )
        return today

    def _slm_key(self, symbol: str) -> str:
        return f"{symbol}|{self._active_trading_date or ist_session_date()}"

    def _maybe_place_slm_entry(
        self, context: StrategyContext, event: Any, now_epoch: float
    ) -> None:
        """Original v5.3.0 SLM placement at break-candle close.

        When the engine has just armed a pending SELL (ccSellSet) with the
        MetaLabel gate passed, place the broker-side STOP_MARKET SELL at the
        break-candle low IMMEDIATELY instead of waiting for a later bar
        close to market-enter. Runs every closed bar while armed, so a
        gate-blocked attempt retries on later bars (candidate queue) until
        placed, invalidated, or trigger already crossed (then skipped —
        never a blind market fallback). Duplicate placement is impossible:
        _slm_done (persisted) + open-order scan guard every attempt.
        """
        try:
            if self._rebuild_pending:
                self._last_entry_block[event.symbol] = (
                    self._entry_block_reason or "strategy candle state rebuild pending"
                )
                return
            today = self._active_trading_date or ist_session_date()
            parsed_ev = venue_datetime(getattr(event, "timestamp", ""))
            if parsed_ev is not None and parsed_ev.date().isoformat() != today:
                return
            logic = getattr(context, "logic", None)
            eng = getattr(logic, "engine", None)
            if eng is None or not getattr(eng, "ccSellSet", False):
                return
            ready_ok, ready_reason = self._engine_ready_for_today(eng, today, require_c4=True)
            if not ready_ok:
                self._last_entry_block[event.symbol] = ready_reason
                return
            if getattr(eng, "ccInvalidated", False) or not getattr(eng, "metaLabelPass", False):
                return
            if not eng.isIdle():
                return
            # Never chase a missed breakdown on a later bar: only the break candle
            # itself may arm a fresh SELL STOP_MARKET order.
            last_bar_obj = getattr(eng, "last_bar", None)
            cc_sell_bar = getattr(eng, "ccSellBar", None)
            last_bar_idx = getattr(last_bar_obj, "bar_index", None)
            if (
                isinstance(last_bar_idx, int)
                and isinstance(cc_sell_bar, int)
                and last_bar_idx != cc_sell_bar
            ):
                self._journal.record(
                    "ENTRY_SLM_EXPIRED_NOT_BREAK_BAR",
                    symbol=event.symbol,
                    break_bar=cc_sell_bar,
                    current_bar=last_bar_idx,
                    reason="break candle already passed; never chase missed breakdown",
                )
                self._last_entry_block[event.symbol] = (
                    "break candle already passed; late SL-M suppressed"
                )
                self._slm_done.add(self._slm_key(event.symbol))
                return
            key = self._slm_key(event.symbol)
            if key in self._slm_done:
                return
            plan_block = self._plan_entry_block(event.symbol)
            if plan_block:
                self._journal.record(
                    "ENTRY_BLOCKED_PROTECTION_PLAN",
                    symbol=event.symbol,
                    reason=plan_block,
                )
                self._last_entry_block[event.symbol] = plan_block
                return
            ledger_qty, _, _ = self._ledger.strategy_state_for(event.symbol)
            if ledger_qty != 0:
                return
            today = self._active_trading_date or ist_session_date()
            for open_order in self._engine.open_orders():
                if (
                    open_order.symbol == event.symbol
                    and open_order.side == "SELL"
                    and str(open_order.order_type).upper() == "STOP_MARKET"
                    and (open_order.session_date or today) == today
                ):
                    self._slm_done.add(key)
                    self._slm_pending_symbols.add(event.symbol)
                    return
            trigger_raw = getattr(eng, "ccSellLow", None)
            ref_high = getattr(eng, "refHigh", None)
            if trigger_raw is None or ref_high is None:
                return
            price_fn = getattr(eng, "_sell_entry_price", None)
            slippage = float(getattr(getattr(eng, "cfg", None), "sellSlippagePct", 0.0) or 0.0)
            trigger_value: Any = (
                price_fn(float(trigger_raw), slippage) if callable(price_fn) else trigger_raw
            )
            trigger = round(float(trigger_value), 2)
            if trigger <= 0:
                return
            # Tick-size compatibility: the trigger must sit exactly on the
            # symbol's exchange tick grid. It is NEVER silently re-rounded
            # (that would change the strategy trigger) — an off-grid price
            # blocks the new entry with the exact reason instead.
            tick = self._tick_size(event.symbol)
            if self._tick_size_for is not None and tick is None:
                self._journal.record(
                    "ENTRY_BLOCKED_TICK",
                    symbol=event.symbol,
                    trigger=trigger,
                    reason="tick size unavailable for symbol",
                )
                self._last_entry_block[event.symbol] = "tick size unavailable for symbol"
                return
            if tick is not None and not self._price_on_tick(trigger, tick):
                self._journal.record(
                    "ENTRY_BLOCKED_TICK",
                    symbol=event.symbol,
                    trigger=trigger,
                    tick=tick,
                    reason="trigger not aligned to exchange tick size",
                )
                self._last_entry_block[event.symbol] = (
                    f"trigger {trigger} not aligned to tick {tick}"
                )
                return
            # Crossed-trigger guard on DISPATCH-TIME price. FYERS spec: a
            # SELL stop is placement-valid iff stopPrice <= LTP (equal is
            # valid and triggers on the next tick); trigger > LTP would be
            # rejected by the venue risk check. So only a dispatch price
            # strictly BELOW the trigger skips — never a blind entry, and
            # never a silent MARKET conversion. On the live broker feed the
            # price MUST come from the fresh single-writer market state; a
            # candle close is never substituted (offline reference faces
            # without market-state capability keep reference semantics).
            fresh_px, fresh_reason = self._fresh_dispatch_price(event.symbol, now_epoch)
            if fresh_px is None and fresh_reason != "no_market_state_capability":
                self._journal.record(
                    "ENTRY_BLOCKED_STALE_LTP",
                    symbol=event.symbol,
                    reason=fresh_reason,
                )
                self._last_entry_block[event.symbol] = f"fresh LTP unavailable: {fresh_reason}"
                return
            if fresh_px is not None:
                dispatch_price = fresh_px
            else:
                # Reference faces without market-state capability: keep the
                # reference semantics (last tick inside this bar, else the
                # candle close). Live broker feeds never reach this branch.
                dispatch_price = float(event.close)
                last_px = self._last_tick_price.get(event.symbol)
                last_ep = self._last_tick_epoch.get(event.symbol)
                if (
                    last_px is not None
                    and last_ep is not None
                    and (now_epoch - 1800.0) <= last_ep <= now_epoch + 60.0
                ):
                    dispatch_price = float(last_px)
            if dispatch_price < trigger:
                self._journal.record(
                    "ENTRY_SLm_SKIPPED_CROSSED",
                    symbol=event.symbol,
                    trigger=trigger,
                    close=float(event.close),
                    dispatch_price=dispatch_price,
                )
                self._slm_done.add(key)
                return
            if not self._meta_gate_ready(eng):
                # Deferred MetaLabel: hold the candidate until the gate
                # reports ready; release re-runs every safety check below.
                if key not in self._meta_candidates:
                    self._meta_candidates[key] = {
                        "symbol": event.symbol,
                        "trigger": trigger,
                        "ref_high": float(ref_high),
                        "timestamp": str(event.timestamp),
                        "seq": int(getattr(event, "seq", 0) or 0),
                    }
                    self._journal.record(
                        "META_QUEUED",
                        symbol=event.symbol,
                        trigger=trigger,
                        ref_high=float(ref_high),
                    )
                return
            signal = StrategySignal(
                signal_id=f"{context.strategy_id}:slm:{event.seq}",
                strategy_id=context.strategy_id,
                strategy_version=context.strategy_version,
                timestamp=event.timestamp,
                event_seq=event.seq,
                symbol=event.symbol,
                side="SELL",
                price=trigger,
                stop_loss=float(ref_high),
                reason="v5.3.0 SLM arm at break-candle close",
            )
            self._handle_signal(context, signal, now_epoch, force_stop_market=True)
            for open_order in self._engine.open_orders():
                if (
                    open_order.symbol == event.symbol
                    and open_order.side == "SELL"
                    and str(open_order.order_type).upper() == "STOP_MARKET"
                    and (open_order.session_date or today) == today
                ):
                    self._slm_done.add(key)
                    self._slm_pending_symbols.add(event.symbol)
                    break
        except Exception as exc:  # noqa: BLE001 - placement must never crash ticks
            self._journal.record(
                "ENTRY_SLm_ERROR", symbol=getattr(event, "symbol", ""), reason=str(exc)
            )

    # ── fresh LTP + tick size (Phase-3 balanced market data) ───────────

    def _market_state(self, symbol: str) -> Any:
        """Immutable market snapshot from the provider, or None."""
        state_fn = getattr(self._provider, "market_snapshot", None)
        if not callable(state_fn):
            return None
        try:
            return state_fn(symbol)
        except Exception:  # noqa: BLE001 - readers never break the tick loop
            return None

    def _metadata_version(self) -> int:
        if self._tick_metadata_version is None:
            return 0
        with suppress(Exception):
            return int(self._tick_metadata_version() or 0)
        return 0

    def _tick_size(self, symbol: str) -> float | None:
        if self._tick_size_for is None:
            return None
        try:
            tick = self._tick_size_for(symbol)
        except Exception:  # noqa: BLE001 - metadata errors never crash ticks
            return None
        if tick is None:
            return None
        try:
            value = float(tick)
        except (TypeError, ValueError):
            return None
        return value if value > 0.0 else None

    @staticmethod
    def _price_on_tick(price: float, tick: float) -> bool:
        steps = price / tick
        return abs(steps - round(steps)) <= 1e-6

    def _priced_entry_block(self, plan: Any) -> tuple[str, str] | None:
        """(field, exact reason) when a priced entry is not tick-valid.

        Validates limit and stop prices against the exchange tick. Returns
        None when the order has no price (market), when no tick metadata is
        wired (offline reference faces), or when every price is on-grid.
        """
        limit_price = getattr(plan, "limit_price", None)
        stop_price = getattr(plan, "stop_price", None)
        if limit_price is None and stop_price is None:
            return None
        tick = self._tick_size(str(getattr(plan, "symbol", "") or ""))
        if self._tick_size_for is not None and tick is None:
            return ("tick", "tick size unavailable for symbol")
        if tick is None:
            return None
        for field_name, value in (("limit_price", limit_price), ("stop_price", stop_price)):
            if value is not None and not self._price_on_tick(float(value), tick):
                return (field_name, f"{field_name} {float(value)} not aligned to tick {tick}")
        return None

    def _fresh_dispatch_price(self, symbol: str, now_epoch: float) -> tuple[float | None, str]:
        """Latest CONSISTENT LTP for the final dispatch decision.

        Returns ``(price, "")`` when fresh, else ``(None, reason)``. The
        reason ``"no_market_state_capability"`` means the provider is not a
        live broker feed (replay/SQLite/test) and the caller keeps its
        reference semantics; every other reason must block a NEW entry.
        A candle close is never treated as a fresh LTP here.
        """
        state_fn = getattr(self._provider, "market_snapshot", None)
        if not callable(state_fn):
            return None, "no_market_state_capability"
        state = self._market_state(symbol)
        if state is None:
            return None, "no market state for symbol yet"
        if not bool(getattr(state, "valid", False)):
            return None, "market state marked invalid"
        if not bool(getattr(state, "feed_healthy", False)):
            return None, "market feed not healthy (disconnected/reconnecting)"
        price = float(getattr(state, "price", 0.0) or 0.0)
        if not math.isfinite(price) or price <= 0.0:
            return None, "market state price invalid"
        ex_ts = getattr(state, "exchange_ts", None)
        if ex_ts is None:
            return None, "no exchange timestamp"
        ex_ts_f = float(ex_ts)
        if ex_ts_f > now_epoch + 60.0:
            return None, "exchange timestamp in the future (clock anomaly)"
        # Same-session check relative to the DISPATCH bar's trading day (in
        # production that is today; offline replay keeps its own day).
        bar_day = datetime.fromtimestamp(now_epoch, VENUE_TZ).date()
        ex_day = datetime.fromtimestamp(ex_ts_f, VENUE_TZ).date()
        if ex_day != bar_day:
            return None, f"exchange timestamp not in the dispatch session ({ex_day})"
        recv_mono = getattr(state, "recv_mono", None)
        if recv_mono is None:
            return None, "no local receive timestamp"
        age = time.monotonic() - float(recv_mono)
        max_age = float(getattr(self._config, "fresh_ltp_max_age_s", 120.0) or 120.0)
        if age > max_age:
            return None, f"stale LTP ({age:.1f}s old > {max_age:.0f}s)"
        # An OLD exchange print received just now is not a fresh price: the
        # traded price itself must be recent (distinct from feed health).
        ex_age = now_epoch - ex_ts_f
        max_ex_age = float(getattr(self._config, "fresh_ltp_max_exchange_age_s", 120.0) or 120.0)
        if ex_age > max_ex_age:
            return None, (
                f"no recent trade: exchange timestamp {ex_age:.0f}s old "
                f"> {max_ex_age:.0f}s (feed may be healthy; price is not fresh)"
            )
        return price, ""

    # ── precomputed protection plans (Phase 3 SL) ─────────────────────

    def _today_key(self) -> str:
        """Session date cached for 1s (hot-path lookups stay microseconds)."""
        now = time.monotonic()
        cached_at, day = self._day_key_cache
        if day and (now - cached_at) < 1.0:
            return day
        day = ist_session_date()
        self._day_key_cache = (now, day)
        return day

    def _protection_key(self, symbol: str) -> str:
        return f"{symbol}|{self._today_key()}"

    def _protection_plan(self, symbol: str) -> ProtectionPlan | None:
        return self._protection_plans.get(self._protection_key(symbol))

    def _set_protection_state(self, symbol: str, target: ProtectionState) -> str:
        """Advance the lifecycle deterministically (idempotent, journaled)."""
        key = self._protection_key(symbol)
        current_raw = self._protection_lifecycle.get(key, ProtectionState.WAITING_FOR_REFERENCE)
        try:
            current = ProtectionState(current_raw)
        except ValueError:
            current = ProtectionState.WAITING_FOR_REFERENCE
        nxt = advance(current, target)
        if nxt != current:
            self._protection_lifecycle[key] = str(nxt)
            self._journal.record(
                "PROTECTION_STATE",
                symbol=symbol,
                old=str(current),
                new=str(nxt),
            )
        return str(nxt)

    def _prepare_protection_plans(self, context: StrategyContext, event: Any) -> None:
        """Build the immutable plan ONCE when the REF candle is final.

        Called on every closed candle; the dict key short-circuits after the
        first build, so nothing is recomputed per tick. New trading days use
        new keys (old plans pruned), so stale plans can never be reused.
        """
        today = self._active_trading_date or ist_session_date()
        parsed_ev = venue_datetime(getattr(event, "timestamp", ""))
        if parsed_ev is not None and parsed_ev.date().isoformat() != today:
            return
        eng = getattr(context.logic, "engine", None)
        if eng is None:
            return
        ready_ok, _ = self._engine_ready_for_today(eng, today, require_c4=False)
        if not ready_ok:
            return
        ref_high = getattr(eng, "refHigh", None)
        ref_low = getattr(eng, "refLow", None)
        if ref_high is None or ref_low is None:
            return
        symbol = str(event.symbol)
        key = self._protection_key(symbol)
        current_version = self._metadata_version()
        existing_plan = self._protection_plans.get(key)
        if (
            existing_plan is not None
            and existing_plan.trading_date == today
            and existing_plan.instrument_master_version == current_version
        ):
            return
        revalidating = existing_plan is not None
        # Prune yesterday's plans/lifecycle (bounded memory, no stale reuse).
        for stale in [
            k
            for k, p in self._protection_plans.items()
            if not k.endswith(today) or p.trading_date != today
        ]:
            self._protection_plans.pop(stale, None)
        for stale in [k for k in self._protection_lifecycle if not k.endswith(today)]:
            self._protection_lifecycle.pop(stale, None)
        tick = self._tick_size(symbol)
        generation = 0
        state = self._market_state(symbol)
        if state is not None:
            with suppress(Exception):
                generation = int(getattr(state, "generation", 0) or 0)
        master_version = current_version
        plan = prepare_plan(
            trading_date=ist_session_date(),
            strategy_id=str(context.strategy_id),
            session_id=str(self._request_id),
            instrument_id=symbol,
            exchange="NSE",
            symbol=symbol,
            ref_high=float(ref_high),
            ref_low=float(ref_low),
            tick_size=tick,
            market_state_generation=generation,
            instrument_master_version=master_version,
        )
        self._protection_plans[key] = plan
        if revalidating:
            # Registry version changed: replace metadata ONLY. Working
            # protective orders are never cancelled/modified here; an
            # invalid revalidation merely blocks NEW entries.
            self._journal.record(
                "PROTECTION_PLAN_REVALIDATED",
                symbol=symbol,
                old_valid=bool(existing_plan and existing_plan.valid),
                new_valid=plan.valid,
                tick_size=plan.tick_size,
                master_version=master_version,
                reason=plan.validation_reason,
            )
            if plan.valid:
                self._set_protection_state(symbol, ProtectionState.PROTECTION_PREPARED)
            return
        if plan.valid:
            self._set_protection_state(symbol, ProtectionState.PROTECTION_PREPARED)
        else:
            self._journal.record(
                "PROTECTION_PLAN_INVALID",
                symbol=symbol,
                ref_high=plan.ref_high,
                ref_low=plan.ref_low,
                tick_size=plan.tick_size,
                reason=plan.validation_reason,
            )
        self._journal.record(
            "PROTECTION_PLAN_PREPARED",
            symbol=symbol,
            trading_date=plan.trading_date,
            ref_candle_date=parsed_ev.date().isoformat() if parsed_ev is not None else "",
            ref_high=plan.ref_high,
            ref_low=plan.ref_low,
            tick_size=plan.tick_size,
            trigger=plan.protective_trigger,
            valid=plan.valid,
        )

    def _plan_entry_block(self, symbol: str) -> str:
        """Exact blocker when the protection plan cannot vouch for a symbol."""
        if self._tick_size_for is None:
            return ""
        plan = self._protection_plan(symbol)
        if plan is None:
            return "protection plan not prepared (REF candle not final)"
        today = self._active_trading_date or ist_session_date()
        if plan.trading_date != today:
            return f"protection plan stale: trading_date {plan.trading_date} != {today}"
        if not plan.valid:
            return f"protection plan invalid: {plan.validation_reason}"
        return ""

    def _note_recovery_ambiguity(self, context: StrategyContext, event: Any) -> None:
        """Both REF HIGH and the entry trigger inside a RECOVERED candle.

        OHLC proves a touch happened, never which came first. With no tick
        sequence available for the missed interval the setup is AMBIGUOUS:
        the day's entry is blocked and any pending broker entry is cancelled
        through the confirmed invalidation path (never assumed cancelled).
        """
        if str(getattr(event, "source", "") or "") != "session_recovery":
            return
        eng = getattr(context.logic, "engine", None)
        if eng is None:
            return
        ref_high = getattr(eng, "refHigh", None)
        sell_low = getattr(eng, "ccSellLow", None)
        if ref_high is None or sell_low is None:
            return
        if not getattr(eng, "isIdle", lambda: True)():
            return  # position open: the protective SL owns the exit
        if not (float(event.high) >= float(ref_high) and float(event.low) <= float(sell_low)):
            return
        key = self._slm_key(event.symbol)
        if key in self._ambiguous_entries:
            return
        self._ambiguous_entries.add(key)
        self._journal.record(
            "ENTRY_SEQUENCE_AMBIGUOUS",
            symbol=event.symbol,
            bar_high=float(event.high),
            bar_low=float(event.low),
            ref_high=float(ref_high),
            trigger=float(sell_low),
            reason="recovered candle spans REF HIGH and entry trigger; touch order unknowable",
        )
        # Confirmed cancellation first (uses current ccSellSet state), then
        # block the setup exactly like a REF-HIGH invalidation.
        self._maybe_cancel_invalidated_entry(event.symbol, float(ref_high))
        with suppress(Exception):
            eng.ccSellSet = False
            eng.ccInvalidated = True
            eng.dayDone = True
        self._slm_done.add(key)
        self._last_entry_block[event.symbol] = (
            "ambiguous touch sequence in recovered interval (blocks today's entry)"
        )

    def _meta_gate_ready(self, eng: Any) -> bool:
        """MetaLabel readiness: C4 verified-processed and no rebuild lag.

        The engine computes metaLabelPass synchronously at the C4 close;
        readiness additionally requires that computation to have happened
        (candleCount>=3) and no history rebuild to be pending. The
        force-pending switch models an external MetaLabel arriving late
        (reference deferral); production leaves it off.
        """
        if self._meta_force_pending or self._rebuild_pending:
            return False
        return int(getattr(eng, "candleCount", 99) or 99) >= 3

    def _release_meta_candidates(self, symbol: str | None = None, ts_str: str = "") -> None:
        """Release queued SL-M candidates exactly once when the gate is ready.

        Runs after invalidation handling on ticks and at step end, so an
        invalidating touch always wins. Every release re-validates from
        live state (engine not invalidated, meta passed, idle, flat,
        dispatch price not crossed) and goes through the normal
        _handle_signal → _submit path with all armed/risk gates intact.
        """
        if not self._meta_candidates:
            return
        for key, cand in list(self._meta_candidates.items()):
            csym = str(cand.get("symbol") or "")
            if symbol is not None and csym != symbol:
                continue
            ctx = next(
                (
                    c
                    for c in self._contexts.values()
                    if getattr(c.logic, "engine", None) is not None
                ),
                None,
            )
            if ctx is None:
                continue
            eng = getattr(ctx.logic, "engine", None)
            if eng is None:
                continue
            if not self._meta_gate_ready(eng):
                continue
            today = self._active_trading_date or ist_session_date()
            ready_ok, _ = self._engine_ready_for_today(eng, today, require_c4=True)
            if not ready_ok:
                continue
            # Gate ready: the candidate now lives or dies on fresh checks.
            self._meta_candidates.pop(key, None)
            if (
                getattr(eng, "ccInvalidated", False)
                or not getattr(eng, "metaLabelPass", False)
                or not getattr(eng, "ccSellSet", False)
                or not eng.isIdle()
                or key in self._slm_done
            ):
                self._journal.record(
                    "META_CANDIDATE_DISCARDED",
                    symbol=csym,
                    reason="engine invalidated/meta-fail/not-idle at release",
                )
                continue
            ledger_qty, _, _ = self._ledger.strategy_state_for(csym)
            if ledger_qty != 0:
                self._journal.record(
                    "META_CANDIDATE_DISCARDED", symbol=csym, reason="position open at release"
                )
                continue
            trigger = float(cand["trigger"])
            fresh_px, fresh_reason = self._fresh_dispatch_price(csym, time.time())
            if fresh_px is None and fresh_reason != "no_market_state_capability":
                # Freshness recovery ke baad expired signal ko late order
                # me convert never: one full bar (30m) ke baad discard.
                with suppress(Exception):
                    cand_epoch = parse_iso_epoch(str(cand.get("timestamp") or ""))
                    if time.time() - float(cand_epoch) > 1800.0:
                        self._meta_candidates.pop(key, None)
                        self._journal.record(
                            "META_CANDIDATE_EXPIRED",
                            symbol=csym,
                            reason=f"signal older than one bar ({fresh_reason})",
                        )
                continue
            dispatch_px = fresh_px if fresh_px is not None else self._last_tick_price.get(csym)
            if dispatch_px is not None and float(dispatch_px) < trigger:
                self._slm_done.add(key)
                self._journal.record(
                    "META_CANDIDATE_CROSSED",
                    symbol=csym,
                    trigger=trigger,
                    dispatch_price=float(dispatch_px),
                )
                continue
            signal = StrategySignal(
                signal_id=f"{ctx.strategy_id}:slm-meta:{cand.get('seq', 0)}",
                strategy_id=ctx.strategy_id,
                strategy_version=ctx.strategy_version,
                timestamp=ts_str or str(cand.get("timestamp") or ""),
                event_seq=int(cand.get("seq", 0) or 0),
                symbol=csym,
                side="SELL",
                price=trigger,
                stop_loss=float(cand["ref_high"]),
                reason="v5.3.0 SLM meta-gate release",
            )
            self._journal.record("META_RELEASED", symbol=csym, trigger=trigger)
            release_epoch = time.time()
            with suppress(Exception):
                parsed = parse_iso_epoch(signal.timestamp)
                if parsed and parsed > 0:
                    release_epoch = float(parsed)
            self._handle_signal(ctx, signal, release_epoch, force_stop_market=True)
            for open_order in self._engine.open_orders():
                if (
                    open_order.symbol == csym
                    and open_order.side == "SELL"
                    and str(open_order.order_type).upper() == "STOP_MARKET"
                ):
                    self._slm_done.add(key)
                    self._slm_pending_symbols.add(csym)
                    break

    def _maybe_cancel_invalidated_entry(self, symbol: str, price: float | None) -> None:
        """Original v5.3.0: an unfilled SELL SLM is cancelled the moment live
        LTP reaches/crosses the reference high. Broker acknowledgement is
        verified; a fill/cancel race is left to reconciliation, never guessed.
        """
        if (
            not price
            or self._broker is None
            or self._mode != ExecutionMode.LIVE
            or symbol not in self._subscribed_symbols
            or symbol in self._invalidation_cancelled
        ):
            return
        cancel = getattr(self._broker, "cancel_order", None)
        if not callable(cancel):
            return
        for ctx in self._contexts.values():
            # A context may declare its instruments; never let one symbol's
            # engine state (refHigh) cancel another symbol's working order.
            instruments = tuple(getattr(ctx.contract, "instruments", ()) or ())
            if instruments and symbol not in instruments:
                continue
            eng = getattr(ctx.logic, "engine", None)
            if eng is None or not getattr(eng, "ccSellSet", False):
                continue
            today = self._active_trading_date or ist_session_date()
            ready_ok, _ = self._engine_ready_for_today(eng, today, require_c4=False)
            if not ready_ok:
                continue
            if not getattr(eng, "isIdle", lambda: False)():
                continue  # already filled — the SL owns the exit, not a cancel
            ref_high = getattr(eng, "refHigh", None)
            if ref_high is None or float(price) < float(ref_high):
                continue
            # Queued MetaGate candidate touched at REF HIGH: discard it —
            # no broker order exists yet, so nothing to cancel at the venue.
            qkey = f"{symbol}|{ist_session_date()}"
            if qkey in self._meta_candidates:
                self._meta_candidates.pop(qkey, None)
                self._journal.record(
                    "META_CANDIDATE_INVALIDATED",
                    symbol=symbol,
                    reason="ref_high touched while queued",
                )
                return
            for order in self._engine.open_orders():
                if order.symbol != symbol or order.side != "SELL":
                    continue
                if order.state not in (
                    OrderState.SUBMITTED,
                    OrderState.ACKNOWLEDGED,
                    OrderState.PARTIALLY_FILLED,
                ):
                    continue
                broker_id = order.broker_order_id
                if not broker_id:
                    continue
                self._invalidation_cancelled.add(symbol)
                try:
                    confirmed = bool(cancel(broker_id))
                except Exception as exc:  # noqa: BLE001 - cancel must not crash ticks
                    confirmed = False
                    self._journal.record("ENTRY_CANCEL_FAILED", symbol=symbol, reason=str(exc))
                if confirmed:
                    self._slm_done.add(f"{symbol}|{order.session_date or ist_session_date()}")
                    with suppress(Exception):
                        self._engine.reconcile(
                            order.client_order_id,
                            OrderState.CANCELLED.value,
                            reason="ref_high invalidation",
                        )
                    self._journal.record(
                        "ENTRY_CANCELLED_INVALIDATION",
                        symbol=symbol,
                        broker_order_id=broker_id,
                    )
                else:
                    # Unconfirmed: leave the order unresolved for reconciliation.
                    self._journal.record(
                        "ENTRY_CANCEL_UNCONFIRMED",
                        symbol=symbol,
                        broker_order_id=broker_id,
                    )
                return

    # ── EOD protection (original v5.3.0: SystemSafetyEngine + FNOExitTimeEngine)
    #
    # Both engines are wall-clock-driven: the position is force-exited at
    # 15:08 IST for F&O-eligible symbols (venue-proven), at 15:15 IST
    # otherwise. This engine lives at the execution layer, so it survives a
    # long-polling live service that stopped delivering the last 30m candle
    # before market close.

    def set_fno_classification(self, symbols: set[str] | None) -> None:
        """Attach venue-proven F&O eligibility for this session's symbols.

        ``None`` (classification unproven) keeps the standard 15:15 EOD
        exit for every symbol — the original fail-safe posture.
        """
        if symbols is None:
            self._fno_symbols = None
        else:
            self._fno_symbols = {str(s) for s in symbols}

    def check_tick_invalidation(self) -> None:
        """Run the tick-level pending-SELL cancellation now (one call per tick)."""
        if self._broker is None or not self._subscribed_symbols:
            return
        marks = getattr(self._provider, "last_close", None)
        if not isinstance(marks, dict):
            return
        for symbol in self._subscribed_symbols:
            price = marks.get(symbol)
            if isinstance(price, (int, float)):
                self._maybe_cancel_invalidated_entry(symbol, float(price))

    def eod_sweep(self, now_ist: datetime | None = None) -> None:
        """Wall-clock EOD protection: cancel pending entries, force-exit positions.

        Idempotent per day per symbol; always journaled, never raises, never
        blocks new entries elsewhere. Fail-safe: floor, journal residuals.
        """
        if self._broker is None or self._mode != ExecutionMode.LIVE:
            return
        now_ist = now_ist or datetime.now(VENUE_TZ)
        if now_ist.tzinfo is None:
            now_ist = now_ist.replace(tzinfo=VENUE_TZ)
        now_ist = now_ist.astimezone(VENUE_TZ)
        day = ist_session_date()
        if self._eod_date != day:
            self._eod_date = day
            self._eod_done = set()
            self._eod_attempts = {}
            self._eod_exit_order = {}
        minute = now_ist.hour * 60 + now_ist.minute
        for symbol in self._subscribed_symbols:
            is_fno = self._fno_symbols is not None and symbol in self._fno_symbols
            cutoff = _FNO_EXIT_MINUTES if is_fno else _EOD_EXIT_MINUTES
            if minute < cutoff or symbol in self._eod_done:
                continue
            reason = "fno_exit_time" if is_fno else "eod_exit_time"
            qkey = f"{symbol}|{day}"
            if qkey in self._meta_candidates:
                self._meta_candidates.pop(qkey, None)
                self._journal.record("META_CANDIDATE_EXPIRED", symbol=symbol, reason=reason)
            exit_client_id = self._eod_exit_order.get(symbol)
            if exit_client_id is not None:
                tracked = self._engine.get(exit_client_id)
                if tracked is not None and tracked.state not in TERMINAL_STATES:
                    continue  # exit order working at the venue
                self._eod_exit_order.pop(symbol, None)
            if not self._eod_cancel_pending_orders(symbol):
                continue  # a cancel must confirm before we stack an exit
            position = self._ledger.position(symbol)
            if position.flat:
                self._eod_done.add(symbol)
                continue
            if self._eod_attempts.get(symbol, 0) >= 6:
                self._eod_done.add(symbol)
                self._journal.record(
                    "EOD_EXIT_RESIDUAL",
                    symbol=symbol,
                    reason="exit attempts exhausted; residual exposed",
                )
                continue
            self._eod_attempts[symbol] = self._eod_attempts.get(symbol, 0) + 1
            self._eod_place_exit(symbol, reason)

    def _eod_cancel_pending_orders(self, symbol: str) -> bool:
        """Confirmed cancels for every working order of the symbol.

        Returns True when nothing working remains (or all confirmed), False
        while any cancel is still unconfirmed (caller retries next tick).
        """
        assert self._broker is not None
        for order in self._engine.open_orders():
            if order.symbol != symbol:
                continue
            if order.state not in (
                OrderState.SUBMITTED,
                OrderState.ACKNOWLEDGED,
                OrderState.PARTIALLY_FILLED,
            ):
                continue
            broker_id = order.broker_order_id
            if not broker_id:
                # Never stack a market exit on top of an unlinked working
                # order: if it fills, the exit would open a reverse position.
                # Reconciliation links it (or proves it dead) and the next
                # tick retries; this symbol only, never the whole sweep.
                self._journal.record(
                    "EOD_CANCEL_NOLINK",
                    symbol=symbol,
                    client_order_id=order.client_order_id,
                    reason="no broker order id",
                )
                return False
            is_sl = order.intent_id.startswith("sl:") or order.client_order_id.startswith("sl:")
            if is_sl:
                self._eod_cancelling_sl.add(order.client_order_id)
            self._sync_journal_durable()
            try:
                confirmed = bool(self._broker.cancel_order(broker_id))
            except Exception as exc:  # noqa: BLE001 - cancellation is risk reducing
                confirmed = False
                if is_sl:
                    self._eod_cancelling_sl.discard(order.client_order_id)
                self._journal.record(
                    "EOD_CANCEL_FAILED",
                    symbol=symbol,
                    client_order_id=order.client_order_id,
                    reason=str(exc),
                )
            if not confirmed:
                if is_sl:
                    self._eod_cancelling_sl.discard(order.client_order_id)
                self._journal.record(
                    "EOD_CANCEL_UNCONFIRMED",
                    symbol=symbol,
                    client_order_id=order.client_order_id,
                    broker_order_id=broker_id,
                )
                return False
            with suppress(Exception):
                self._engine.reconcile(
                    order.client_order_id, OrderState.CANCELLED.value, reason="eod sweep"
                )
            if is_sl:
                prot = self._stop_protection.get(symbol)
                if prot is not None and prot.get("client_order_id") == order.client_order_id:
                    prot["state"] = "CANCELLED_FOR_EOD"
            self._journal.record(
                "EOD_ORDER_CANCELLED",
                symbol=symbol,
                client_order_id=order.client_order_id,
                broker_order_id=broker_id,
            )
        return True

    def _eod_place_exit(self, symbol: str, reason: str) -> bool:
        """Market-exit the current open position (risk-reducing; sent even
        if the dispatch circuits are open). Returns True when submitted."""
        assert self._broker is not None
        position = self._ledger.position(symbol)
        if position.flat:
            return False
        quantity = floor(abs(position.quantity))
        if quantity <= 0:
            return False
        # Convention: BUY fills -> +qty (LONG), SELL fills -> -qty (SHORT).
        side = "SELL" if position.quantity > 0 else "BUY"
        day = self._active_trading_date or ist_session_date()
        self._sl_seq = max(self._sl_seq, self._max_sl_seq_for_day(day)) + 1
        intent_id = f"{reason}:{symbol}:{_compact_session_date(day)}:{self._sl_seq}"
        client_order_id = f"{intent_id}:o1"
        plan = OrderPlan(
            intent_id=intent_id,
            symbol=symbol,
            side=side,
            quantity=float(quantity),
            order_type="MARKET",
        )
        order = BrokerOrder(
            client_order_id=client_order_id,
            intent_id=intent_id,
            symbol=symbol,
            side=side,
            quantity=float(quantity),
            session_date=ist_session_date(),
            order_type="MARKET",
        )
        try:
            self._engine.create(order)
            self._engine.transition(client_order_id, OrderState.VALIDATED, reason=reason)
            self._sync_journal_durable()
            broker_id = self._broker.place_order(plan, client_order_id)
            if not broker_id:
                # A venue that returns no id cannot be proven submitted. Keep
                # it tracked as UNKNOWN so the next tick never double-exits.
                self._eod_exit_order[symbol] = client_order_id
                with suppress(Exception):
                    self._engine.transition(
                        client_order_id, OrderState.UNKNOWN, reason="no broker order id"
                    )
                self._journal.record("EOD_EXIT_UNKNOWN", symbol=symbol, reason="no broker order id")
                return True
            self._engine.transition(
                client_order_id, OrderState.SUBMITTED, reason=reason, broker_order_id=str(broker_id)
            )
        except Exception as exc:  # noqa: BLE001 - EOD must not raise
            kind, safe_reason = classify_exception(exc)
            if kind in ("TIMEOUT", "NETWORK", "RATE_LIMITED"):
                self._eod_exit_order[symbol] = client_order_id
                with suppress(Exception):
                    self._engine.transition(client_order_id, OrderState.UNKNOWN, reason=safe_reason)
                self._journal.record("EOD_EXIT_UNKNOWN", symbol=symbol, reason=safe_reason)
                return True
            with suppress(Exception):
                self._engine.transition(client_order_id, OrderState.REJECTED, reason=safe_reason)
            self._journal.record(
                "EOD_EXIT_REJECTED",
                symbol=symbol,
                client_order_id=client_order_id,
                reason=safe_reason,
            )
            return False
        self._eod_exit_order[symbol] = client_order_id
        self._broker_calls += 1
        self._journal.record(
            "EOD_EXIT_SENT",
            symbol=symbol,
            client_order_id=client_order_id,
            broker_order_id=str(broker_id),
            side=side,
            quantity=float(quantity),
            reason=reason,
        )
        return True

    def sync_obr_broker_candles(
        self,
        symbol: str,
        *,
        now_dt: datetime | None = None,
        history_adapter: Any = None,
    ) -> Any:
        """Fetch & verify OBR C1C4 broker Daily + 1m windows as single candle truth."""
        svc = self._obr_candle_service
        if svc is None:
            return None
        adapter = history_adapter if history_adapter is not None else self._broker
        today = self._active_trading_date or ist_session_date()
        # Honor user-configured OBR thresholds and exit window rather than
        # silently falling back to hardcoded defaults.
        eval_kwargs: dict[str, Any] = {"now_dt": now_dt}
        for ctx in self._contexts.values():
            if not _is_obr_c1c4_context(ctx):
                continue
            cfg = getattr(getattr(getattr(ctx, "logic", None), "engine", None), "cfg", None)
            if cfg is not None:
                if hasattr(cfg, "c1ThresholdPct"):
                    eval_kwargs["c1_threshold_pct"] = cfg.c1ThresholdPct
                if hasattr(cfg, "c4ThresholdPct"):
                    eval_kwargs["c4_threshold_pct"] = cfg.c4ThresholdPct
                if hasattr(cfg, "exitHour") and hasattr(cfg, "exitMinute"):
                    eval_kwargs["exit_hm"] = (int(cfg.exitHour), int(cfg.exitMinute))
                break
        snap = svc.evaluate_obr_session(adapter, symbol, today, **eval_kwargs)
        self._obr_session_candles[symbol] = snap
        pc = snap.prev_close
        if pc.is_verified and pc.close is not None:
            self._journal.record(
                "PREV_CLOSE_VERIFIED",
                symbol=symbol,
                session_date=today,
                prev_trading_date=pc.prev_trading_date,
                close=pc.close,
                status=pc.status.value,
                cache_hit=pc.cache_hit,
                source=pc.source,
            )
            setter = getattr(self._provider, "set_verified_prev_close", None)
            if callable(setter):
                with suppress(Exception):
                    setter(symbol, float(pc.close))
            for ctx in self._contexts.values():
                eng = getattr(getattr(ctx, "logic", None), "engine", None)
                if eng is not None and callable(getattr(eng, "set_verified_prev_close", None)):
                    with suppress(Exception):
                        eng.set_verified_prev_close(
                            float(pc.close), pc.prev_trading_date, session_date=today
                        )
        else:
            self._last_entry_block[symbol] = (
                f"verified prev_close unavailable ({pc.status.value}): {pc.reason}"
            )
            self._journal.record(
                "PREV_CLOSE_BLOCKED",
                symbol=symbol,
                session_date=today,
                status=pc.status.value,
                reason=pc.reason,
            )
        if snap.status != "VERIFIED":
            reason = "; ".join(snap.reasons) or "broker 1m candle validation failed"
            self._last_entry_block[symbol] = reason
            self._journal.record(
                "OBR_BROKER_CANDLE_BLOCKED",
                symbol=symbol,
                session_date=today,
                reasons=list(snap.reasons),
            )
        return snap

    @property
    def order_audit(self) -> OrderAuditTracker:
        """Read-only accessor for the 4-stage order verification tracker."""
        return self._order_audit

    def _handle_signal(
        self,
        context: StrategyContext,
        signal: StrategySignal,
        now_epoch: float,
        *,
        force_stop_market: bool = False,
    ) -> None:
        sig_key = (signal.strategy_id, signal.event_seq)
        if sig_key in self._processed_signals:
            self._journal.record(
                "SIGNAL_DUPLICATE_SKIPPED",
                strategy_id=signal.strategy_id,
                event_seq=signal.event_seq,
                signal_id=signal.signal_id,
            )
            return
        if len(self._processed_signals) >= 10000:
            self._processed_signals.clear()
        self._processed_signals.add(sig_key)
        ledger_qty, side, _ = self._ledger.strategy_state_for(signal.symbol)
        raw_side = str(signal.side).upper()

        if raw_side == "CLOSE":
            if ledger_qty == 0:
                return  # nothing to exit in the single-position model
            effective_side = "SELL" if ledger_qty > 0 else "BUY"
            is_entry = False
        elif raw_side == "BUY":
            if ledger_qty > 0:
                return  # already long — single-position model skips re-entry
            if ledger_qty < 0:
                # Covering open short position
                effective_side = "BUY"
                is_entry = False
            else:
                # Opening new long position
                effective_side = "BUY"
                is_entry = True
        elif raw_side == "SELL":
            if ledger_qty < 0:
                return  # already short — single-position model skips re-entry
            if ledger_qty > 0:
                # Exiting open long position
                effective_side = "SELL"
                is_entry = False
            else:
                # Opening new short position
                effective_side = "SELL"
                is_entry = True
        else:
            return

        if is_entry and self._entry_block_reason:
            self._journal.record(
                "ENTRY_BLOCKED_RECOVERY",
                symbol=signal.symbol,
                reason=self._entry_block_reason,
            )
            return

        # v5.3.0 SLM duplicate guard: once today's SLM entry for this symbol
        # has been placed/consumed, the bar-close confirmation signal must
        # never create a second (market) entry order.
        if is_entry and not force_stop_market and self._slm_key(signal.symbol) in self._slm_done:
            self._journal.record(
                "ENTRY_DUPLICATE_SUPPRESSED",
                symbol=signal.symbol,
                reason="SLM entry already placed/consumed for session",
            )
            return

        # Defense-in-depth BUG-02 contract: OBR C1C4 entries are strictly SELL
        # STOP_MARKET (SL-M) placed via the armed break-candle path. Never allow
        # BUY entries, LIMIT conversions, or direct MARKET fallbacks.
        is_obr_entry = is_entry and _is_obr_c1c4_context(context)
        if is_obr_entry:
            eng_obj = getattr(getattr(context, "logic", None), "engine", None)
            entry_mode = str(getattr(getattr(eng_obj, "cfg", None), "entryMode", "SELL")).upper()
            if entry_mode == "SELL" and effective_side != "SELL":
                self._journal.record(
                    "ENTRY_BLOCKED_SELL_ONLY",
                    symbol=signal.symbol,
                    side=effective_side,
                    reason="OBR C1C4 is SELL-only",
                )
                return
            if self._mode == ExecutionMode.LIVE and not force_stop_market:
                self._journal.record(
                    "ENTRY_BLOCKED_NON_SLM_PATH",
                    symbol=signal.symbol,
                    reason="OBR C1C4 LIVE entry requires armed SELL STOP_MARKET path",
                )
                return
            trigger_check = float(signal.price or 0.0)
            if not math.isfinite(trigger_check) or trigger_check <= 0.0:
                self._journal.record(
                    "ENTRY_BLOCKED_INVALID_SLM_TRIGGER",
                    symbol=signal.symbol,
                    trigger=signal.price,
                    reason="OBR C1C4 SL-M trigger must be positive finite",
                )
                return
            force_stop_market = True

        context.intent_seq += 1
        intent_id = make_session_intent_id(
            signal.strategy_id,
            signal.strategy_version,
            ist_session_date(),
            signal.event_seq,
            context.intent_seq,
            symbol=signal.symbol,
        )

        if is_entry:
            if self._mode == ExecutionMode.LIVE:
                sized = self._live_sized_quantity(intent_id, signal, now_epoch, context=context)
                if sized is None:
                    return
                quantity = float(floor(sized.quantity))
            else:
                quantity = float(floor(self._default_quantity(signal)))
                resolved_stop = self._resolve_signal_stop(signal, context)
                if resolved_stop is not None and resolved_stop > 0:
                    self._stop_levels[signal.symbol] = resolved_stop
                    self._entry_stop_prices[intent_id] = resolved_stop
            if quantity < 1:
                return
            target = (ledger_qty + quantity) if effective_side == "BUY" else (ledger_qty - quantity)
        else:
            quantity = float(floor(abs(ledger_qty))) if abs(ledger_qty) >= 1 else abs(ledger_qty)
            target = 0.0
        posture = self._confidence.evaluate(self._confidence_input(signal.symbol))
        preferences = self._confidence.preferences(posture)
        if preferences.get("halt"):
            self._journal.record(
                "EXECUTION_HALTED", reason="adaptive posture HALT", intent_id=intent_id
            )
            return
        enforce_slm = bool(force_stop_market or is_obr_entry)
        intent = ExecutionIntent(
            intent_id=intent_id,
            strategy_id=signal.strategy_id,
            strategy_version=signal.strategy_version,
            signal_id=signal.signal_id,
            timestamp=signal.timestamp,
            event_seq=signal.event_seq,
            symbol=signal.symbol,
            side=effective_side,
            target_position_qty=target,
            quantity=quantity,
            urgency="normal",
            preferred_order_type=(
                "STOP_MARKET"
                if enforce_slm
                else ("LIMIT" if preferences.get("prefer_limit") else "MARKET")
            ),
            reason=signal.reason,
            confidence=signal.confidence,
        )
        snapshot = self._ledger.snapshot({signal.symbol: signal.price})
        spread = self._broker.reference_spread(signal.symbol) if self._broker else None
        sig_ts = str(signal.timestamp)
        if len(sig_ts) == 19 and "+" not in sig_ts and "Z" not in sig_ts:
            sig_ts = f"{sig_ts}+05:30"
        request = RiskRequest(
            intent_id=intent.intent_id,
            strategy_id=intent.strategy_id,
            symbol=intent.symbol,
            side=intent.side,
            quantity=intent.quantity,
            price=signal.price,
            timestamp=sig_ts,
            position_qty=ledger_qty,
            day_pnl=snapshot.day_pnl,
            strategy_day_pnl=snapshot.day_pnl,
            equity=snapshot.equity,
            available_capital=snapshot.available_capital,
            spread_pct=spread,
            data_age_seconds=0.0,
            broker_healthy=self._broker.health()[0] if self._broker else False,
            orders_today=self._orders_today,
            last_order_epoch=self._last_order_epoch,
            now_epoch=now_epoch,
        )
        decision = self._risk.evaluate(request)
        if not decision.approved:
            self._journal.record(
                "RISK_DENIED", intent_id=intent.intent_id, reasons=list(decision.reasons)
            )
            self._emit(RiskDenied(self._request_id, intent.intent_id, tuple(decision.reasons)))
            return
        self._journal.record("RISK_APPROVED", intent_id=intent.intent_id)
        self._emit(RiskApproved(self._request_id, intent.intent_id))
        prefs = ExecutionPreferences(
            prefer_limit=False if enforce_slm else bool(preferences.get("prefer_limit")),
            size_multiplier=1.0,
        )
        if enforce_slm:
            # Original v5.3.0 execution: pending SELL SL-M at the break-candle
            # low, placed NOW (break-candle close) — never converted to LIMIT
            # or MARKET by adaptive confidence or fallback logic. Stop (refHigh)
            # attaches after fill via the existing protective-stop machinery.
            plan = OrderPlan(
                intent_id=intent.intent_id,
                symbol=intent.symbol,
                side=intent.side,
                quantity=intent.quantity,
                order_type="STOP_MARKET",
                stop_price=float(signal.price),
                limit_price=None,
                price=float(signal.price),
            )
        else:
            plan = self._planner.plan(intent, signal.price, prefs)
        if is_obr_entry and (
            plan.order_type != "STOP_MARKET"
            or plan.side != "SELL"
            or plan.limit_price is not None
            or plan.stop_price is None
            or float(plan.stop_price) <= 0.0
        ):
            self._journal.record(
                "ENTRY_BLOCKED_ORDER_TYPE_CONTRACT",
                intent_id=intent.intent_id,
                symbol=plan.symbol,
                order_type=plan.order_type,
                side=plan.side,
                reason="OBR C1C4 entry contract violated; refusing non-SL-M order",
            )
            return
        # Risk re-validates the FINAL planned quantity (adaptive shrink applied).
        final_request = RiskRequest(
            intent_id=intent.intent_id + ":final",
            strategy_id=intent.strategy_id,
            symbol=plan.symbol,
            side=plan.side,
            quantity=plan.quantity,
            price=signal.price,
            timestamp=sig_ts,
            position_qty=ledger_qty,
            day_pnl=snapshot.day_pnl,
            strategy_day_pnl=snapshot.day_pnl,
            equity=snapshot.equity,
            available_capital=snapshot.available_capital,
            spread_pct=spread,
            data_age_seconds=0.0,
            broker_healthy=self._broker.health()[0] if self._broker else False,
            orders_today=self._orders_today,
            last_order_epoch=self._last_order_epoch,
            now_epoch=now_epoch,
        )
        final_decision = self._risk.evaluate(final_request)
        if not final_decision.approved:
            self._journal.record(
                "RISK_DENIED", intent_id=intent.intent_id, reasons=list(final_decision.reasons)
            )
            self._emit(
                RiskDenied(self._request_id, intent.intent_id, tuple(final_decision.reasons))
            )
            return
        self._submit(intent, plan, now_epoch)

    def _default_quantity(self, signal: StrategySignal) -> float:
        snapshot = self._ledger.snapshot({signal.symbol: signal.price})
        return native_default_quantity(
            snapshot.available_capital, signal.price, self._risk.policy.max_order_qty
        )

    def _live_broker_capital(self, now_epoch: float) -> BrokerCapital | None:
        """Read REAL broker available capital (LIVE sizing source of truth).

        Returns ``None`` when the venue reports nothing usable — the caller
        blocks instead of fabricating capital. Never raises, never caches:
        every signal re-reads, so a capital change between calculations is
        picked up and a failed read cannot launder a stale number in.
        """
        broker = self._broker
        funds_fn = getattr(broker, "funds", None)
        if not callable(funds_fn):
            return None
        try:
            payload = funds_fn()
        except Exception:
            return None
        if not isinstance(payload, dict):
            return None
        raw_available: Any = (
            payload.get("available")
            if payload.get("available") is not None
            else (
                payload.get("available_margin")
                if payload.get("available_margin") is not None
                else (
                    payload.get("available_balance")
                    if payload.get("available_balance") is not None
                    else payload.get("equityAmount")
                )
            )
        )
        try:
            available = float(raw_available)
        except (TypeError, ValueError):
            return None
        if available != available or available in (float("inf"), float("-inf")):
            return None
        return BrokerCapital(available=available, fetched_epoch=now_epoch, source="broker")

    def _resolve_signal_stop(
        self, signal: StrategySignal, context: StrategyContext | None = None
    ) -> float | None:
        """Resolve stop loss from signal or strategy internal state (never invent)."""
        if signal.stop_loss is not None and signal.stop_loss > 0:
            return float(signal.stop_loss)
        if context is not None and context.logic is not None:
            engine = getattr(context.logic, "engine", None)
            sl = getattr(context.logic, "slPrice", None)
            if sl is None and engine is not None:
                sl = getattr(engine, "slPrice", None)
            if sl is None:
                sl = getattr(context.logic, "sl_price", None)
            if sl is None and engine is not None:
                sl = getattr(engine, "sl_price", None)
            if sl is None:
                sl = getattr(context.logic, "_pending_sl", None)
            if sl is not None and not callable(sl):
                try:
                    val = float(sl)
                    if val > 0:
                        return val
                except (TypeError, ValueError):
                    pass
        return None

    def _live_sized_quantity(
        self,
        intent_id: str,
        signal: StrategySignal,
        now_epoch: float,
        context: StrategyContext | None = None,
    ) -> SizingVerdict | None:
        """Size one LIVE entry through the Phase-3 risk pipeline.

        Returns the READY verdict (remembered for the final ``_submit``
        gate) or records ``RISK_DENIED`` and returns ``None`` to block.
        Consumes the strategy's stop level, or resolves defensive risk stop.
        """
        stop_price = self._resolve_signal_stop(signal, context)
        verdict = size_position(
            broker_capital=self._live_broker_capital(now_epoch),
            entry_price=signal.price,
            stop_price=stop_price,
            mode="LIVE",
            now_epoch=now_epoch,
        )
        if not verdict.ready:
            entry_px = float(signal.price) if signal.price is not None else None
            rps = (
                abs(entry_px - float(stop_price))
                if (entry_px is not None and stop_price is not None)
                else None
            )
            self._journal.record(
                "RISK_DENIED",
                intent_id=intent_id,
                symbol=signal.symbol,
                trading_date=self._active_trading_date or ist_session_date(),
                reasons=[verdict.reason],
                broker_capital=verdict.broker_capital,
                effective_capital=verdict.effective_capital,
                max_risk_per_stock=verdict.max_risk_per_stock,
                entry_price=entry_px,
                stop_price=stop_price,
                risk_per_share=rps,
            )
            self._emit(RiskDenied(self._request_id, intent_id, (verdict.reason,)))
            return None
        self._journal.record(
            "RISK_VALIDATED",
            intent_id=intent_id,
            quantity=verdict.quantity,
            planned_risk=verdict.planned_risk,
        )
        self._emit(RiskApproved(self._request_id, intent_id))
        self._sized_risk[intent_id] = verdict
        # The strategy's own stop now anchors this symbol's protective-stop
        # requirement (placed after the entry fill, sized on filled qty).
        if verdict.stop_price is not None and verdict.stop_price > 0:
            self._stop_levels[signal.symbol] = verdict.stop_price
            self._entry_stop_prices[intent_id] = float(verdict.stop_price)
        return verdict

    def _pre_order_checks(self, intent: ExecutionIntent, plan: OrderPlan) -> tuple[str, str] | None:
        """Final pre-order safety gate (fail-closed). Returns ``(kind,
        reason)`` to BLOCK, or ``None`` to let the order continue.

        Every check reads live facts — mode, arming, broker health, order
        stream, market-data freshness, reconciliation, sizing verdict and
        the engine's own open orders. Uncertain means blocked, never
        partially executed. The two legacy journal kinds for unarmed /
        unhealthy venues are preserved verbatim.
        """
        assert self._broker is not None
        live = self._mode == ExecutionMode.LIVE
        if self._lifecycle.state != LifecycleState.RUNNING:
            return ("ORDER_BLOCKED", f"session not running ({self._lifecycle.state.value})")
        if live and self._armed != LiveArm.ARMED:
            return ("ORDER_BLOCKED_UNARMED", "live not armed")
        if live:
            from broker.providers.fyers.live_market_data import is_nse_market_open

            clock_epoch_fn: Any = getattr(self._broker, "now_epoch", None)
            if callable(clock_epoch_fn):
                now_ts = float(cast(Any, clock_epoch_fn()))
                if not is_nse_market_open(now_ts):
                    return ("ORDER_BLOCKED", "NSE market is not open or session is unverified")
            healthy, health_reason = self._broker.health()
            if not healthy:
                return ("ORDER_BLOCKED_UNHEALTHY", f"broker unhealthy: {health_reason}")
            stream_health_fn: Any = getattr(self._broker, "order_stream_health", None)
            if callable(stream_health_fn):
                try:
                    stream_result: Any = stream_health_fn()
                    stream_ok, stream_reason = bool(stream_result[0]), str(stream_result[1])
                except Exception as exc:
                    return ("ORDER_BLOCKED", f"order stream unreadable: {exc}")
                if not stream_ok:
                    return ("ORDER_BLOCKED", f"order stream unhealthy: {stream_reason}")
            if self._normalizer.is_stale(plan.symbol):
                return ("ORDER_BLOCKED", f"market data stale for {plan.symbol}")
            dropped_now = _overflow_count(getattr(self._provider, "overflow_dropped", 0))
            baseline = _overflow_count(self._overflow_baseline)
            trading_now = _overflow_count(getattr(self._provider, "consumer_dropped", 0))
            trading_base = _overflow_count(self._trading_drop_baseline)
            if dropped_now > baseline or trading_now > trading_base:
                # Verified recovery (never a blind reset): rebaseline ONLY
                # when ALL continuity evidence holds together —
                #   1. sustained clean window (>=120s, no new genuine drops
                #      on EITHER the venue-global or this-consumer counter)
                #   2. broker reconciliation SAFE (positions/orders proven)
                #   3. candle/strategy state trusted (no rebuild pending,
                #      no alignment/entry block active)
                #   4. this symbol's feed is fresh right now
                #   5. no UNKNOWN orders awaiting reconciliation
                # Broker-recon SAFE alone does NOT prove market-data
                # completeness; the timer alone never recovers anything.
                # Phase-2 audit: the global counter alone was blind to
                # trading-consumer loss (idle-excluded consumers account
                # their gap per-consumer) — both counters gate here now.
                last_ov = getattr(self._provider, "last_overflow_mono", None)
                clean_global_s = (
                    (time.monotonic() - float(last_ov))
                    if isinstance(last_ov, (int, float))
                    else None
                )
                last_tdrop = getattr(self._provider, "last_drop_mono", None)
                clean_trading_s = (
                    (time.monotonic() - float(last_tdrop))
                    if isinstance(last_tdrop, (int, float))
                    else None
                )
                fresh_epoch = float(self._freshness_epoch.get(plan.symbol, 0.0) or 0.0)
                symbol_fresh = fresh_epoch > 0 and (time.time() - fresh_epoch) <= 120.0
                unknown_pending = any(
                    str(getattr(getattr(o, "state", ""), "value", getattr(o, "state", "")))
                    .upper()
                    .endswith("UNKNOWN")
                    for o in self._engine.open_orders()
                )
                state_trusted = not self._rebuild_pending and not self._entry_block_reason
                global_ok = clean_global_s is not None and clean_global_s >= 120.0
                trading_ok = clean_trading_s is not None and clean_trading_s >= 120.0
                if (
                    (dropped_now <= baseline or global_ok)
                    and (trading_now <= trading_base or trading_ok)
                    and not self._reconciliation.blocks_live
                    and state_trusted
                    and symbol_fresh
                    and not unknown_pending
                ):
                    if dropped_now > baseline:
                        self._overflow_baseline = dropped_now
                        self._journal.record(
                            "DATA_RECOVERED",
                            dropped_total=dropped_now,
                            clean_seconds=round(clean_global_s or 0.0, 1),
                        )
                    if trading_now > trading_base:
                        self._trading_drop_baseline = trading_now
                        self._journal.record(
                            "DATA_RECOVERED_TRADING",
                            trading_dropped_total=trading_now,
                            clean_seconds=round(clean_trading_s or 0.0, 1),
                        )
                else:
                    unmet = []
                    if dropped_now > baseline and not global_ok:
                        unmet.append("drop-clean window not yet proven")
                    if trading_now > trading_base and not trading_ok:
                        unmet.append("trading-consumer clean window not yet proven")
                    if self._reconciliation.blocks_live:
                        unmet.append("reconciliation not SAFE")
                    if not state_trusted:
                        unmet.append("strategy candle state not trusted (rebuild/blocked)")
                    if not symbol_fresh:
                        unmet.append(f"no fresh ticks for {plan.symbol}")
                    if unknown_pending:
                        unmet.append("UNKNOWN orders pending reconciliation")
                    if trading_now > trading_base:
                        return (
                            "ORDER_BLOCKED",
                            f"trading ticks lost: {trading_now - trading_base} missed by this"
                            f" consumer since session start (recovery unmet: {'; '.join(unmet)})",
                        )
                    lost = dropped_now - baseline
                    return (
                        "ORDER_BLOCKED",
                        f"market data unreliable: {lost} ticks dropped since session start"
                        f" (recovery unmet: {'; '.join(unmet)})",
                    )
        if self._reconciliation.blocks_live:
            return ("ORDER_BLOCKED", "reconciliation blocks live")
        if not plan.symbol:
            return ("ORDER_BLOCKED", "invalid symbol")
        if plan.quantity < 1:
            return (
                "ORDER_BLOCKED",
                f"quantity < 1 unit ({plan.quantity}); skipping dispatch",
            )
        if float(plan.quantity) != int(float(plan.quantity)):
            return (
                "ORDER_BLOCKED",
                f"quantity must be whole integer units, got {plan.quantity}",
            )
        is_entry = intent.target_position_qty != 0.0
        if live and is_entry and (self._sl_attention or self._sl_tracker.has_attention):
            attn = ", ".join(sorted(self._sl_attention)) or "SL_ATTENTION"
            return (
                "ORDER_BLOCKED",
                f"unresolved protective-stop failure ({attn}) blocks new entries",
            )
        if live and is_entry and intent.intent_id not in self._sized_risk:
            return ("ORDER_BLOCKED", "risk not validated for live order")

        # ── Buying-Power & Broker-required MIS margin validation ──
        # Fetch actual broker-required MIS margin for each stock.
        # Compare required margin with actual available funds independently.
        # Allow order only when all existing risk checks and broker margin checks pass.
        # Never assume fixed 5x leverage.
        if is_entry:
            margin_fn = getattr(self._broker, "order_margin", None)
            if callable(margin_fn):
                try:
                    margin_val: Any = margin_fn(plan)
                    required_margin = float(margin_val)
                except Exception as exc:
                    return ("ORDER_BLOCKED", f"broker margin check failed: {exc}")

                funds_fn = getattr(self._broker, "funds", None)
                avail_funds: float | None = None
                # Same-placement dedupe (Phase-3.0 profiling): sizing just
                # read broker funds milliseconds ago in this very call chain;
                # a second funds() round-trip measured ~50ms on slow links.
                # Only the LIVE sized verdict is reused (fetched this
                # placement); anything else still reads the venue fresh.
                sized_verdict = self._sized_risk.get(intent.intent_id)
                verdict_capital = getattr(sized_verdict, "broker_capital", None)
                if isinstance(verdict_capital, (int, float)) and not isinstance(
                    verdict_capital, bool
                ):
                    avail_funds = float(verdict_capital)
                elif callable(funds_fn):
                    try:
                        f_data: Any = funds_fn() or {}
                        if isinstance(f_data, dict):
                            raw_avail: Any = f_data.get("available")
                            if raw_avail is None:
                                raw_avail = f_data.get("available_margin") or f_data.get(
                                    "available_balance"
                                )
                            if raw_avail is not None:
                                avail_funds = float(raw_avail)
                    except Exception:
                        avail_funds = None

                if avail_funds is None or avail_funds <= 0.0:
                    return (
                        "ORDER_BLOCKED",
                        "insufficient buying power: available funds unreadable or zero",
                    )

                if required_margin > avail_funds:
                    return (
                        "ORDER_BLOCKED",
                        f"insufficient buying power: required margin ₹{required_margin:,.2f} "
                        f"exceeds available funds ₹{avail_funds:,.2f}",
                    )

        if self._engine.by_intent(intent.intent_id) is not None:
            return ("ORDER_BLOCKED", f"duplicate intent: {intent.intent_id}")
        for open_order in self._engine.open_orders():
            if open_order.state == OrderState.UNKNOWN:
                detail = f": {open_order.reason}" if open_order.reason else ""
                return (
                    "ORDER_BLOCKED",
                    f"ऑर्डर की पुष्टि बाकी — unresolved UNKNOWN order {open_order.client_order_id} "
                    f"requires reconciliation{detail}",
                )
            if open_order.intent_id.startswith("sl:"):
                continue  # protective stops never block strategy orders
            if open_order.symbol == plan.symbol and open_order.side == plan.side:
                return (
                    "ORDER_BLOCKED",
                    f"duplicate active order for {plan.symbol} {plan.side}",
                )
        return None

    def _submit(self, intent: ExecutionIntent, plan: OrderPlan, now_epoch: float) -> None:
        assert self._broker is not None
        if plan.quantity <= 0:
            self._journal.record(
                "ORDER_SKIPPED", intent_id=intent.intent_id, reason="zero quantity"
            )
            return
        # NSE equity has no fractional shares: floor advisory-shrunk
        # quantities to whole shares (FLOOR only ever reduces risk, so the
        # sizing ceiling still holds). A floored-to-zero order is skipped,
        # never rounded up.
        whole_shares = floor(plan.quantity)
        if whole_shares <= 0:
            self._journal.record(
                "ORDER_SKIPPED", intent_id=intent.intent_id, reason="quantity floors to zero"
            )
            return
        if float(whole_shares) != plan.quantity:
            self._journal.record(
                "QUANTITY_FLOORED",
                intent_id=intent.intent_id,
                intended=plan.quantity,
                quantity=float(whole_shares),
            )
            plan = replace(plan, quantity=float(whole_shares))
        # Exact tick-grid validation for every priced ENTRY order (limit or
        # stop). Market orders carry no price and need no tick. Strategy
        # prices are never silently re-rounded: an off-grid value blocks the
        # entry with the exact field and reason.
        if intent.target_position_qty != 0.0:
            priced_block = self._priced_entry_block(plan)
            if priced_block is not None:
                field_name, reason = priced_block
                self._journal.record(
                    "ENTRY_BLOCKED_TICK",
                    intent_id=intent.intent_id,
                    symbol=plan.symbol,
                    field=field_name,
                    reason=reason,
                )
                self._last_entry_block[plan.symbol] = reason
                return
        # The pre-order check and the broker call run as ONE atomic step
        # under the dispatch lock: disarm() takes the same lock, so STOP
        # cannot land between "checks passed" and "order handed to broker".
        # The lock is held across the broker call on purpose — disarm waits
        # for the in-flight call to finish, then guarantees no new one starts.
        with self._dispatch_lock:
            blocked = self._pre_order_checks(intent, plan)
        if blocked is not None:
            kind, reason = blocked
            self._journal.record(kind, intent_id=intent.intent_id, reason=reason)
            self._last_entry_block[plan.symbol] = reason
            return
        client_order_id = f"{intent.intent_id}:o1"
        order = BrokerOrder(
            client_order_id=client_order_id,
            intent_id=intent.intent_id,
            symbol=plan.symbol,
            side=plan.side,
            quantity=plan.quantity,
            session_date=ist_session_date(),
            order_type=plan.order_type,
            limit_price=plan.limit_price,
            stop_price=plan.stop_price,
        )
        # FINAL Phase-3 gate: re-validate the planned quantity against the
        # sizing verdict's ceiling immediately before the LIVE order path.
        # Catches planner-adjusted or manually inflated quantities that
        # would push planned risk past the 0.15% per-stock limit.
        sized = self._sized_risk.pop(intent.intent_id, None)
        if sized is not None:
            if sized.stop_price is not None and sized.stop_price > 0:
                self._entry_stop_prices.setdefault(intent.intent_id, float(sized.stop_price))
                self._stop_levels.setdefault(plan.symbol, float(sized.stop_price))
            if self._mode == ExecutionMode.LIVE:
                allowed, gate_reason = validate_planned_quantity(
                    quantity=plan.quantity,
                    entry_price=sized.entry_price,
                    stop_price=sized.stop_price,
                    max_risk_per_stock=sized.max_risk_per_stock,
                )
                if not allowed:
                    self._journal.record(
                        "RISK_DENIED", intent_id=intent.intent_id, reasons=[gate_reason]
                    )
                    self._emit(RiskDenied(self._request_id, intent.intent_id, (gate_reason,)))
                    return
        if self._order_gate is not None:
            # Phase-7 unified eligibility: the verdict aggregates subsystem
            # truth (strategy/universe/market-data/risk/execution/safety).
            # A refusal (or a gate fault — fail-closed) blocks here, after
            # every existing gate and before anything is planned or sent.
            # Protective stops bypass this hook (separate path, always).
            try:
                gate_reason = self._order_gate(intent, plan)
            except Exception as exc:  # noqa: BLE001
                gate_reason = f"eligibility evaluation failed: {exc}"
            if gate_reason:
                self._journal.record(
                    "ORDER_REJECTED", intent_id=intent.intent_id, reason=gate_reason
                )
                self._emit(OrderRejected(self._request_id, client_order_id, gate_reason))
                return
        prot_plan = self._protection_plan(plan.symbol)
        expected_sl_val = self._entry_stop_prices.get(intent.intent_id) or self._stop_levels.get(
            plan.symbol
        )
        self._order_audit.record_intent_and_submission(
            client_order_id=client_order_id,
            intent_id=intent.intent_id,
            is_protective_sl=False,
            intent=StrategyIntentEvidence(
                strategy_name=intent.strategy_id,
                strategy_version=intent.strategy_version,
                symbol=plan.symbol,
                venue_symbol=plan.symbol,
                signal_timestamp=intent.timestamp,
                expected_entry_trigger=plan.stop_price,
                expected_protective_sl=(
                    float(expected_sl_val) if expected_sl_val is not None else None
                ),
                expected_order_type=plan.order_type,
                expected_quantity=float(plan.quantity),
                ref_candle_timestamp=(str(prot_plan.trading_date) if prot_plan is not None else ""),
                ref_high=(float(prot_plan.ref_high) if prot_plan is not None else None),
                ref_low=(float(prot_plan.ref_low) if prot_plan is not None else None),
            ),
            submission=OrderSubmissionEvidence(
                client_order_id=client_order_id,
                broker=self._broker.name if self._broker else "",
                symbol=plan.symbol,
                side=plan.side,
                order_type=plan.order_type,
                quantity=float(plan.quantity),
                limit_price=plan.limit_price,
                trigger_price=plan.stop_price,
                product_type=self._product or "INTRADAY",
                submitted_at=datetime.now(UTC).isoformat(),
            ),
        )
        self._journal.record(
            "ORDER_PLANNED",
            intent_id=intent.intent_id,
            client_order_id=client_order_id,
            symbol=plan.symbol,
            side=plan.side,
            quantity=float(plan.quantity),
            order_type=plan.order_type,
            trigger_price=plan.stop_price,
            limit_price=plan.limit_price,
            expected_sl=expected_sl_val,
            ref_high=(float(prot_plan.ref_high) if prot_plan is not None else None),
            ref_low=(float(prot_plan.ref_low) if prot_plan is not None else None),
            product=self._product or "INTRADAY",
            broker=self._broker.name if self._broker else "",
            environment=self._mode.value.lower(),
        )
        self._emit(OrderPlanned(self._request_id, intent.intent_id, client_order_id))
        tracked = self._engine.create(order)
        tracked = self._engine.transition(
            tracked.client_order_id, OrderState.VALIDATED, reason="risk approved"
        )
        # Final atomic gate: re-read arming under the dispatch lock
        # immediately before the broker call. A STOP/disarm that landed
        # during planning/gate evaluation aborts here — the order object is
        # dropped before any broker handle is touched (no cleanup needed:
        # the tracked order never left VALIDATED).
        with self._dispatch_lock:
            if self._mode == ExecutionMode.LIVE and self._armed != LiveArm.ARMED:
                self._journal.record(
                    "ORDER_BLOCKED_UNARMED",
                    intent_id=intent.intent_id,
                    reason="live not armed (disarm won the race)",
                )
                return
            # Durability gate: ORDER_PLANNED (+ risk records) fsynced NOW,
            # before the broker ever sees this intent (group commit).
            self._sync_journal_durable()
            try:
                broker_id = self._broker.place_order(plan, tracked.client_order_id)
            except Exception as exc:
                # Transport uncertainty (sent-but-unconfirmed) must NEVER be
                # recorded as a rejection: the order becomes UNKNOWN and exits
                # only via broker reconciliation. Deterministic refusals stay
                # REJECTED with the venue's own reason.
                kind, safe_reason = classify_exception(exc)
                if (
                    kind in ("TIMEOUT", "NETWORK", "RATE_LIMITED")
                    or getattr(exc, "code", "")
                    in ("NETWORK_ERROR", "NETWORK", "TIMEOUT", "DISCONNECTED")
                    or isinstance(exc, (TimeoutError, ConnectionError, OSError))
                    or any(
                        k in str(exc).lower()
                        for k in ("timeout", "timed out", "unreachable", "network")
                    )
                ):
                    self._engine.transition(
                        tracked.client_order_id, OrderState.UNKNOWN, reason=safe_reason
                    )
                    self._uncertain_orders[client_order_id] = {
                        "client_order_id": client_order_id,
                        "symbol": plan.symbol,
                        "side": plan.side,
                        "quantity": f"{plan.quantity:g}",
                        "reason": safe_reason,
                        "message": f"ऑर्डर की पुष्टि बाकी — {safe_reason}",
                    }
                    self._journal.record(
                        "ORDER_UNKNOWN", client_order_id=client_order_id, reason=safe_reason
                    )
                    return
                self._engine.transition(
                    tracked.client_order_id, OrderState.REJECTED, reason=safe_reason
                )
                self._journal.record(
                    "ORDER_REJECTED", client_order_id=client_order_id, reason=safe_reason
                )
                self._emit(OrderRejected(self._request_id, client_order_id, safe_reason))
                return
        if not str(broker_id or "").strip():
            reason_msg = "broker returned empty broker_order_id"
            self._engine.transition(tracked.client_order_id, OrderState.UNKNOWN, reason=reason_msg)
            self._uncertain_orders[client_order_id] = {
                "client_order_id": client_order_id,
                "symbol": plan.symbol,
                "side": plan.side,
                "quantity": f"{plan.quantity:g}",
                "reason": reason_msg,
                "message": f"ऑर्डर की पुष्टि बाकी — {client_order_id}: {reason_msg}",
            }
            self._journal.record(
                "ORDER_UNKNOWN", client_order_id=client_order_id, reason=reason_msg
            )
            self._persist_checkpoint_now()
            return
        self._broker_calls += 1
        tracked = self._engine.transition(
            tracked.client_order_id,
            OrderState.SUBMITTED,
            reason="sent to broker",
            broker_order_id=str(broker_id),
        )
        if client_order_id.startswith("sl:"):
            self._record_sl_link(
                client_order_id,
                symbol=self._canonical_symbol(plan.symbol),
                broker_order_id=str(broker_id),
                status="SUBMITTED",
                quantity=float(plan.quantity),
                stop_price=getattr(plan, "stop_price", None),
                session_date=tracked.session_date,
            )
        self._order_audit.record_broker_confirmation(
            client_order_id,
            broker_order_id=str(broker_id),
            broker_status="SUBMITTED",
            confirmation_source="broker_response",
        )
        self._journal.record(
            "ORDER_SUBMITTED",
            client_order_id=client_order_id,
            broker_order_id=broker_id,
            symbol=plan.symbol,
            side=plan.side,
            quantity=float(plan.quantity),
            order_type=plan.order_type,
            trigger_price=plan.stop_price,
            limit_price=plan.limit_price,
            verification_state=VerificationState.PENDING_CONFIRMATION.value,
            broker=self._broker.name,
            environment=self._mode.value.lower(),
        )
        self._emit(OrderSubmitted(self._request_id, client_order_id))
        self._orders_today += 1
        self._last_order_epoch = now_epoch
        self._persist_checkpoint_now()

    def _apply_fill(self, tracked: BrokerOrder, fill: Fill, *, fill_id: str = "") -> None:
        # Venue retransmissions must never double a position. Two guards:
        # (1) the delta's implied cumulative can never exceed the order's
        # own quantity — a frame that claims more than the order could hold
        # is a replay of a stale delta (retransmissions re-compute against
        # a venue PRE-state the engine has already advanced past), and
        # (2) exact-message identity keyed with the order's pre-fill
        # cumulative + broker fill id: two genuine same-size partial prints
        # carry different cumulatives, while retransmitted trade ids fold once.
        dedup_fill_id = str(fill_id or getattr(fill, "fill_id", "") or "").strip()
        if dedup_fill_id and (
            dedup_fill_id in self._recorded_fill_ids
            or dedup_fill_id in self._ledger.export_seen_fill_ids()
        ):
            self._journal.record(
                "FILL_DUPLICATE_IGNORED",
                client_order_id=fill.client_order_id,
                fill_id=dedup_fill_id,
            )
            return
        order_quantity = float(tracked.quantity or 0.0)
        implied_total = float(tracked.filled_qty or 0.0) + float(fill.fill_qty)
        if fill.fill_qty < 0.0 or (order_quantity > 0.0 and implied_total > order_quantity + 1e-9):
            self._journal.record(
                "FILL_DUPLICATE_IGNORED",
                client_order_id=fill.client_order_id,
                reason="stale retransmission: implied total exceeds the order quantity",
            )
            return
        fill_key = (
            fill.client_order_id,
            float(tracked.filled_qty or 0.0),
            float(fill.fill_qty),
            float(fill.fill_price),
            str(fill.timestamp),
        )
        if fill_key in self._seen_fills:
            self._journal.record("FILL_DUPLICATE_IGNORED", client_order_id=fill.client_order_id)
            return
        self._seen_fills.add(fill_key)
        updated = self._engine.apply_fill(tracked, fill)
        if updated.filled_qty >= updated.quantity:
            updated = self._engine.transition(
                updated.client_order_id, OrderState.FILLED, reason="fill"
            )
        elif fill.partial:
            updated = self._engine.transition(
                updated.client_order_id, OrderState.PARTIALLY_FILLED, reason="partial"
            )
        else:
            updated = self._engine.transition(
                updated.client_order_id, OrderState.FILLED, reason="fill"
            )
        canonical_symbol = self._canonical_symbol(
            tracked.symbol or str(getattr(fill, "symbol", "") or "")
        )
        normalized_fill = _normalize_fill_symbol(fill, canonical_symbol)
        position = self._ledger.apply_fill(normalized_fill, fill_id=dedup_fill_id)
        self._slm_pending_symbols.discard(canonical_symbol)
        if dedup_fill_id:
            self._recorded_fill_ids.add(dedup_fill_id)
        if tracked.intent_id.startswith("sl:"):
            open_strats = self._open_strategies_on_symbol(canonical_symbol)
            if len(open_strats) == 1:
                self._update_strategy_ledger(
                    canonical_symbol, open_strats[0], fill.side, fill.fill_qty, fill.fill_price
                )
            elif len(open_strats) >= 2:
                self._pending_strategy_attributions[canonical_symbol] = {
                    "symbol": canonical_symbol,
                    "open_strategies": open_strats,
                    "account_qty": str(position.quantity),
                    "unattributed_exit_qty": str(fill.fill_qty),
                    "message": (
                        f"{canonical_symbol}: SL fill ({fill.fill_qty:g}) का रणनीति विभाजन "
                        f"अस्पष्ट ({', '.join(open_strats)}) — खाते की मात्रा {position.quantity:g}"
                    ),
                }
            self._record_sl_link(
                tracked.client_order_id,
                symbol=canonical_symbol,
                broker_order_id=fill.broker_order_id or updated.broker_order_id,
                status=updated.state.value,
                filled_qty=updated.filled_qty,
                session_date=updated.session_date,
            )
        else:
            strat_id = self._strategy_of_intent(tracked.intent_id)
            if strat_id:
                self._update_strategy_ledger(
                    canonical_symbol, strat_id, fill.side, fill.fill_qty, fill.fill_price
                )
        self._uncertain_orders.pop(tracked.client_order_id, None)
        # The tracker record needs the strategy's OWN stop as soon as the
        # entry exists: a later SL placement failure must surface as
        # PROTECTION_FAILED / SL_ATTENTION in the safety snapshot (never a
        # forever-CLEAN summary while a naked position sits at the venue).
        entry_stop = self._entry_stop_prices.get(tracked.intent_id)
        if entry_stop is None or entry_stop <= 0:
            entry_stop = getattr(self._sized_risk.get(tracked.intent_id), "stop_price", None)
        if entry_stop is None or entry_stop <= 0:
            entry_stop = self._resolve_stop_level(canonical_symbol)
        if entry_stop is not None and entry_stop > 0:
            self._stop_levels.setdefault(canonical_symbol, float(entry_stop))
        if tracked.intent_id.startswith("sl:"):
            # Protective-stop fills belong to the entry's record, not a new one.
            entry_intent = self._entry_intents.get(canonical_symbol, "")
            if entry_intent:
                self._sl_tracker.confirm_sl(entry_intent, str(fill.broker_order_id or "triggered"))
        else:
            self._entry_intents[canonical_symbol] = tracked.intent_id
            self._sl_tracker.on_fill(
                intent_id=tracked.intent_id,
                symbol=canonical_symbol,
                side=tracked.side,
                fill_price=fill.fill_price,
                stop_price=entry_stop if entry_stop and entry_stop > 0 else None,
            )
        qty, side, entry = self._ledger.strategy_state_for(canonical_symbol)
        if side is None:
            # Flat is global truth (covers protective-stop exits, whose
            # synthetic intent maps to no strategy instance).
            for context in self._contexts.values():
                context.state = StrategyState()
        else:
            for context in self._contexts.values():
                if context.strategy_id == self._strategy_of_intent(updated.intent_id):
                    # Live has no bar index; the ledger quantity/side/avg drive state.
                    context.state = StrategyState.open(side, entry or 0.0, 0)
        self._working_memory.position_qty = qty
        self._order_audit.record_execution(
            fill.client_order_id,
            trade_id=dedup_fill_id or str(fill.timestamp),
            execution_price=float(fill.fill_price),
            fill_qty=float(fill.fill_qty),
            execution_timestamp=str(fill.timestamp),
            side=str(fill.side),
        )
        self._journal.record(
            "FILL",
            client_order_id=fill.client_order_id,
            broker_order_id=fill.broker_order_id,
            fill_id=dedup_fill_id,
            intent_id=tracked.intent_id,
            symbol=canonical_symbol,
            fill_qty=fill.fill_qty,
            fill_price=fill.fill_price,
            partial=fill.partial,
            broker=self._broker.name if self._broker else "",
            environment=self._mode.value.lower(),
        )
        self._journal.record("POSITION_UPDATED", symbol=canonical_symbol, quantity=qty)
        self._emit(
            OrderFill(
                self._request_id, fill.client_order_id, fill.fill_qty, fill.fill_price, fill.partial
            )
        )
        self._emit(PositionUpdated(self._request_id, canonical_symbol, qty))
        _ = position
        self._persist_checkpoint_now()
        if tracked.intent_id.startswith("sl:") or self._in_readonly_reconcile:
            return  # SL / read-only reconciliation never emits side-effect orders inline
        if side is None:
            self._clear_stop_protection(canonical_symbol, "position flat")
        else:
            self._place_protective_stop(canonical_symbol)

    def _known_symbols(self) -> tuple[str, ...]:
        """Session's canonical symbols across subscriptions, stops, positions, and orders."""
        candidates: list[str] = list(self._subscribed_symbols)
        candidates.extend(self._stop_levels.keys())
        candidates.extend(self._stop_protection.keys())
        candidates.extend(p.symbol for p in self._ledger.all_positions())
        candidates.extend(o.symbol for o in self._engine._orders.values())
        return tuple(dict.fromkeys(s for s in candidates if s))

    def _canonical_symbol(self, symbol: str) -> str:
        """Map venue symbol (e.g. ``NSE:IFCI-EQ``) to this session's canonical symbol."""
        sym = str(symbol or "").strip()
        if not sym:
            return sym
        known = self._known_symbols()
        if sym in known:
            return sym
        for candidate in known:
            if _symbols_equivalent(candidate, sym):
                return candidate
        return sym

    def _resolve_stop_level(self, symbol: str) -> float | None:
        """Resolve strategy stop price for ``symbol`` across exact or equivalent keys."""
        canonical = self._canonical_symbol(symbol)
        direct = self._stop_levels.get(canonical)
        if direct is not None and direct > 0:
            return float(direct)
        for key, value in self._stop_levels.items():
            if _symbols_equivalent(key, symbol) and value is not None and value > 0:
                return float(value)
        entry_intent = self._entry_intents.get(canonical, "")
        if entry_intent:
            val = self._entry_stop_prices.get(entry_intent)
            if val is not None and val > 0:
                return float(val)
        return None

    def _sl_order_open(self, client_order_id: str) -> bool:
        """True while the tracked SL order is live (or externally seeded without engine row)."""
        if not client_order_id:
            return False
        tracked = self._engine.get(client_order_id)
        if tracked is None:
            return True
        return tracked.state not in TERMINAL_STATES

    @staticmethod
    def _order_remaining_qty(raw_o: dict[str, Any]) -> float:
        """Compute confirmed remaining working quantity (never exceeds qty - filled)."""
        try:
            qty = float(raw_o.get("quantity", raw_o.get("qty", 0.0)) or 0.0)
        except (TypeError, ValueError):
            qty = 0.0
        try:
            filled = float(raw_o.get("filled_qty", raw_o.get("filledQty", 0.0)) or 0.0)
        except (TypeError, ValueError):
            filled = 0.0
        if filled < 0.0:
            filled = 0.0
        rem_present = raw_o.get("remaining_qty", raw_o.get("remainingQuantity"))
        if rem_present is not None:
            try:
                rem = float(rem_present)
            except (TypeError, ValueError):
                return 0.0
            if rem <= 0.0:
                return 0.0
            if qty > 0.0:
                return max(0.0, min(rem, qty - filled))
            return max(0.0, rem)
        return max(0.0, qty - filled)

    @classmethod
    def _broker_working_sl_check(
        cls,
        symbol: str,
        pos_qty: float,
        orders_raw: list[dict[str, Any]],
        existing: dict[str, Any] | None,
        *,
        expected_stop: float | None = None,
    ) -> tuple[dict[str, Any] | None, float, str]:
        """Validate ALL broker working protective stop candidates strictly.

        Order ID matching alone NEVER establishes protection: every candidate
        must prove an explicitly working status, exact equivalent symbol,
        protective stop order type, risk-reducing side, valid positive trigger
        matching ``expected_stop`` (when known), and positive remaining qty.
        Returns ``(primary_row, total_remaining_qty, failure_reason)``.
        """
        required_side = "SELL" if pos_qty > 0 else "BUY"
        existing_cid = str((existing or {}).get("client_order_id") or "")
        existing_bid = str((existing or {}).get("broker_order_id") or "")
        matched_rows: list[tuple[dict[str, Any], float]] = []
        primary_row: dict[str, Any] | None = None
        last_reject_reason = ""
        for raw_o in orders_raw:
            cid = str(raw_o.get("client_order_id", "") or "")
            bid = str(raw_o.get("broker_order_id", "") or "")
            id_match = bool(
                (existing_cid and cid == existing_cid) or (existing_bid and bid == existing_bid)
            )
            status = str(raw_o.get("status", "") or "").strip().upper()
            if status not in _BROKER_WORKING_STATUSES:
                if id_match:
                    last_reject_reason = f"broker SL status not working ({status or 'missing'})"
                continue
            raw_sym = str(raw_o.get("symbol", "") or "").strip()
            if not raw_sym or not _symbols_equivalent(raw_sym, symbol):
                if id_match:
                    last_reject_reason = f"broker SL symbol mismatch ({raw_sym or 'missing'})"
                continue
            otype_raw = str(raw_o.get("order_type", raw_o.get("type", "")) or "").strip().upper()
            if otype_raw not in _STOP_ORDER_TYPES:
                if id_match:
                    last_reject_reason = (
                        f"broker order type not protective stop ({otype_raw or 'missing'})"
                    )
                continue
            oside_raw = str(raw_o.get("side", "") or "").strip().upper()
            oside = {"1": "BUY", "-1": "SELL"}.get(oside_raw, oside_raw)
            if oside != required_side:
                if id_match:
                    last_reject_reason = (
                        f"broker SL side mismatch ({oside or 'missing'} != {required_side})"
                    )
                continue
            rem_qty = cls._order_remaining_qty(raw_o)
            if rem_qty <= 1e-6:
                if id_match:
                    last_reject_reason = "broker SL has zero remaining working quantity"
                continue
            if "trigger_price" not in raw_o and "stopPrice" not in raw_o:
                if id_match:
                    last_reject_reason = "broker SL missing trigger price"
                continue
            try:
                otrig = float(raw_o.get("trigger_price", raw_o.get("stopPrice", 0.0)) or 0.0)
            except (TypeError, ValueError):
                otrig = 0.0
            if otrig <= 0.0:
                if id_match:
                    last_reject_reason = f"broker SL invalid trigger price ({otrig})"
                continue
            if (
                expected_stop is not None
                and expected_stop > 0.0
                and abs(otrig - expected_stop) > 1e-4
            ):
                if id_match:
                    last_reject_reason = (
                        f"broker SL trigger mismatch ({otrig:.4f} != {expected_stop:.4f})"
                    )
                continue
            matched_rows.append((raw_o, rem_qty))
            if id_match or primary_row is None:
                primary_row = raw_o
        total_qty = sum(q for _, q in matched_rows)
        if primary_row is None:
            return None, 0.0, last_reject_reason or "working SL missing from broker order book"
        return primary_row, total_qty, ""

    @classmethod
    def _broker_working_sl(
        cls,
        symbol: str,
        pos_qty: float,
        orders_raw: list[dict[str, Any]],
        existing: dict[str, Any] | None,
        *,
        expected_stop: float | None = None,
    ) -> dict[str, Any] | None:
        """Return matching working SL row ONLY when it fully covers ``pos_qty``."""
        row, covered_qty, _reason = cls._broker_working_sl_check(
            symbol, pos_qty, orders_raw, existing, expected_stop=expected_stop
        )
        if row is not None and covered_qty >= abs(pos_qty) - 1e-6:
            return row
        return None

    def _place_protective_stop(self, symbol: str) -> None:
        """(Re)arm the protective stop for the ACTUAL open position.

        Sized strictly on confirmed filled quantity at the strategy's own
        stop price (recorded at signal time, never invented). A stop that
        cannot be placed, or that the venue rejects, marks the symbol as
        needing immediate attention — protection is never claimed
        silently. Never raises.
        """
        assert self._broker is not None
        symbol = self._canonical_symbol(symbol)
        position = self._ledger.position(symbol)
        if position.flat:
            return
        required_qty = abs(position.quantity)
        # Validate stop reference integrity: sizing and protection placement
        # must share the exact same setup reference. A stale/mismatched plan
        # must NEVER silently widen an entry's intended stop loss.
        today = self._active_trading_date or ist_session_date()
        entry_intent = self._entry_intents.get(symbol, "")
        entry_stop = self._entry_stop_prices.get(entry_intent) if entry_intent else None
        if entry_stop is None or entry_stop <= 0:
            entry_stop = self._resolve_stop_level(symbol)
        plan = self._protection_plan(symbol)
        plan_valid_today = (
            plan is not None
            and plan.valid
            and plan.trading_date == today
            and _symbols_equivalent(plan.symbol, symbol)
            and position.quantity < 0
        )
        if entry_stop is not None and entry_stop > 0:
            stop: float | None = float(entry_stop)
            if plan_valid_today and plan is not None and plan.protective_trigger > stop + 1e-6:
                self._journal.record(
                    "SL_PLAN_STOP_MISMATCH",
                    symbol=symbol,
                    trading_date=today,
                    entry_stop=stop,
                    plan_stop=float(plan.protective_trigger),
                    plan_date=plan.trading_date,
                    action="kept tighter entry_stop_prices reference",
                )
        elif plan_valid_today and plan is not None:
            stop = float(plan.protective_trigger)
        else:
            stop = None
        if stop is None or stop <= 0:
            self._journal.record("SL_SKIPPED", symbol=symbol, reason="no strategy stop known")
            if self._mode == ExecutionMode.LIVE:
                self._stop_protection[symbol] = {
                    "stop_price": None,
                    "quantity": required_qty,
                    "state": "FAILED",
                    "client_order_id": None,
                    "broker_order_id": None,
                }
                self._sl_attention.add(symbol)
                entry_intent = self._entry_intents.get(symbol, "")
                if entry_intent:
                    with suppress(Exception):
                        self._sl_tracker.mark_missing_stop_attention(
                            entry_intent, reason="no strategy stop known"
                        )
                self._journal.record(
                    "UNPROTECTED_LIVE_POSITION",
                    symbol=symbol,
                    quantity=required_qty,
                    reason="no strategy stop known",
                )
            return
        existing = self._stop_protection.get(symbol)
        covered = self._working_protection_qty(symbol)
        # Working protection already in flight:
        if (
            existing is not None
            and existing.get("state") in ("SENT", "ACKNOWLEDGED", "WORKING", "UNKNOWN")
            and self._sl_order_open(str(existing.get("client_order_id", "")))
        ):
            if existing.get("state") == "UNKNOWN":
                return  # never touch an order whose state is unproven
            if covered == required_qty:
                return  # exactly covered
            # Coverage mismatch (partial fill grew OR manual reduction shrank
            # the position): prefer a broker-native MODIFY of the working stop
            # (no cancel window, no second order). Only a bounded number of
            # attempts; then the confirmed cancel+replace path below.
            if self._try_modify_protection(symbol, required_qty, stop):
                return
        # Price already beyond the stop with NO working protection: a stop
        # order at this trigger would be invalid at the venue. Emergency exit
        # (existing risk-reducing machinery) instead of a blind invalid SL.
        if (
            self._mode == ExecutionMode.LIVE
            and covered == 0
            and not self._protection_state_uncertain(symbol)
        ):
            last_px = self._last_tick_price.get(symbol)
            if last_px is not None and (
                (position.quantity < 0 and float(last_px) > stop)
                or (position.quantity > 0 and float(last_px) < stop)
            ):
                self._set_protection_state(symbol, ProtectionState.EMERGENCY_EXIT_PENDING)
                self._journal.record(
                    "EMERGENCY_PROTECTION_EXIT",
                    symbol=symbol,
                    last_price=float(last_px),
                    stop=stop,
                    reason="price beyond stop with no working protection",
                )
                self._eod_place_exit(symbol, "emergency_protection")
                return
        # A replacement is only placed after the old stop's cancellation is
        # CONFIRMED. An unconfirmed cancel would leave the venue working the
        # old stop while a new one goes on top — the position hedged twice —
        # so the engine waits for broker evidence instead of assuming the old
        # order is gone.
        if (
            existing is not None
            and existing.get("state")
            in ("SENT", "ACKNOWLEDGED", "WORKING", "UNKNOWN", "CANCEL_UNCONFIRMED")
            and not self._cancel_stop_protection(symbol, "resize")
        ):
            return
        side = "SELL" if position.quantity > 0 else "BUY"
        day = self._active_trading_date or ist_session_date()
        day_compact = _compact_session_date(day)
        self._sl_seq = max(self._sl_seq, self._max_sl_seq_for_day(day)) + 1
        intent_id = f"sl:{symbol}:{day_compact}:{self._sl_seq}"
        client_order_id = f"{intent_id}:o1"
        while (
            self._engine.get(client_order_id) is not None
            or self._engine.by_intent(intent_id) is not None
        ):
            self._sl_seq += 1
            intent_id = f"sl:{symbol}:{day_compact}:{self._sl_seq}"
            client_order_id = f"{intent_id}:o1"
        # Protective stop tick alignment: round toward the market (floor for
        # SHORT BUY-stop, ceil for LONG SELL-stop) so alignment is always at
        # least as protective, and journal explicitly — never silent.
        tick = self._tick_size(symbol)
        if tick is not None and not self._price_on_tick(stop, tick):
            rounded = ceil(stop / tick) * tick if side == "SELL" else floor(stop / tick) * tick
            aligned = round(rounded, 10)
            self._journal.record(
                "SL_TICK_ALIGNED",
                symbol=symbol,
                original=stop,
                aligned=aligned,
                tick=tick,
            )
            stop = aligned
        plan = OrderPlan(
            intent_id=intent_id,
            symbol=symbol,
            side=side,
            quantity=required_qty,
            order_type="STOP_MARKET",
            stop_price=stop,
        )
        order = BrokerOrder(
            client_order_id=client_order_id,
            intent_id=intent_id,
            symbol=symbol,
            side=side,
            quantity=required_qty,
            session_date=ist_session_date(),
            order_type="STOP_MARKET",
            stop_price=stop,
        )
        try:
            self._engine.create(order)
            self._engine.transition(client_order_id, OrderState.VALIDATED, reason="protective stop")
        except Exception as exc:
            self._fail_stop_protection(symbol, stop, required_qty, client_order_id, str(exc))
            return
        self._set_protection_state(symbol, ProtectionState.SL_SUBMITTING)
        self._sync_journal_durable()
        try:
            broker_id = self._broker.place_order(plan, client_order_id)
        except Exception as exc:
            _, safe_reason = classify_exception(exc)
            if _is_uncertainty_error(exc):
                with suppress(Exception):
                    self._engine.transition(client_order_id, OrderState.UNKNOWN, reason=safe_reason)
                self._unknown_stop_protection(
                    symbol, stop, required_qty, client_order_id, safe_reason
                )
                return
            with suppress(Exception):
                self._engine.transition(client_order_id, OrderState.REJECTED, reason=safe_reason)
            self._fail_stop_protection(symbol, stop, required_qty, client_order_id, safe_reason)
            return
        if not broker_id:
            with suppress(Exception):
                self._engine.transition(
                    client_order_id, OrderState.UNKNOWN, reason="no broker order id for SL"
                )
            self._unknown_stop_protection(
                symbol, stop, required_qty, client_order_id, "no broker order id for SL"
            )
            return
        self._engine.transition(
            client_order_id,
            OrderState.SUBMITTED,
            reason="stop sent",
            broker_order_id=str(broker_id),
        )
        self._set_protection_state(symbol, ProtectionState.SL_CONFIRMATION_PENDING)
        self._stop_protection[symbol] = {
            "stop_price": stop,
            "quantity": required_qty,
            "state": "SENT",
            "client_order_id": client_order_id,
            "broker_order_id": broker_id,
        }
        self._record_sl_link(
            client_order_id,
            symbol=symbol,
            broker_order_id=broker_id,
            status="SENT",
            stop_price=stop,
            quantity=required_qty,
            session_date=ist_session_date(),
        )
        # Do NOT call _sl_tracker.confirm_sl() here: SL_SENT only proves the
        # request returned an id, never active broker-confirmed protection.
        # Promotion to PROTECTED happens exclusively on broker ACK or REST
        # orderbook verification of a working protective order.
        self._order_audit.record_intent_and_submission(
            client_order_id=client_order_id,
            intent_id=intent_id,
            is_protective_sl=True,
            intent=StrategyIntentEvidence(
                strategy_name="protective_stop",
                strategy_version="1",
                symbol=symbol,
                venue_symbol=symbol,
                signal_timestamp=datetime.now(UTC).isoformat(),
                expected_entry_trigger=None,
                expected_protective_sl=stop,
                expected_order_type="STOP_MARKET",
                expected_quantity=required_qty,
                ref_candle_timestamp=(
                    str(plan_ref.trading_date)
                    if (plan_ref := self._protection_plan(symbol)) is not None
                    else ""
                ),
                ref_high=(float(plan_ref.ref_high) if plan_ref is not None else stop),
                ref_low=(float(plan_ref.ref_low) if plan_ref is not None else None),
            ),
            submission=OrderSubmissionEvidence(
                client_order_id=client_order_id,
                broker=self._broker.name if self._broker else "",
                symbol=symbol,
                side=side,
                order_type="STOP_MARKET",
                quantity=required_qty,
                limit_price=None,
                trigger_price=stop,
                product_type=self._product or "INTRADAY",
                submitted_at=datetime.now(UTC).isoformat(),
            ),
        )
        self._order_audit.record_broker_confirmation(
            client_order_id,
            broker_order_id=str(broker_id),
            broker_status="SUBMITTED",
            confirmation_source="broker_response",
        )
        self._journal.record(
            "SL_SENT",
            symbol=symbol,
            client_order_id=client_order_id,
            broker_order_id=broker_id,
            side=side,
            quantity=required_qty,
            order_type="STOP_MARKET",
            stop_price=stop,
            trigger_price=stop,
            verification_state=VerificationState.PENDING_CONFIRMATION.value,
            confirmed=False,
        )
        self._persist_checkpoint_now()

    def _confirmed_working_protection_qty(self, symbol: str) -> float:
        """Quantity covered strictly by broker-confirmed working/partial SL orders."""
        record = self._stop_protection.get(symbol) or {}
        state = str(record.get("state") or "").upper()
        if state in ("ACKNOWLEDGED", "WORKING", "PARTIALLY_PROTECTED"):
            try:
                return max(0.0, float(record.get("quantity") or 0.0))
            except (TypeError, ValueError):
                return 0.0
        return 0.0

    def _working_protection_qty(self, symbol: str) -> float:
        """Working protective quantity, mirroring broker-confirmed state.

        For a SENT/ACKNOWLEDGED/WORKING record the record's quantity is the
        local mirror of the broker order (updated on confirmed modifies); a
        still-live engine order covers its requested quantity otherwise.
        """
        record = self._stop_protection.get(symbol) or {}
        state = str(record.get("state") or "").upper()
        if state in ("SENT", "ACKNOWLEDGED", "WORKING"):
            try:
                return max(0.0, float(record.get("quantity") or 0.0))
            except (TypeError, ValueError):
                return 0.0
        cid = str(record.get("client_order_id") or "")
        if cid:
            tracked = self._engine.get(cid)
            if tracked is not None and tracked.state not in TERMINAL_STATES:
                return float(tracked.quantity)
        return 0.0

    def _try_modify_protection(self, symbol: str, target_qty: float, stop: float) -> bool:
        """Broker-native resize of the working protective stop (no gap).

        Returns True when handled (modified OR modify-unconfirmed): the caller
        must NOT stack another order while a modification may be in flight.
        Returns False only when modification is unavailable or attempts are
        exhausted, letting the tested confirmed cancel+replace path proceed.
        """
        record = self._stop_protection.get(symbol)
        if record is None:
            return False
        broker_id = str(record.get("broker_order_id") or "")
        modify = getattr(self._broker, "modify_order", None)
        if not broker_id or not callable(modify):
            return False
        if str(record.get("state") or "").upper() not in ("ACKNOWLEDGED", "WORKING"):
            return False  # only a venue-live acknowledged stop can be modified
        attempts = int(record.get("modify_attempts") or 0)
        if attempts >= 3:
            self._journal.record("SL_MODIFY_EXHAUSTED", symbol=symbol, attempts=attempts)
            return False
        record["modify_attempts"] = attempts + 1
        ok = False
        try:
            ok = bool(modify(broker_id, float(target_qty), None))
        except Exception as exc:  # noqa: BLE001 - unconfirmed, never assumed
            self._journal.record("SL_MODIFY_ERROR", symbol=symbol, reason=str(exc))
        if ok:
            record["quantity"] = float(target_qty)
            record["modify_attempts"] = 0
            self._set_protection_state(
                symbol,
                ProtectionState.PROTECTED
                if target_qty >= abs(self._ledger.position(symbol).quantity)
                else ProtectionState.PARTIALLY_PROTECTED,
            )
            self._journal.record(
                "SL_MODIFIED",
                symbol=symbol,
                quantity=float(target_qty),
                stop_price=stop,
                broker_order_id=broker_id,
            )
        else:
            self._journal.record(
                "SL_MODIFY_UNCONFIRMED",
                symbol=symbol,
                attempts=attempts + 1,
                broker_order_id=broker_id,
            )
        self._persist_checkpoint_now()
        return True

    def _protection_state_uncertain(self, symbol: str) -> bool:
        """True when the venue may hold a protective order we cannot rule out.

        In that case an emergency market exit could double-close (reverse
        position), so it must wait for broker evidence instead.
        """
        record = self._stop_protection.get(symbol) or {}
        state = str(record.get("state") or "").upper()
        return state in (
            "PENDING",
            "SENT",
            "ACKNOWLEDGED",
            "WORKING",
            "UNKNOWN",
            "CANCEL_UNCONFIRMED",
            "PARTIALLY_FILLED",
            "PARTIALLY_FILLED_UNPROTECTED",
        )

    @staticmethod
    def _protection_backoff_s(record: dict[str, Any]) -> float:
        """Failure-kind-specific bounded backoff (never one policy for all).

        Metadata problems cannot heal by retrying fast; transport blips can.
        A rate-limited venue respects the governor cooldown.
        """
        kind = str(record.get("last_failure_kind") or "").lower()
        if kind == "local_id":
            return 1.0
        if kind in ("metadata", "tick", "validation"):
            return 60.0
        if kind == "margin":
            return 30.0
        if kind in ("rate_limited", "rate_limit"):
            return 15.0
        if kind == "rejected":
            return 5.0
        return 2.0

    def _retry_missing_protection(self) -> None:
        """Per-step bounded retry for unprotected LIVE exposure.

        Closes the old up-to-30s window (reconcile cadence): a FAILED or
        missing protective stop is retried with a failure-kind backoff,
        never every 100ms step (broker governor). A confirmed unprotected
        position with price already beyond the stop is retried IMMEDIATELY
        (emergency evaluation is P0, no artificial wait).
        """
        if self._mode != ExecutionMode.LIVE or self._reconciliation.blocks_live:
            return
        now_mono = time.monotonic()
        for pos in self._ledger.all_positions():
            if pos.flat:
                continue
            symbol = pos.symbol
            record = self._stop_protection.get(symbol) or {}
            state = str(record.get("state") or "").upper()
            price = self._last_tick_price.get(symbol)
            stop = record.get("stop_price")
            beyond = (
                price is not None
                and stop is not None
                and (
                    (pos.quantity < 0 and float(price) > float(stop))
                    or (pos.quantity > 0 and float(price) < float(stop))
                )
            )
            if beyond and state in ("FAILED", ""):
                self._place_protective_stop(symbol)
                continue
            # CANCEL_UNCONFIRMED is retried here (bounded 2s backoff) so an
            # unconfirmed cancel resolves quickly instead of waiting for the
            # 30s reconcile cadence; the cancel path itself never stacks a
            # second stop on an order the venue may still be working. A
            # pending MODIFY (modify_attempts > 0) is retried the same way.
            if state in ("SENT", "ACKNOWLEDGED", "WORKING", "UNKNOWN") and not int(
                record.get("modify_attempts") or 0
            ):
                continue
            if now_mono < self._protection_retry_after.get(symbol, 0.0):
                continue
            self._place_protective_stop(symbol)
            self._protection_retry_after[symbol] = now_mono + self._protection_backoff_s(record)

    @staticmethod
    def _classify_protection_failure(reason: str) -> str:
        """Map an exact failure reason to a bounded-retry policy bucket."""
        r = str(reason or "").lower()
        if "duplicate client order id" in r or "duplicate intent" in r:
            return "local_id"
        if "tick" in r or "trigger" in r or "price" in r:
            return "metadata"
        if "margin" in r or "fund" in r or "buying power" in r:
            return "margin"
        if "429" in r or "rate limit" in r or "rate_limit" in r:
            return "rate_limited"
        if "timeout" in r or "timed out" in r or "network" in r or "unreachable" in r:
            return "transport"
        return "rejected"

    def _unknown_stop_protection(
        self, symbol: str, stop: float, quantity: float, client_order_id: str, reason: str
    ) -> None:
        """Record sent-but-unconfirmed SL so neither duplicates nor false CLEAN occur."""
        self._stop_protection[symbol] = {
            "stop_price": stop,
            "quantity": quantity,
            "state": "UNKNOWN",
            "client_order_id": client_order_id,
            "broker_order_id": None,
        }
        self._sl_attention.add(symbol)
        self._set_protection_state(symbol, ProtectionState.RECONCILIATION_REQUIRED)
        entry_intent = self._entry_intents.get(symbol, "")
        if entry_intent:
            with suppress(Exception):
                self._sl_tracker.mark_sl_attention(entry_intent, reason=reason)
        self._journal.record(
            "SL_UNKNOWN", symbol=symbol, client_order_id=client_order_id, reason=reason
        )
        self._journal.record(
            "UNPROTECTED_LIVE_POSITION",
            symbol=symbol,
            quantity=quantity,
            reason=f"protective stop unconfirmed: {reason}",
        )

    def _fail_stop_protection(
        self, symbol: str, stop: float, quantity: float, client_order_id: str, reason: str
    ) -> None:
        """Record unprotected exposure: FAILED state + attention flag + backoff."""
        failure_kind = self._classify_protection_failure(reason)
        record = {
            "stop_price": stop,
            "quantity": quantity,
            "state": "FAILED",
            "client_order_id": client_order_id,
            "broker_order_id": None,
            "last_failure_kind": failure_kind,
        }
        self._stop_protection[symbol] = record
        # Arm retry backoff immediately so _retry_missing_protection() in the
        # same step() never storms a second attempt 0.2ms later.
        self._protection_retry_after[symbol] = time.monotonic() + self._protection_backoff_s(record)
        self._sl_attention.add(symbol)
        self._set_protection_state(symbol, ProtectionState.PROTECTION_FAILED)
        entry_intent = self._entry_intents.get(symbol, "")
        if entry_intent:
            with suppress(Exception):
                self._sl_tracker.mark_protection_failed(entry_intent, reason=reason)
        self._journal.record(
            "SL_FAILED", symbol=symbol, client_order_id=client_order_id, reason=reason
        )
        if self._mode == ExecutionMode.LIVE:
            self._journal.record(
                "UNPROTECTED_LIVE_POSITION",
                symbol=symbol,
                quantity=quantity,
                reason=f"protective stop failed: {reason}",
            )

    def _cancel_stop_protection(self, symbol: str, reason: str) -> bool:
        """Cancel the working protective stop. True ONLY when the venue confirmed it.

        Local state follows broker EVIDENCE, never the attempt:

        * the venue confirmed the cancel  -> the order IS cancelled;
        * the venue declined it            -> the order is still working, so it
          stays live (the old stop still protects the position);
        * the venue's answer is unknown   -> the order stays UNRESOLVED until
          a broker-state check or reconciliation proves it.

        The broker's error is never suppressed into a fake success, and the
        record never claims a cancellation that did not happen.
        """
        prot = self._stop_protection.get(symbol)
        if prot is None:
            return True
        client_id = str(prot.get("client_order_id", ""))
        broker_id = str(prot.get("broker_order_id") or "")
        cancel = getattr(self._broker, "cancel_order", None) if self._broker is not None else None
        if not callable(cancel):
            # Venue exposes no cancel surface at all: nothing can be proven,
            # so defer (retry next step) instead of claiming cancellation.
            return False
        if not broker_id:
            if client_id:
                # Sent but not yet acknowledged (no venue id locally yet):
                # the order IS working at the venue — deferring is the only
                # honest state. The per-step retry in step() re-attempts
                # once the ack lands. (Pre-fix this returned True and marked
                # CANCELLED without ever cancelling at the venue.)
                return False
            # Nothing was ever sent under this record: nothing to prove.
            self._record_stop_state(symbol, "CANCELLED")
            return True

        confirmed = False
        outcome_unknown = False
        failure = ""
        self._sync_journal_durable()
        try:
            confirmed = bool(cancel(broker_id))
        except Exception as exc:  # noqa: BLE001 - unknown outcome, never a success
            outcome_unknown = True
            failure = f"cancel outcome unknown: {exc}"

        if confirmed:
            self._mark_stop_cancelled(symbol, client_id, reason)
            return True

        # Not confirmed. Only a broker-state check may turn this into a
        # proven cancellation: the venue's own status is the evidence (its
        # order book holds the whole trading day, so a missing order proves
        # nothing), and only while no fill was reported for it.
        state = self._broker_order_state(broker_id)
        venue_status = str(state.get("status", "")).upper() if state else ""
        if venue_status == OrderState.CANCELLED.value or (
            state is not None and not venue_status and not bool(state.get("listed", True))
        ):
            # The venue says the order is cancelled: proven.
            if self._stop_order_filled(client_id):
                # It filled instead — the fill owns that state.
                self._record_stop_state(symbol, "SAFE")
            else:
                self._mark_stop_cancelled(symbol, client_id, reason)
            return True
        if venue_status == OrderState.FILLED.value:
            # It filled: the fill owns that state, not a cancellation.
            self._record_stop_state(symbol, "SAFE")
            return True
        if venue_status in (OrderState.REJECTED.value, OrderState.EXPIRED.value):
            # Finished at the venue, but not cancelled: align the local order
            # with that truth and keep the symbol flagged.
            self._mark_stop_finished(symbol, client_id, venue_status, reason)
            return True
        if venue_status == "OPEN" or (state is None and not outcome_unknown):
            # The venue refused the cancel and still works the order: the old
            # stop is still protecting the position.
            self._mark_stop_cancel_declined(
                symbol, client_id, reason, failure or "venue declined the cancel"
            )
            return False

        # Neither the cancel nor the venue's order book proved the order is
        # gone: the order's state stays unresolved until the venue says so.
        self._mark_stop_cancel_unconfirmed(
            symbol, client_id, reason, failure or "cancel outcome unknown"
        )
        return False

    def _mark_stop_cancelled(self, symbol: str, client_id: str, reason: str) -> None:
        """The venue confirmed the cancellation: align the local order state."""
        if client_id and not self._stop_order_filled(client_id):
            with suppress(Exception):
                self._engine.reconcile(
                    client_id,
                    OrderState.CANCELLED.value,
                    reason=f"venue confirmed cancel: {reason}",
                )
        if client_id:
            tracked_sl = self._engine.get(client_id)
            self._record_sl_link(
                client_id,
                symbol=symbol,
                broker_order_id=(tracked_sl.broker_order_id if tracked_sl else None),
                status="CANCELLED",
                filled_qty=(tracked_sl.filled_qty if tracked_sl else None),
                session_date=(tracked_sl.session_date if tracked_sl else None),
            )
        self._record_stop_state(symbol, "CANCELLED")
        self._journal.record(
            "SL_CANCELLED", symbol=symbol, client_order_id=client_id, reason=reason
        )
        self._persist_checkpoint_now()

    def _mark_stop_finished(
        self, symbol: str, client_id: str, venue_status: str, reason: str
    ) -> None:
        """The venue finished the order without cancelling it (rejected/expired).

        The local order state follows the venue's word; the protection is
        gone, so the symbol stays flagged.
        """
        if client_id:
            with suppress(Exception):
                self._engine.reconcile(
                    client_id,
                    venue_status,
                    reason=f"venue reported {venue_status.lower()}: {reason}",
                )
            tracked_sl = self._engine.get(client_id)
            self._record_sl_link(
                client_id,
                symbol=symbol,
                broker_order_id=(tracked_sl.broker_order_id if tracked_sl else None),
                status=venue_status,
                filled_qty=(tracked_sl.filled_qty if tracked_sl else None),
                session_date=(tracked_sl.session_date if tracked_sl else None),
            )
        self._record_stop_state(symbol, "FAILED")
        self._sl_attention.add(symbol)
        self._journal.record(
            # No "CANCEL" in the kind: the remote classifies journal kinds by
            # keyword, and this order was NOT cancelled — it was rejected or
            # expired at the venue.
            "SL_FINISHED_AT_VENUE",
            symbol=symbol,
            client_order_id=client_id,
            status=venue_status,
            reason=f"venue reported {venue_status.lower()}",
            cause=reason,
        )
        self._persist_checkpoint_now()

    def _mark_stop_cancel_declined(
        self, symbol: str, client_id: str, reason: str, detail: str
    ) -> None:
        """The venue declined the cancel: the order is still working.

        The local order state stays live (that is the venue's truth) and the
        protection keeps its working state — the old stop still protects the
        position. The symbol is flagged because that protection may no longer
        be the right size.
        """
        _ = client_id
        self._sl_attention.add(symbol)
        self._journal.record("SL_CANCEL_DECLINED", symbol=symbol, reason=detail, cause=reason)

    def _mark_stop_cancel_unconfirmed(
        self, symbol: str, client_id: str, reason: str, detail: str
    ) -> None:
        """The cancellation is NOT proven: keep the order unresolved.

        The order goes to UNKNOWN — the state the engine reserves for
        "sent-but-unconfirmed" — and leaves it only through reconciliation.
        It is never marked CANCELLED without broker evidence.
        """
        if client_id:
            with suppress(Exception):
                self._engine.transition(
                    client_id, OrderState.UNKNOWN, reason=f"cancel unconfirmed: {detail}"
                )
        self._record_stop_state(symbol, "CANCEL_UNCONFIRMED")
        self._sl_attention.add(symbol)
        self._journal.record("SL_CANCEL_UNCONFIRMED", symbol=symbol, reason=detail, cause=reason)

    def _record_stop_state(self, symbol: str, state: str) -> None:
        prot = self._stop_protection.get(symbol)
        if prot is not None:
            prot["state"] = state

    def _stop_order_filled(self, client_order_id: str) -> bool:
        """True when the engine already holds a fill for this order."""
        if not client_order_id:
            return False
        tracked = self._engine.get(client_order_id)
        return tracked is not None and float(tracked.filled_qty or 0.0) > 0.0

    def _broker_order_state(self, broker_order_id: str) -> dict[str, Any] | None:
        """Ask the venue about one order. None when the answer is unknown.

        The optional ``order_state`` surface is venue-neutral: the adapter
        normalises the venue's own view. A venue without that surface — or a
        failing read — yields None, which means UNKNOWN, never "the order is
        gone".
        """
        if self._broker is None or not broker_order_id:
            return None
        query = getattr(self._broker, "order_state", None)
        if not callable(query):
            return None
        try:
            state = query(str(broker_order_id))
        except Exception as exc:  # noqa: BLE001 - unknown, not a negative answer
            self._journal.record("SL_STATE_UNKNOWN", reason=str(exc))
            return None
        if not isinstance(state, dict):
            return None
        return state

    def _retry_flat_stop_clears(self) -> None:
        """Retry deferred SL clears for flat symbols (runs every step).

        A clear deferred because the venue cancel was unconfirmed (or the
        SL ack had not landed yet) must complete on a later step — a
        leftover working stop on a flat position could otherwise open a
        reversed position. Bounded: only symbols still carrying a
        protection record while flat (normally none).
        """
        if not self._stop_protection:
            return
        now_mono = time.monotonic()
        for symbol in list(self._stop_protection):
            # Terminal records (SL filled -> SAFE, or already CANCELLED) are
            # history, not work to redo — only deferred clears retry here.
            if str(self._stop_protection[symbol].get("state") or "").upper() in (
                "SAFE",
                "CANCELLED",
            ):
                continue
            # Bounded retry with backoff: step cadence is 100ms, but a venue
            # cancel attempt per step would storm the broker API governor.
            if now_mono < self._sl_retry_after.get(symbol, 0.0):
                continue
            with suppress(Exception):
                if self._ledger.position(symbol).flat:
                    self._clear_stop_protection(symbol, "flat retry")
            if symbol in self._stop_protection:
                self._sl_retry_after[symbol] = now_mono + 2.0

    def _clear_stop_protection(self, symbol: str, reason: str) -> None:
        """Drop protection bookkeeping once the position is flat."""
        if symbol not in self._stop_protection:
            self._set_protection_state(symbol, ProtectionState.POSITION_CLOSED)
            return
        if not self._cancel_stop_protection(symbol, reason):
            # The venue may still work this stop on a FLAT position: a
            # triggered leftover stop would open a short. Keep the record and
            # the attention flag until the cancellation is confirmed.
            self._journal.record("SL_CLEAR_DEFERRED", symbol=symbol, reason=reason)
            return
        self._stop_protection.pop(symbol, None)
        entry_intent = self._entry_intents.pop(symbol, None)
        if entry_intent:
            with suppress(Exception):
                self._sl_tracker.close_position(entry_intent)
        self._sl_attention.discard(symbol)
        self._set_protection_state(symbol, ProtectionState.POSITION_CLOSED)
        self._journal.record("SL_CLEARED", symbol=symbol, reason=reason)

    def _note_sl_event(self, client_order_id: str, kind: str, event: dict) -> None:
        """Fold venue acks/fills/rejects for protective stops (never raises).

        Only broker responses advance SL state: SENT → ACKNOWLEDGED →
        WORKING → SAFE (only once flat), PARTIALLY_FILLED, or FAILED
        (venue reject/cancel) with the symbol flagged for immediate attention.
        Late WORKING/ack events never resurrect a confirmed terminal SL.
        """
        try:
            tracked = self._engine.get(client_order_id)
            for symbol, prot in self._stop_protection.items():
                if prot.get("client_order_id") != client_order_id:
                    continue
                entry_intent = self._entry_intents.get(symbol, "")
                if kind == "ack":
                    if tracked is not None and tracked.state in TERMINAL_STATES:
                        self._journal.record(
                            "SL_STALE_ACK_IGNORED",
                            symbol=symbol,
                            client_order_id=client_order_id,
                            state=tracked.state.value,
                        )
                        return
                    broker_id = str(event.get("broker_order_id", "") or "")
                    if broker_id:
                        prot["broker_order_id"] = broker_id
                    prot["state"] = "WORKING"
                    self._sl_attention.discard(symbol)
                    self._record_sl_link(
                        client_order_id,
                        symbol=symbol,
                        broker_order_id=prot.get("broker_order_id"),
                        status="ACKNOWLEDGED",
                    )
                    if entry_intent:
                        with suppress(Exception):
                            self._sl_tracker.confirm_sl(
                                entry_intent,
                                str(prot.get("broker_order_id") or client_order_id),
                            )
                    position_qty = abs(self._ledger.position(symbol).quantity)
                    covered_qty = self._working_protection_qty(symbol)
                    self._set_protection_state(
                        symbol,
                        ProtectionState.PROTECTED
                        if covered_qty >= position_qty
                        else ProtectionState.PARTIALLY_PROTECTED,
                    )
                    audit_rec = self._order_audit.get(client_order_id)
                    self._journal.record(
                        "SL_ACKNOWLEDGED",
                        symbol=symbol,
                        client_order_id=client_order_id,
                        broker_order_id=prot.get("broker_order_id"),
                        expected_stop_price=prot.get("stop_price"),
                        accepted_trigger_price=event.get("accepted_trigger_price"),
                        accepted_order_type=event.get("accepted_order_type"),
                        confirmation_source=str(event.get("confirmation_source") or "ws_on_orders"),
                        verification_state=(
                            audit_rec.verification_state.value
                            if audit_rec is not None
                            else VerificationState.UNVERIFIED.value
                        ),
                        covered_qty=covered_qty,
                        position_qty=position_qty,
                    )
                    self._persist_checkpoint_now()
                elif kind == "fill":
                    pos = self._ledger.position(symbol)
                    if pos.flat:
                        prot["state"] = "SAFE"
                        self._sl_attention.discard(symbol)
                        self._journal.record(
                            "SL_SAFE", symbol=symbol, client_order_id=client_order_id
                        )
                    elif tracked is not None and tracked.state in (
                        OrderState.CANCELLED,
                        OrderState.EXPIRED,
                        OrderState.REJECTED,
                    ):
                        prot["state"] = "PARTIALLY_FILLED_UNPROTECTED"
                        prot["quantity"] = abs(pos.quantity)
                        self._sl_attention.add(symbol)
                        self._journal.record(
                            "UNPROTECTED_LIVE_POSITION",
                            symbol=symbol,
                            quantity=abs(pos.quantity),
                            reason=(
                                f"protective stop partially filled ({tracked.filled_qty:g}) "
                                f"before {tracked.state.value.lower()}"
                            ),
                        )
                    else:
                        prot["state"] = "PARTIALLY_FILLED"
                        prot["quantity"] = abs(pos.quantity)
                        self._journal.record(
                            "SL_PARTIAL_FILL",
                            symbol=symbol,
                            client_order_id=client_order_id,
                            remaining_position=abs(pos.quantity),
                        )
                    self._record_sl_link(
                        client_order_id,
                        symbol=symbol,
                        broker_order_id=prot.get("broker_order_id"),
                        status=tracked.state.value if tracked is not None else prot["state"],
                        filled_qty=tracked.filled_qty if tracked is not None else None,
                    )
                    self._persist_checkpoint_now()
                elif kind in ("reject", "cancel", "expired"):
                    reason_text = str(event.get("reason", kind))
                    pos = self._ledger.position(symbol)
                    if kind == "cancel" and client_order_id in self._eod_cancelling_sl:
                        self._eod_cancelling_sl.discard(client_order_id)
                        prot["state"] = "CANCELLED_FOR_EOD" if not pos.flat else "CANCELLED"
                        self._record_sl_link(
                            client_order_id,
                            symbol=symbol,
                            broker_order_id=prot.get("broker_order_id"),
                            status=tracked.state.value if tracked is not None else "CANCELLED",
                            filled_qty=tracked.filled_qty if tracked is not None else None,
                        )
                        self._journal.record(
                            "SL_CANCELLED_FOR_EOD",
                            symbol=symbol,
                            client_order_id=client_order_id,
                            quantity=abs(pos.quantity),
                            reason="intentional EOD exit sweep cancel",
                        )
                        self._persist_checkpoint_now()
                        break
                    is_partial = tracked is not None and float(tracked.filled_qty or 0.0) > 0.0
                    prot["state"] = (
                        "PARTIALLY_FILLED_UNPROTECTED"
                        if (is_partial and not pos.flat)
                        else "FAILED"
                    )
                    if not pos.flat:
                        prot["quantity"] = abs(pos.quantity)
                        self._sl_attention.add(symbol)
                    if entry_intent:
                        with suppress(Exception):
                            self._sl_tracker.mark_protection_failed(
                                entry_intent, reason=reason_text
                            )
                    self._record_sl_link(
                        client_order_id,
                        symbol=symbol,
                        broker_order_id=prot.get("broker_order_id"),
                        status=tracked.state.value if tracked is not None else kind.upper(),
                        filled_qty=tracked.filled_qty if tracked is not None else None,
                    )
                    self._journal.record(
                        "SL_FAILED",
                        symbol=symbol,
                        client_order_id=client_order_id,
                        reason=reason_text,
                    )
                    if self._mode == ExecutionMode.LIVE and not pos.flat:
                        self._journal.record(
                            "UNPROTECTED_LIVE_POSITION",
                            symbol=symbol,
                            quantity=abs(pos.quantity),
                            reason=f"protective stop {kind}: {reason_text}",
                        )
                    self._persist_checkpoint_now()
                break
        except Exception:
            return

    def _sync_journal_durable(self) -> None:
        """Group-commit sync point: durable journal records (incl. the
        pending order intent) hit disk BEFORE any broker mutation.
        Duck-typed so memory/fake journals without the method are fine."""
        sync = getattr(self._journal, "sync_durable", None)
        if callable(sync):
            with suppress(Exception):
                sync()

    def _persist_checkpoint_now(self) -> None:
        """Persist current checkpoint immediately if a durable writer is attached."""
        saver = getattr(self, "_checkpoint_saver", None)
        if not callable(saver):
            return
        try:
            saver(self.checkpoint())
        except Exception as exc:  # noqa: BLE001 - persistence failure must not crash fills
            self._journal.record("CHECKPOINT_PERSIST_FAILED", reason=str(exc))

    def _record_sl_link(
        self,
        client_order_id: str,
        *,
        symbol: str,
        broker_order_id: str | None = None,
        status: str = "",
        stop_price: float | None = None,
        quantity: float | None = None,
        filled_qty: float | None = None,
        session_date: str | None = None,
    ) -> None:
        """Maintain permanent local SL <-> FYERS order mapping across restarts/days."""
        cid = str(client_order_id or "").strip()
        if not cid:
            return
        prev = self._sl_links.get(cid, {})
        bid = str(broker_order_id or prev.get("broker_order_id") or "").strip()
        merged_stop = float(stop_price) if stop_price is not None else prev.get("stop_price")
        merged_qty = float(quantity) if quantity is not None else prev.get("quantity")
        merged_filled = (
            float(filled_qty) if filled_qty is not None else float(prev.get("filled_qty") or 0.0)
        )
        self._sl_links[cid] = {
            "client_order_id": cid,
            "broker_order_id": bid,
            "symbol": self._canonical_symbol(symbol or str(prev.get("symbol") or "")),
            "status": str(status or prev.get("status") or ""),
            "stop_price": merged_stop,
            "quantity": merged_qty,
            "filled_qty": merged_filled,
            "session_date": str(session_date or prev.get("session_date") or ist_session_date()),
        }

    def _open_strategies_on_symbol(self, symbol: str) -> list[str]:
        sym_book = self._strategy_positions.get(symbol, {})
        return sorted(
            sid for sid, st in sym_book.items() if abs(float(st.get("quantity", 0.0))) > 1e-9
        )

    def _update_strategy_ledger(
        self, symbol: str, strategy_id: str, side: str, qty: float, price: float
    ) -> None:
        """Update per-strategy position and realized P&L when fill owner is known."""
        if not symbol or not strategy_id or qty <= 0.0:
            return
        sym_book = self._strategy_positions.setdefault(symbol, {})
        st = sym_book.setdefault(
            strategy_id, {"quantity": 0.0, "avg_price": 0.0, "realized_pnl": 0.0}
        )
        signed = float(qty) if str(side).upper() == "BUY" else -float(qty)
        cur_qty = float(st["quantity"])
        cur_avg = float(st["avg_price"])
        realized = float(st["realized_pnl"])
        if abs(cur_qty) <= 1e-9 or (cur_qty > 0 and signed > 0) or (cur_qty < 0 and signed < 0):
            new_abs = abs(cur_qty) + abs(signed)
            new_avg = ((cur_avg * abs(cur_qty)) + (float(price) * abs(signed))) / new_abs
            st["quantity"] = cur_qty + signed
            st["avg_price"] = new_avg
            st["realized_pnl"] = realized
            return
        closed = min(abs(cur_qty), abs(signed))
        direction = 1.0 if cur_qty > 0 else -1.0
        realized += closed * (float(price) - cur_avg) * direction
        new_qty = cur_qty + signed
        st["quantity"] = 0.0 if abs(new_qty) <= 1e-9 else new_qty
        if abs(new_qty) <= 1e-9:
            st["avg_price"] = 0.0
        elif (new_qty > 0 > cur_qty) or (new_qty < 0 < cur_qty):
            st["avg_price"] = float(price)
        st["realized_pnl"] = realized

    def _apply_terminal_fill(
        self, tracked: BrokerOrder, fill: Fill, *, fill_id: str = ""
    ) -> BrokerOrder | None:
        """Fold an unrecorded fill onto an already-terminal order (CANCELLED/EXPIRED/FILLED)."""
        dedup_fill_id = str(fill_id or getattr(fill, "fill_id", "") or "").strip()
        if dedup_fill_id and (
            dedup_fill_id in self._recorded_fill_ids
            or dedup_fill_id in self._ledger.export_seen_fill_ids()
        ):
            self._journal.record(
                "FILL_DUPLICATE_IGNORED",
                client_order_id=fill.client_order_id,
                fill_id=dedup_fill_id,
            )
            return None
        order_quantity = float(tracked.quantity or 0.0)
        if fill.fill_qty <= 0.0 or (
            order_quantity > 0.0 and tracked.filled_qty + fill.fill_qty > order_quantity + 1e-9
        ):
            self._journal.record(
                "FILL_DUPLICATE_IGNORED",
                client_order_id=fill.client_order_id,
                reason="terminal fill ignored: quantity exceeds order size",
            )
            return None
        fill_key = (
            fill.client_order_id,
            float(tracked.filled_qty or 0.0),
            float(fill.fill_qty),
            float(fill.fill_price),
            str(fill.timestamp),
        )
        if fill_key in self._seen_fills:
            self._journal.record("FILL_DUPLICATE_IGNORED", client_order_id=fill.client_order_id)
            return None
        self._seen_fills.add(fill_key)
        updated = self._engine.record_terminal_fill(tracked, fill)
        canonical_symbol = self._canonical_symbol(
            tracked.symbol or str(getattr(fill, "symbol", "") or "")
        )
        normalized_fill = _normalize_fill_symbol(fill, canonical_symbol)
        self._ledger.apply_fill(normalized_fill, fill_id=dedup_fill_id)
        if dedup_fill_id:
            self._recorded_fill_ids.add(dedup_fill_id)
        qty, side, entry = self._ledger.strategy_state_for(canonical_symbol)
        if side is None:
            for context in self._contexts.values():
                context.state = StrategyState()
        elif tracked.intent_id.startswith("sl:"):
            open_strats = self._open_strategies_on_symbol(canonical_symbol)
            if len(open_strats) == 1:
                self._update_strategy_ledger(
                    canonical_symbol, open_strats[0], fill.side, fill.fill_qty, fill.fill_price
                )
            elif len(open_strats) >= 2:
                self._pending_strategy_attributions[canonical_symbol] = {
                    "symbol": canonical_symbol,
                    "open_strategies": open_strats,
                    "account_qty": str(qty),
                    "unattributed_exit_qty": str(fill.fill_qty),
                    "message": (
                        f"{canonical_symbol}: SL partial fill ({fill.fill_qty:g}) का "
                        f"रणनीति विभाजन अस्पष्ट ({', '.join(open_strats)}) — खाते की मात्रा {qty:g}"
                    ),
                }
        else:
            strat_id = self._strategy_of_intent(tracked.intent_id)
            if strat_id:
                self._update_strategy_ledger(
                    canonical_symbol, strat_id, fill.side, fill.fill_qty, fill.fill_price
                )
        self._working_memory.position_qty = qty
        if tracked.intent_id.startswith("sl:"):
            self._record_sl_link(
                tracked.client_order_id,
                symbol=canonical_symbol,
                broker_order_id=fill.broker_order_id or updated.broker_order_id,
                status=updated.state.value,
                filled_qty=updated.filled_qty,
                session_date=updated.session_date,
            )
            self._note_sl_event(tracked.client_order_id, "fill", {"fill": normalized_fill})
        self._order_audit.record_execution(
            fill.client_order_id,
            trade_id=dedup_fill_id or str(fill.timestamp),
            execution_price=float(fill.fill_price),
            fill_qty=float(fill.fill_qty),
            execution_timestamp=str(fill.timestamp),
            side=str(fill.side),
        )
        self._journal.record(
            "FILL",
            client_order_id=fill.client_order_id,
            broker_order_id=fill.broker_order_id,
            fill_id=dedup_fill_id,
            intent_id=tracked.intent_id,
            symbol=canonical_symbol,
            fill_qty=fill.fill_qty,
            fill_price=fill.fill_price,
            partial=True,
            terminal_state=updated.state.value,
            broker=self._broker.name if self._broker else "",
            environment=self._mode.value.lower(),
        )
        self._journal.record("POSITION_UPDATED", symbol=canonical_symbol, quantity=qty)
        self._emit(
            OrderFill(self._request_id, fill.client_order_id, fill.fill_qty, fill.fill_price, True)
        )
        self._emit(PositionUpdated(self._request_id, canonical_symbol, qty))
        self._persist_checkpoint_now()
        return updated

    def _strategy_of_intent(self, intent_id: str) -> str:
        return intent_id.split(":")[0]

    def _process_broker_stream(self) -> None:
        """Drain venue events into engine transitions + journal (all adapters).

        Event dicts: ack / fill / reject / cancel, each carrying
        client_order_id (+ broker_order_id, and fill/reason payloads).
        Unknown orders or illegal transitions are journaled, never fatal:
        one bad venue message must not corrupt the session.
        """
        if self._broker is None:
            return
        try:
            stream_events = cast(Any, self._broker).stream_events
            try:
                events = stream_events(consumer_id=self._request_id)
            except TypeError:
                events = stream_events()
        except Exception as exc:
            self._broker_stream_errors += 1
            self._journal.record("BROKER_STREAM_ERROR", reason=str(exc))
            return
        for event in events:
            self._dispatch_broker_event(event)

    def _dispatch_broker_event(self, event: dict) -> None:
        kind = event.get("type", "")
        client_order_id = str(event.get("client_order_id", ""))
        tracked = self._engine.get(client_order_id) if client_order_id else None
        if tracked is None:
            self._journal.record("BROKER_EVENT_IGNORED", reason=f"unknown order: {client_order_id}")
            return
        try:
            if kind == "ack":
                if tracked.state in TERMINAL_STATES:
                    self._journal.record(
                        "BROKER_EVENT_IGNORED",
                        reason=(
                            f"late ack ignored for terminal order {client_order_id} "
                            f"({tracked.state.value})"
                        ),
                    )
                    return
                if tracked.state == OrderState.UNKNOWN:
                    updated = self._engine.reconcile(
                        client_order_id, OrderState.ACKNOWLEDGED.value, reason="broker ack"
                    )
                else:
                    updated = self._engine.transition(
                        client_order_id, OrderState.ACKNOWLEDGED, reason="broker ack"
                    )
                audit_rec = self._order_audit.record_broker_confirmation(
                    client_order_id,
                    broker_order_id=str(event.get("broker_order_id", "")),
                    broker_status=str(event.get("broker_status") or "ACKNOWLEDGED"),
                    accepted_order_type=event.get("accepted_order_type"),
                    accepted_trigger_price=event.get("accepted_trigger_price"),
                    accepted_limit_price=event.get("accepted_limit_price"),
                    accepted_quantity=event.get("accepted_quantity"),
                    pending_quantity=event.get("pending_quantity"),
                    filled_quantity=event.get("filled_quantity"),
                    broker_timestamp=str(event.get("broker_timestamp") or ""),
                    confirmation_source=str(event.get("confirmation_source") or "ws_on_orders"),
                    tick_size=self._tick_size(tracked.symbol),
                )
                if (
                    audit_rec is not None
                    and audit_rec.verification_state == VerificationState.VERIFIED_MISMATCH
                ):
                    self._journal.record(
                        "ORDER_VERIFICATION_MISMATCH",
                        client_order_id=client_order_id,
                        broker_order_id=str(event.get("broker_order_id", "")),
                        symbol=tracked.symbol,
                        mismatches=list(audit_rec.mismatches),
                    )
                self._journal.record(
                    "ORDER_ACK",
                    client_order_id=client_order_id,
                    broker_order_id=str(event.get("broker_order_id", "")),
                    accepted_order_type=event.get("accepted_order_type"),
                    accepted_trigger_price=event.get("accepted_trigger_price"),
                    confirmation_source=str(event.get("confirmation_source") or "ws_on_orders"),
                    verification_state=(
                        audit_rec.verification_state.value
                        if audit_rec is not None
                        else VerificationState.UNVERIFIED.value
                    ),
                    broker=self._broker.name if self._broker else "",
                    environment=self._mode.value.lower(),
                )
                self._emit(
                    OrderAcknowledged(
                        self._request_id, client_order_id, str(event.get("broker_order_id", ""))
                    )
                )
                _ = updated
                self._note_sl_event(client_order_id, kind, event)
            elif kind == "fill":
                fill = event.get("fill")
                if fill is None:
                    self._journal.record(
                        "BROKER_EVENT_IGNORED",
                        reason=f"fill event without fill: {client_order_id}",
                    )
                    return
                fill_id_val = str(
                    event.get("fill_id") or getattr(fill, "fill_id", "") or ""
                ).strip()
                if tracked.state in TERMINAL_STATES:
                    if tracked.state in (
                        OrderState.CANCELLED,
                        OrderState.EXPIRED,
                        OrderState.FILLED,
                    ):
                        self._apply_terminal_fill(tracked, fill, fill_id=fill_id_val)
                    else:
                        self._journal.record(
                            "BROKER_EVENT_IGNORED",
                            reason=f"fill ignored for rejected order {client_order_id}",
                        )
                    return
                if tracked.state == OrderState.UNKNOWN:
                    tracked = self._engine.reconcile(
                        client_order_id, OrderState.ACKNOWLEDGED.value, reason="pre-fill reconcile"
                    )
                self._apply_fill(tracked, fill, fill_id=fill_id_val)
                self._note_sl_event(client_order_id, kind, event)
            elif kind == "reject":
                if tracked.state in TERMINAL_STATES:
                    self._journal.record(
                        "BROKER_EVENT_IGNORED",
                        reason=(
                            f"late reject ignored for terminal order {client_order_id} "
                            f"({tracked.state.value})"
                        ),
                    )
                    return
                reason = str(event.get("reason", "venue reject"))
                if tracked.state == OrderState.UNKNOWN:
                    self._engine.reconcile(
                        client_order_id, OrderState.REJECTED.value, reason=reason
                    )
                else:
                    self._engine.transition(client_order_id, OrderState.REJECTED, reason=reason)
                self._journal.record(
                    "ORDER_REJECTED", client_order_id=client_order_id, reason=reason
                )
                self._emit(OrderRejected(self._request_id, client_order_id, reason))
                self._note_sl_event(client_order_id, kind, event)
            elif kind == "cancel":
                # A broker-confirmed cancellation is broker TRUTH: reconcile it
                # instead of a table transition, which is illegal from
                # ACKNOWLEDGED (the order's real state) and would silently
                # leave the local order looking live.
                if (
                    tracked.state == OrderState.FILLED
                    and tracked.quantity > 0
                    and tracked.filled_qty >= tracked.quantity - 1e-9
                ):
                    self._journal.record(
                        "BROKER_EVENT_IGNORED",
                        reason=f"late cancel ignored for filled order {client_order_id}",
                    )
                    return
                self._engine.reconcile(
                    client_order_id, OrderState.CANCELLED.value, reason="venue cancel"
                )
                self._journal.record("ORDER_CANCELLED", client_order_id=client_order_id)
                self._note_sl_event(client_order_id, kind, event)
            elif kind == "expired":
                # The venue expired the order: it is finished, not cancelled.
                if (
                    tracked.state == OrderState.FILLED
                    and tracked.quantity > 0
                    and tracked.filled_qty >= tracked.quantity - 1e-9
                ):
                    self._journal.record(
                        "BROKER_EVENT_IGNORED",
                        reason=f"late expire ignored for filled order {client_order_id}",
                    )
                    return
                self._engine.reconcile(
                    client_order_id, OrderState.EXPIRED.value, reason="venue expired"
                )
                self._journal.record("ORDER_EXPIRED", client_order_id=client_order_id)
                self._note_sl_event(client_order_id, kind, event)
            else:
                self._journal.record("BROKER_EVENT", at=client_order_id)
        except Exception as exc:
            self._journal.record(
                "BROKER_EVENT_IGNORED",
                reason=f"{kind} for {client_order_id}: {exc}",
            )

    def _drain_broker(self, now_epoch: float) -> None:  # noqa: ARG002
        """Kept for compatibility; stream processing now happens per event."""
        self._process_broker_stream()

    # ── recovery / teardown ─────────────────────────────────────

    def checkpoint(self) -> dict[str, Any]:
        """Persistable session state (bars windows, seqs, journal length).

        Includes the engine idempotency snapshot (FINAL §K) so a restart
        rebuilds known order/intent state and reconciles before submitting.
        """
        self._checkpoint_seq += 1
        return {
            "mode": self._mode.value,
            "checkpoint_seq": self._checkpoint_seq,
            "checkpoint_authoritative": self._checkpoint_authoritative,
            "recovery": {
                "entry_block_reason": self._entry_block_reason,
                "consistency": dict(self._recovery_consistency),
                "rebuild_pending": self._rebuild_pending,
            },
            "windows": {
                key: [
                    {
                        "symbol": b.symbol,
                        "open": b.open,
                        "high": b.high,
                        "low": b.low,
                        "close": b.close,
                        "volume": b.volume,
                        "timestamp": b.timestamp,
                        "bar_size": b.bar_size,
                    }
                    for b in LiveStrategyDriver(ctx).export_window()
                ]
                for key, ctx in self._contexts.items()
            },
            "session_date": ist_session_date(),
            "seen_candle_stamps": dict(self._seen_candle_stamps),
            "seen_candle_keys": [list(k) for k in self._seen_candle_keys],
            "orders_today": self._orders_today,
            "last_order_epoch": self._last_order_epoch,
            "engine": self._engine.snapshot(),
            # Protective-stop requirements survive restarts (stop price per
            # symbol + sequence); live SL orders re-arm only AFTER broker
            # reconciliation, never before.
            "stop_levels": dict(self._stop_levels),
            "entry_stop_prices": dict(self._entry_stop_prices),
            "entry_intents": dict(self._entry_intents),
            "slm_done": sorted(self._slm_done),
            # Precomputed protection plans + lifecycle survive restarts so a
            # recovered session never rebuilds (or loses) REF-HIGH protection
            # metadata; orders themselves still re-arm only after reconcile.
            "protection_plans": {
                key: plan.to_checkpoint() for key, plan in self._protection_plans.items()
            },
            "protection_lifecycle": dict(self._protection_lifecycle),
            "last_entry_block": dict(self._last_entry_block),
            "positions": [
                {
                    "symbol": p.symbol,
                    "quantity": p.quantity,
                    "avg_price": p.avg_price,
                    "realized_pnl": p.realized_pnl,
                }
                for p in self._ledger.all_positions()
            ],
            "sl_seq": self._sl_seq,
            "stop_protection": {
                symbol: {
                    "stop_price": prot.get("stop_price"),
                    "quantity": prot.get("quantity"),
                    "state": prot.get("state"),
                    "client_order_id": prot.get("client_order_id"),
                    "broker_order_id": prot.get("broker_order_id"),
                }
                for symbol, prot in self._stop_protection.items()
            },
            # Original-v5.3.0-equivalent: a restarted session mid-session
            # still knows the wall-clock EOD state so it cannot re-fire exits
            # or start new entries past the cutoff.
            "eod_date": self._eod_date,
            "eod_done": sorted(self._eod_done),
            "eod_attempts": dict(self._eod_attempts),
            "eod_exit_order": dict(self._eod_exit_order),
            "recorded_fill_ids": sorted(
                self._recorded_fill_ids | set(self._ledger.export_seen_fill_ids())
            ),
            "realized_by_symbol": self._ledger.export_pnl_state()[0],
            "day_pnl": self._ledger.export_pnl_state()[1],
            "uncertain_orders": dict(self._uncertain_orders),
            "sl_links": {k: dict(v) for k, v in self._sl_links.items()},
            "strategy_positions": {
                sym: {sid: dict(st) for sid, st in book.items()}
                for sym, book in self._strategy_positions.items()
            },
            "pending_strategy_attributions": {
                k: dict(v) for k, v in self._pending_strategy_attributions.items()
            },
            "unresolved_prior_day": {k: dict(v) for k, v in self._unresolved_prior_day.items()},
            "order_audit": self._order_audit.export_state(),
        }

    def _preserved_journal_rows(self, allowed_dates: set[str]) -> list[dict[str, Any]]:
        """Merge in-memory and disk journal entries for ``allowed_dates`` in order."""
        rows: list[dict[str, Any]] = []
        seen_keys: set[tuple[str, str, str, str]] = set()

        def _row_date(ts: str) -> str:
            return _parse_broker_timestamp_date(ts)

        def _consider(kind: str, ts: str, payload: dict[str, Any]) -> None:
            if kind not in _PRESERVED_JOURNAL_KINDS:
                return
            ts_date = _row_date(ts)
            if allowed_dates and ts_date and ts_date not in allowed_dates:
                return
            cid = str(payload.get("client_order_id") or "")
            fid = str(payload.get("fill_id") or "")
            sym = str(payload.get("symbol") or "")
            key = (kind, ts, cid or sym, fid)
            if key in seen_keys:
                return
            seen_keys.add(key)
            rows.append({"kind": kind, "ts": ts, **payload})

        cutoff_date = ""
        if allowed_dates:
            parsed_dates: list[datetime] = []
            for d_str in allowed_dates:
                with suppress(ValueError):
                    parsed_dates.append(datetime.strptime(d_str[:10], "%Y-%m-%d"))
            if parsed_dates and len(parsed_dates) == len(allowed_dates):
                cutoff_date = (min(parsed_dates) - timedelta(days=2)).strftime("%Y-%m-%d")

        jpath = getattr(self._journal, "_path", None)
        if jpath is not None:
            path_obj = Path(jpath)
            if path_obj.is_file():
                with suppress(Exception), open(path_obj, "rb") as handle:
                    file_size = path_obj.stat().st_size
                    start_off = _find_journal_start_offset(handle, file_size, cutoff_date)
                    if start_off < file_size:
                        handle.seek(start_off)
                        if start_off > 0:
                            handle.readline()
                        for raw_line in handle:
                            if not raw_line.strip():
                                continue
                            if not any(marker in raw_line for marker in _PRESERVED_KIND_BYTES):
                                continue
                            raw = json.loads(raw_line)
                            if not isinstance(raw, dict):
                                continue
                            kind = str(raw.get("kind") or "")
                            if kind not in _PRESERVED_JOURNAL_KINDS:
                                continue
                            ts = str(raw.get("ts") or "")
                            payload = {k: v for k, v in raw.items() if k not in ("kind", "ts")}
                            _consider(kind, ts, payload)
        for entry in self._journal.entries:
            _consider(entry.kind, entry.timestamp, dict(entry.payload))
        rows.sort(key=lambda r: str(r.get("ts") or ""))
        return rows

    def _replay_preserved_journal(
        self, rows: Sequence[dict[str, Any]], *, fallback_date: str
    ) -> None:
        """Apply crash-window fills and confirmed terminal order states from journal."""
        for row in rows:
            kind = str(row.get("kind") or "")
            cid = str(row.get("client_order_id") or "").strip()
            bid = str(row.get("broker_order_id") or "").strip()
            sym = self._canonical_symbol(str(row.get("symbol") or ""))
            row_date = _parse_broker_timestamp_date(row.get("ts")) or fallback_date
            if kind in ("SL_SENT", "ORDER_SUBMITTED") and cid and cid.startswith("sl:"):
                self._record_sl_link(
                    cid,
                    symbol=sym,
                    broker_order_id=bid or None,
                    status="SENT",
                    session_date=row_date,
                )
            elif kind in ("SL_ACKNOWLEDGED", "ORDER_ACK") and cid:
                tracked = self._engine.get(cid)
                if tracked is not None and tracked.state == OrderState.SUBMITTED:
                    with suppress(Exception):
                        self._engine.transition(
                            cid,
                            OrderState.ACKNOWLEDGED,
                            reason="replayed from preserved journal",
                            broker_order_id=bid or None,
                        )
                if cid.startswith("sl:"):
                    self._record_sl_link(
                        cid,
                        symbol=sym,
                        broker_order_id=bid or None,
                        status="ACKNOWLEDGED",
                        session_date=row_date,
                    )
            elif kind in ("ORDER_CANCELLED", "SL_CANCELLED"):
                target_cid = cid
                if not target_cid and sym:
                    prot = self._stop_protection.get(sym)
                    if prot and prot.get("client_order_id"):
                        target_cid = str(prot["client_order_id"])
                if target_cid:
                    tracked = self._engine.get(target_cid)
                    if tracked is not None and tracked.state not in TERMINAL_STATES:
                        with suppress(Exception):
                            self._engine.reconcile(
                                target_cid,
                                OrderState.CANCELLED.value,
                                reason="replayed confirmed cancel from preserved journal",
                            )
                    if target_cid.startswith("sl:"):
                        self._record_sl_link(
                            target_cid,
                            symbol=sym or (tracked.symbol if tracked else ""),
                            broker_order_id=bid or (tracked.broker_order_id if tracked else None),
                            status="CANCELLED",
                            session_date=row_date,
                        )
                    if sym and sym in self._stop_protection:
                        if self._ledger.position(sym).flat:
                            self._stop_protection.pop(sym, None)
                        else:
                            self._stop_protection[sym]["state"] = "FAILED"
            elif kind in ("ORDER_REJECTED", "ORDER_EXPIRED", "SL_FINISHED_AT_VENUE"):
                target_state = (
                    OrderState.EXPIRED.value if "EXPIRED" in kind else OrderState.REJECTED.value
                )
                if kind == "SL_FINISHED_AT_VENUE":
                    st_raw = str(row.get("status") or row.get("reason") or "").upper()
                    target_state = (
                        OrderState.EXPIRED.value
                        if "EXPIRED" in st_raw
                        else OrderState.REJECTED.value
                    )
                if cid:
                    tracked = self._engine.get(cid)
                    if tracked is not None and tracked.state not in TERMINAL_STATES:
                        with suppress(Exception):
                            self._engine.reconcile(
                                cid,
                                target_state,
                                reason="replayed terminal status from preserved journal",
                            )
                    if cid.startswith("sl:"):
                        self._record_sl_link(
                            cid,
                            symbol=sym or (tracked.symbol if tracked else ""),
                            broker_order_id=bid or (tracked.broker_order_id if tracked else None),
                            status=target_state,
                            session_date=row_date,
                        )
            elif kind in ("FILL", "MANUAL_BROKER_EXIT_RECORDED"):
                fid = str(row.get("fill_id") or "").strip()
                if not fid:
                    continue
                if fid in self._recorded_fill_ids or fid in self._ledger.export_seen_fill_ids():
                    self._recorded_fill_ids.add(fid)
                    continue
                try:
                    qty = float(row.get("fill_qty", 0.0) or 0.0)
                    price = float(row.get("fill_price", 0.0) or 0.0)
                except (TypeError, ValueError):
                    continue
                if qty <= 0.0 or price <= 0.0 or not sym:
                    continue
                tracked = self._engine.get(cid) if cid else None
                raw_side = str(row.get("side") or "").upper()
                if raw_side not in ("BUY", "SELL"):
                    if tracked is not None:
                        raw_side = tracked.side
                    else:
                        cur_pos = self._ledger.position(sym)
                        if cur_pos.quantity < 0:
                            raw_side = "BUY"
                        elif cur_pos.quantity > 0:
                            raw_side = "SELL"
                if raw_side not in ("BUY", "SELL"):
                    continue
                fill_obj = Fill(
                    client_order_id=cid or bid or fid,
                    broker_order_id=bid or (tracked.broker_order_id if tracked else None),
                    symbol=sym,
                    side=raw_side,
                    fill_qty=qty,
                    fill_price=price,
                    commission=0.0,
                    timestamp=str(row.get("ts") or ""),
                    partial=bool(row.get("partial", False)),
                )
                if tracked is not None:
                    with suppress(Exception):
                        if tracked.state in TERMINAL_STATES:
                            self._engine.record_terminal_fill(tracked, fill_obj)
                        else:
                            if tracked.state == OrderState.UNKNOWN:
                                tracked = self._engine.reconcile(
                                    cid,
                                    OrderState.ACKNOWLEDGED.value,
                                    reason="journal fill recovery",
                                )
                            updated = self._engine.apply_fill(tracked, fill_obj)
                            target_st = (
                                OrderState.FILLED
                                if updated.filled_qty >= updated.quantity - 1e-9
                                or not fill_obj.partial
                                else OrderState.PARTIALLY_FILLED
                            )
                            self._engine.transition(cid, target_st, reason="journal fill recovery")
                self._ledger.apply_fill(fill_obj, fill_id=fid)
                self._recorded_fill_ids.add(fid)
                if tracked is not None and tracked.intent_id.startswith("sl:"):
                    self._record_sl_link(
                        cid,
                        symbol=sym,
                        broker_order_id=bid or tracked.broker_order_id,
                        status=(self._engine.get(cid) or tracked).state.value,
                        filled_qty=(self._engine.get(cid) or tracked).filled_qty,
                        session_date=row_date,
                    )
                if (
                    sym in self._stop_protection
                    and self._ledger.position(sym).flat
                    and not any(
                        o.intent_id.startswith("sl:") and _symbols_equivalent(o.symbol, sym)
                        for o in self._engine.open_orders()
                    )
                ):
                    self._stop_protection.pop(sym, None)
                    self._sl_attention.discard(sym)

    def _session_interval_seconds(self) -> float:
        """Best-known candle interval before/after the health policy exists."""
        if self._health_policy is not None:
            return float(self._health_policy.interval_seconds)
        for context in self._contexts.values():
            for bar in reversed(context.bars):
                seconds = timeframe_seconds(bar.bar_size)
                if seconds:
                    return float(seconds)
        return 1800.0

    def _refresh_session_slots(self) -> None:
        """Rebuild the exchange-slot cache once (recovery / day rollover)."""
        today = ist_session_date()
        interval = self._session_interval_seconds()
        session_start = self._config.session_start or DEFAULT_SESSION_START
        slots: dict[str, set[int]] = {}
        for context in self._contexts.values():
            for bar in context.bars:
                slot = self._session_slot(bar.timestamp, today, session_start, interval)
                if slot is not None:
                    slots.setdefault(bar.symbol, set()).add(slot)
        self._session_slots = slots
        self._session_slots_date = today

    def _session_slot(
        self, timestamp: object, today: str, session_start: str, interval: float
    ) -> int | None:
        stamp = venue_datetime(timestamp)
        if stamp is None or stamp.date().isoformat() != today:
            return None
        if is_pre_session_candle(timestamp, session_start):
            return None
        return session_interval_index(
            timestamp, session_start=session_start, interval_seconds=interval
        )

    def _note_session_slot(self, symbol: str, timestamp: object) -> None:
        """Record an accepted candle without rescanning the whole window."""
        today = ist_session_date()
        if self._session_slots_date != today:
            self._refresh_session_slots()
        slot = self._session_slot(
            timestamp,
            today,
            self._config.session_start or DEFAULT_SESSION_START,
            self._session_interval_seconds(),
        )
        if slot is not None:
            self._session_slots.setdefault(symbol, set()).add(slot)

    def _interval_alignment_reason(self, entries: Sequence[tuple[str, object]]) -> str:
        """Reject a candle stream that would shift strategy ordinals.

        The strategy's C1/reference/C4 slots are exchange intervals, not the
        order in which candles were received. A jump (lost C1 or a mid-session
        hole) must be rebuilt from history, never fed as if the later candle
        were the reference. Uses the incremental slot cache so ordinary ticks
        parse only the incoming candle, never the retained window.
        """
        if self._health_policy is None or not entries:
            return ""
        today = ist_session_date()
        if self._session_slots_date != today:
            self._refresh_session_slots()
        interval = self._session_interval_seconds()
        session_start = self._config.session_start or DEFAULT_SESSION_START
        slots_by_symbol: dict[str, set[int]] = {}
        for symbol, timestamp in entries:
            symbol_text = str(symbol)
            slots = slots_by_symbol.setdefault(
                symbol_text, set(self._session_slots.get(symbol_text, ()))
            )
            slot = self._session_slot(timestamp, today, session_start, interval)
            if slot is not None:
                slots.add(slot)

        for symbol, slots in slots_by_symbol.items():
            if not slots:
                continue
            if 0 not in slots:
                return (
                    f"session candles for {symbol} start after the first interval; "
                    "C1/reference cannot be anchored"
                )
            if slots != set(range(max(slots) + 1)):
                missing = sorted(set(range(max(slots) + 1)) - slots)
                labels = ", ".join(
                    _interval_clock_label(session_start, interval, slot) for slot in missing
                )
                return f"missing session interval(s) for {symbol}: {labels}"
        return ""

    def _detect_checkpoint_inconsistency(
        self, checkpoint: dict[str, Any], windows: Any
    ) -> dict[str, str]:
        """Name symbols whose retained candle window cannot explain seen progress.

        Seen-candle keys alone are not proof that strategy state survived: the
        window must still contain the session slots those keys claim to have
        processed. A window that begins late, has a mid-session gap, or is
        empty while today's keys exist forces a rebuild from validated
        history — it is never resumed by received ordinal.
        """
        cp_date = str(checkpoint.get("session_date") or "")
        if cp_date != ist_session_date():
            return {}
        session_start = self._config.session_start or DEFAULT_SESSION_START
        window_times: dict[str, list[datetime]] = {}
        if isinstance(windows, dict):
            for raw_bars in windows.values():
                if not isinstance(raw_bars, (list, tuple)):
                    continue
                for raw in raw_bars:
                    if not isinstance(raw, dict):
                        continue
                    sym = str(raw.get("symbol") or "")
                    stamp = venue_datetime(raw.get("timestamp"))
                    if not sym or stamp is None or stamp.date().isoformat() != cp_date:
                        continue
                    if is_pre_session_candle(raw.get("timestamp"), session_start):
                        continue
                    window_times.setdefault(sym, []).append(stamp)

        seen_times: dict[str, list[datetime]] = {}
        raw_keys = checkpoint.get("seen_candle_keys", [])
        if isinstance(raw_keys, list):
            for item in raw_keys:
                if not isinstance(item, (list, tuple)) or len(item) != 3:
                    continue
                sym = str(item[0])
                stamp = venue_datetime(item[2])
                if stamp is None or stamp.date().isoformat() != cp_date:
                    continue
                if is_pre_session_candle(item[2], session_start):
                    continue
                seen_times.setdefault(sym, []).append(stamp)
        raw_stamps = checkpoint.get("seen_candle_stamps", {})
        if isinstance(raw_stamps, dict):
            for sym, raw_stamp in raw_stamps.items():
                stamp = venue_datetime(raw_stamp)
                if stamp is None or stamp.date().isoformat() != cp_date:
                    continue
                if is_pre_session_candle(raw_stamp, session_start):
                    continue
                seen_times.setdefault(str(sym), []).append(stamp)

        issues: dict[str, str] = {}
        for sym, ordered in ((s, sorted(t)) for s, t in window_times.items()):
            timeframe = ""
            for raw_bars in windows.values() if isinstance(windows, dict) else ():
                for raw in raw_bars if isinstance(raw_bars, (list, tuple)) else ():
                    if (
                        isinstance(raw, dict)
                        and str(raw.get("symbol") or "") == sym
                        and str(raw.get("bar_size") or "") not in ("", "live")
                    ):
                        timeframe = str(raw.get("bar_size"))
                        break
                if timeframe:
                    break
            interval = timeframe_seconds(timeframe or "30m") or 1800.0
            slots: list[int] = []
            for stamp in ordered:
                slot = session_interval_index(
                    stamp.isoformat(),
                    session_start=session_start,
                    interval_seconds=interval,
                )
                if slot is not None:
                    slots.append(slot)
            slots = sorted(set(slots))
            if slots and slots[0] != 0:
                issues[sym] = (
                    "retained candle window starts after the session's first interval "
                    f"({ordered[0].strftime('%H:%M')}); rebuild from session history required"
                )
            # A window is a contiguous feed. A hole is lost state, not eviction:
            # eviction can only remove the oldest prefix (handled above).
            if slots and slots != list(range(slots[0], slots[-1] + 1)):
                issues[sym] = (
                    "candle window has a mid-session gap; rebuild from session history required"
                )
        for sym, times in seen_times.items():
            window = window_times.get(sym, [])
            first_seen = min(times)
            if not window:
                issues.setdefault(
                    sym,
                    "candle window is empty while today's seen candles exist; "
                    "rebuild from session history required",
                )
            elif first_seen < min(window):
                issues.setdefault(
                    sym,
                    "seen progress predates the retained candle window; "
                    "rebuild from session history required",
                )
        return issues

    def recover(self, checkpoint: dict[str, Any]) -> None:
        """Restore windows for re-warm (logic state rebuilds via warmup)."""
        if self._lifecycle.state == LifecycleState.RUNNING:
            self._lifecycle.transition(LifecycleState.STOPPING, reason="recover requested")
            self._lifecycle.transition(LifecycleState.STOPPED, reason="recover requested")
        if self._lifecycle.state != LifecycleState.RECOVERING:
            self._lifecycle.transition(LifecycleState.RECOVERING, reason="recover requested")
        # Recovery replaces state from the checkpoint. Clear derived/replay
        # markers first so a repeated recovery converges instead of layering
        # candles/seen keys on top of the previous attempt.
        windows = checkpoint.get("windows", {})
        self._seen_candle_stamps.clear()
        self._seen_candle_keys.clear()
        self._recovery_consistency = {}
        self._rebuild_pending = False
        self._entry_block_reason = ""
        today_date_str = ist_session_date()
        for key, ctx in self._contexts.items():
            # Fresh operational lifecycle; data comes from the checkpoint.
            # Position state rebuilds from fills (ledger is the truth).
            ctx.lifecycle = StrategyLifecycle()
            self._reset_derived_strategy_state(ctx)
            raw = windows.get(key, [])
            bars = tuple(
                Bar(
                    symbol=b["symbol"],
                    open=b["open"],
                    high=b["high"],
                    low=b["low"],
                    close=b["close"],
                    volume=b["volume"],
                    timestamp=b["timestamp"],
                    bar_size=b.get("bar_size", "live"),
                )
                for b in raw
            )
            LiveStrategyDriver(ctx).restore_window(bars, active_date=today_date_str)
        cp_date = str(checkpoint.get("session_date") or "")
        is_same_day = cp_date == today_date_str
        try:
            self._checkpoint_seq = int(checkpoint.get("checkpoint_seq", 0) or 0)
        except (TypeError, ValueError):
            self._checkpoint_seq = 0

        # A checkpoint is only resumable when its seen progress is backed by
        # the retained candle window. Otherwise the strategy state must be
        # rebuilt from validated history, never resumed by ordinal.
        self._recovery_consistency = self._detect_checkpoint_inconsistency(checkpoint, windows)
        inconsistent_symbols = set(self._recovery_consistency)
        if inconsistent_symbols:
            self._rebuild_pending = True
            if not self._entry_block_reason:
                self._entry_block_reason = (
                    "checkpoint candle state is inconsistent; strategy state rebuild pending"
                )
            for ctx in self._contexts.values():
                if any(b.symbol in inconsistent_symbols for b in ctx.bars):
                    # The restored window was fed through the logic before it
                    # was rejected; recreate the logic rather than trust or
                    # half-clear candle-derived state.
                    self._reset_derived_strategy_state(ctx)
            for sym, reason in self._recovery_consistency.items():
                self._journal.record(
                    "CHECKPOINT_INCONSISTENT",
                    symbol=sym,
                    reason=reason,
                )

        # Seed seen candle timestamps and stable keys. Symbols whose retained
        # window disagrees with their seen progress are deliberately excluded:
        # catchup must replay their validated history through the rebuild path.
        if is_same_day:
            raw_stamps = checkpoint.get("seen_candle_stamps", {})
            if isinstance(raw_stamps, dict):
                for sym, stamp in raw_stamps.items():
                    if str(sym) in inconsistent_symbols:
                        continue
                    self._seen_candle_stamps[str(sym)] = str(stamp)
            raw_keys = checkpoint.get("seen_candle_keys", [])
            if isinstance(raw_keys, list):
                for item in raw_keys:
                    if isinstance(item, (list, tuple)) and len(item) == 3:
                        if str(item[0]) in inconsistent_symbols:
                            continue
                        self._seen_candle_keys.add((str(item[0]), str(item[1]), str(item[2])))

        # Always seed seen_candle_stamps and seen_candle_keys from ctx.bars
        for ctx in self._contexts.values():
            for b in ctx.bars:
                k = _candle_key(b.symbol, b.bar_size, b.timestamp)
                self._seen_candle_keys.add(k)
                curr = self._seen_candle_stamps.get(b.symbol)
                if curr is None or not is_older_or_equal(b.timestamp, curr):
                    self._seen_candle_stamps[b.symbol] = b.timestamp
        self._refresh_session_slots()

        if is_same_day:
            self._orders_today = int(checkpoint.get("orders_today", 0))
            self._last_order_epoch = checkpoint.get("last_order_epoch")
            # Restored stop requirements re-arm as PENDING: live SL orders are
            # placed only after broker reconciliation (see reconcile_now).
            raw_levels = checkpoint.get("stop_levels", {})
            if isinstance(raw_levels, dict):
                for symbol, stop in raw_levels.items():
                    try:
                        price = float(stop)
                    except (TypeError, ValueError):
                        continue
                    if price > 0:
                        self._stop_levels[str(symbol)] = price
            try:
                self._sl_seq = int(checkpoint.get("sl_seq", 0))
            except (TypeError, ValueError):
                self._sl_seq = 0
            raw_entry_stops = checkpoint.get("entry_stop_prices", {})
            if isinstance(raw_entry_stops, dict):
                for eid, sprice in raw_entry_stops.items():
                    try:
                        price = float(sprice)
                    except (TypeError, ValueError):
                        continue
                    if price > 0:
                        self._entry_stop_prices[str(eid)] = price
            raw_entry_intents = checkpoint.get("entry_intents", {})
            if isinstance(raw_entry_intents, dict):
                for sym, eid in raw_entry_intents.items():
                    if sym and eid:
                        self._entry_intents[self._canonical_symbol(str(sym))] = str(eid)
            raw_slm_done = checkpoint.get("slm_done", ())
            if isinstance(raw_slm_done, (list, tuple, set)):
                self._slm_done = {str(x) for x in raw_slm_done}
            raw_plans = checkpoint.get("protection_plans", {})
            if isinstance(raw_plans, dict):
                self._protection_plans = {}
                for pkey, praw in raw_plans.items():
                    if not isinstance(praw, dict):
                        continue
                    parsed_plan = ProtectionPlan.from_checkpoint(praw)
                    if (
                        parsed_plan is not None
                        and str(pkey).endswith(f"|{today_date_str}")
                        and parsed_plan.trading_date == today_date_str
                    ):
                        self._protection_plans[str(pkey)] = parsed_plan
            raw_lifecycle = checkpoint.get("protection_lifecycle", {})
            if isinstance(raw_lifecycle, dict):
                self._protection_lifecycle = {
                    str(k): str(v)
                    for k, v in raw_lifecycle.items()
                    if str(k).endswith(f"|{today_date_str}")
                }
            raw_last_block = checkpoint.get("last_entry_block", {})
            if isinstance(raw_last_block, dict):
                self._last_entry_block = {
                    str(k): str(v) for k, v in raw_last_block.items() if k and v
                }
            raw_positions = checkpoint.get("positions", ())
            if isinstance(raw_positions, (list, tuple)):
                for raw_pos in raw_positions:
                    if not isinstance(raw_pos, dict):
                        continue
                    psym = self._canonical_symbol(str(raw_pos.get("symbol", "") or ""))
                    if not psym:
                        continue
                    try:
                        pqty = float(raw_pos.get("quantity", 0.0) or 0.0)
                        pavg = float(raw_pos.get("avg_price", 0.0) or 0.0)
                        preal = float(raw_pos.get("realized_pnl", 0.0) or 0.0)
                    except (TypeError, ValueError):
                        continue
                    if abs(pqty) > 1e-9:
                        self._ledger.adopt_position(
                            Position(symbol=psym, quantity=pqty, avg_price=pavg, realized_pnl=preal)
                        )
            raw_prot = checkpoint.get("stop_protection", {})
            if isinstance(raw_prot, dict):
                for symbol, prot in raw_prot.items():
                    if not isinstance(prot, dict):
                        continue
                    self._stop_protection[str(symbol)] = {
                        "stop_price": prot.get("stop_price"),
                        "quantity": prot.get("quantity"),
                        "state": "PENDING",
                        "client_order_id": prot.get("client_order_id"),
                        "broker_order_id": prot.get("broker_order_id"),
                    }
        else:
            self._orders_today = 0
            self._last_order_epoch = None
            self._stop_levels.clear()
            self._entry_stop_prices.clear()
            self._entry_intents.clear()
            self._slm_done.clear()
            self._slm_pending_symbols.clear()
            self._meta_candidates.clear()
            self._first_touch.clear()
            self._ambiguous_entries.clear()
            self._invalidation_cancelled.clear()
            self._protection_plans.clear()
            self._protection_lifecycle.clear()
            self._last_entry_block.clear()
            self._stop_protection.clear()
            self._sl_seq = 0
            self._eod_date = ""
            self._eod_done = set()
            self._eod_attempts = {}
            self._eod_exit_order = {}
            self._eod_cancelling_sl.clear()
            self._reset_engine_for_new_day()
        self._active_trading_date = today_date_str
        self._unresolved_prior_day.clear()
        self._incomplete_confirmations.clear()
        self._pending_strategy_attributions.clear()
        self._strategy_positions.clear()

        # Restore permanent local SL <-> broker order links across ALL days.
        raw_links = checkpoint.get("sl_links", {})
        if isinstance(raw_links, dict):
            for lcid, linfo in raw_links.items():
                if not isinstance(linfo, dict):
                    continue
                self._record_sl_link(
                    str(linfo.get("client_order_id") or lcid),
                    symbol=str(linfo.get("symbol") or ""),
                    broker_order_id=str(linfo.get("broker_order_id") or "") or None,
                    status=str(linfo.get("status") or ""),
                    stop_price=linfo.get("stop_price"),
                    quantity=linfo.get("quantity"),
                    filled_qty=linfo.get("filled_qty"),
                    session_date=str(linfo.get("session_date") or cp_date or today_date_str),
                )

        if is_same_day:
            cp_eod_date = str(checkpoint.get("eod_date") or "")
            if cp_eod_date == self._eod_date:
                self._eod_done = {
                    str(s) for s in checkpoint.get("eod_done", []) if isinstance(s, str)
                }
                self._eod_attempts = {
                    str(k): int(v) for k, v in (checkpoint.get("eod_attempts") or {}).items()
                }
                self._eod_exit_order = {
                    str(k): str(v)
                    for k, v in (checkpoint.get("eod_exit_order") or {}).items()
                    if isinstance(v, str)
                }
        raw_audit = checkpoint.get("order_audit")
        if isinstance(raw_audit, dict):
            self._order_audit.restore_state(raw_audit)
        # Idempotency state rebuilds BEFORE any new submission (FINAL §K):
        # restored orders (incl. UNKNOWN) must reconcile before trading.
        engine_data = checkpoint.get("engine", {})
        if engine_data:
            self._engine.restore(engine_data)
            for eng_ord in self._engine._orders.values():
                if eng_ord.intent_id.startswith("sl:") or eng_ord.client_order_id.startswith("sl:"):
                    self._record_sl_link(
                        eng_ord.client_order_id,
                        symbol=eng_ord.symbol,
                        broker_order_id=eng_ord.broker_order_id,
                        status=eng_ord.state.value,
                        quantity=eng_ord.quantity,
                        filled_qty=eng_ord.filled_qty,
                        session_date=eng_ord.session_date or cp_date or today_date_str,
                    )
            restored = self._engine.snapshot()["orders"]
            self._sl_seq = max(self._sl_seq, self._max_sl_seq_for_day(today_date_str))
            unknowns = sum(1 for o in restored if o["state"] == OrderState.UNKNOWN.value)
            self._journal.record(
                "IDEMPOTENCY_RESTORED",
                orders=len(restored),
                unknown_orders=unknowns,
                reconcile_required=bool(restored),
            )
        if is_same_day:
            raw_strat_pos = checkpoint.get("strategy_positions", {})
            if isinstance(raw_strat_pos, dict):
                for psym, book in raw_strat_pos.items():
                    if not isinstance(book, dict):
                        continue
                    csym = self._canonical_symbol(str(psym))
                    dst = self._strategy_positions.setdefault(csym, {})
                    for sid, st in book.items():
                        if isinstance(st, dict):
                            dst[str(sid)] = {
                                "quantity": float(st.get("quantity", 0.0) or 0.0),
                                "avg_price": float(st.get("avg_price", 0.0) or 0.0),
                                "realized_pnl": float(st.get("realized_pnl", 0.0) or 0.0),
                            }
            raw_pending_attr = checkpoint.get("pending_strategy_attributions", {})
            if isinstance(raw_pending_attr, dict):
                for asym, ainfo in raw_pending_attr.items():
                    if isinstance(ainfo, dict):
                        self._pending_strategy_attributions[self._canonical_symbol(str(asym))] = (
                            dict(ainfo)
                        )
            raw_fill_ids = checkpoint.get("recorded_fill_ids", ())
            if isinstance(raw_fill_ids, (list, tuple, set)):
                for fid in raw_fill_ids:
                    text = str(fid or "").strip()
                    if text:
                        self._recorded_fill_ids.add(text)
            self._ledger.restore_seen_fill_ids(self._recorded_fill_ids)
            self._ledger.restore_pnl_state(
                checkpoint.get("realized_by_symbol"), checkpoint.get("day_pnl")
            )
            self._replay_preserved_journal(
                self._preserved_journal_rows({today_date_str}), fallback_date=today_date_str
            )
            self._ledger.restore_seen_fill_ids(self._recorded_fill_ids)
            raw_uncertain = checkpoint.get("uncertain_orders", {})
            if isinstance(raw_uncertain, dict):
                for cid, info in raw_uncertain.items():
                    if isinstance(info, dict):
                        self._uncertain_orders[str(cid)] = {str(k): str(v) for k, v in info.items()}
            for open_ord in self._engine.open_orders():
                if open_ord.state == OrderState.UNKNOWN:
                    reason_text = open_ord.reason or "restored UNKNOWN order"
                    self._uncertain_orders.setdefault(
                        open_ord.client_order_id,
                        {
                            "client_order_id": open_ord.client_order_id,
                            "symbol": open_ord.symbol,
                            "side": open_ord.side,
                            "quantity": f"{open_ord.quantity:g}",
                            "reason": reason_text,
                            "message": f"ऑर्डर की पुष्टि बाकी — {reason_text}",
                        },
                    )
        elif cp_date:
            # Cross-day recovery: check preserved checkpoint/journal evidence from cp_date.
            raw_fill_ids = checkpoint.get("recorded_fill_ids", ())
            if isinstance(raw_fill_ids, (list, tuple, set)):
                for fid in raw_fill_ids:
                    text = str(fid or "").strip()
                    if text:
                        self._recorded_fill_ids.add(text)
            raw_positions = checkpoint.get("positions", ())
            has_cp_open_pos = False
            if isinstance(raw_positions, (list, tuple)):
                for raw_pos in raw_positions:
                    if not isinstance(raw_pos, dict):
                        continue
                    psym = self._canonical_symbol(str(raw_pos.get("symbol", "") or ""))
                    try:
                        pqty = float(raw_pos.get("quantity", 0.0) or 0.0)
                        pavg = float(raw_pos.get("avg_price", 0.0) or 0.0)
                        preal = float(raw_pos.get("realized_pnl", 0.0) or 0.0)
                    except (TypeError, ValueError):
                        continue
                    if psym and abs(pqty) > 1e-9:
                        has_cp_open_pos = True
                        self._ledger.adopt_position(
                            Position(symbol=psym, quantity=pqty, avg_price=pavg, realized_pnl=preal)
                        )
            prior_journal_rows = self._preserved_journal_rows({cp_date})
            if has_cp_open_pos or prior_journal_rows:
                self._ledger.restore_pnl_state(
                    checkpoint.get("realized_by_symbol"), checkpoint.get("day_pnl")
                )
            self._ledger.restore_seen_fill_ids(self._recorded_fill_ids)
            if prior_journal_rows:
                self._replay_preserved_journal(prior_journal_rows, fallback_date=cp_date)
                self._ledger.restore_seen_fill_ids(self._recorded_fill_ids)
            # Align any prior-day non-terminal SL whose terminal proof already sits in sl_links.
            for open_ord in tuple(self._engine.open_orders()):
                cid = open_ord.client_order_id
                link = self._sl_links.get(cid)
                if link and str(link.get("status") or "").upper() in (
                    "CANCELLED",
                    "FILLED",
                    "REJECTED",
                    "EXPIRED",
                ):
                    with suppress(Exception):
                        self._engine.reconcile(
                            cid,
                            str(link["status"]).upper(),
                            broker_filled_qty=float(link.get("filled_qty") or 0.0),
                            reason="resolved from preserved SL link",
                        )
            # Track anything still unproven across day boundary.
            for pos in self._ledger.all_positions():
                if not pos.flat:
                    self._unresolved_prior_day[f"pos:{pos.symbol}"] = {
                        "kind": "position",
                        "symbol": pos.symbol,
                        "session_date": cp_date,
                        "quantity": f"{pos.quantity:g}",
                        "message": (
                            f"पिछले दिन ({cp_date}) की पोज़िशन {pos.symbol} ({pos.quantity:g}) "
                            "के बंद होने का पुष्ट सबूत नहीं मिला"
                        ),
                    }
            for open_ord in self._engine.open_orders():
                ord_date = open_ord.session_date or cp_date
                if ord_date and ord_date != today_date_str:
                    cid = open_ord.client_order_id
                    self._unresolved_prior_day[cid] = {
                        "kind": "order",
                        "client_order_id": cid,
                        "broker_order_id": str(open_ord.broker_order_id or ""),
                        "symbol": open_ord.symbol,
                        "session_date": ord_date,
                        "state": open_ord.state.value,
                        "message": (
                            f"पिछले दिन ({ord_date}) के ऑर्डर {cid} ({open_ord.symbol}, "
                            f"state={open_ord.state.value}) की अंतिम पुष्टि बाकी है — "
                            "आज की FYERS सूची में पिछले दिन के ऑर्डर नहीं दिखते"
                        ),
                    }
        # Ends at RECOVERING; start() moves RECOVERING -> VALIDATING explicitly.

    def _reset_derived_strategy_state(self, context: StrategyContext) -> None:
        """Drop candle-derived logic state before a history rebuild.

        A rejected window may already have been fed through ``restore_window``
        (or an older stream may have been partially processed). That logic
        instance encodes the wrong C1/reference ordinals; clearing ``bars``
        alone would NOT undo it. Recreate the logic from its registered factory
        so the rebuild is equivalent to an uninterrupted run fed the same
        history. Execution-owned order/position/ledger records are untouched.
        """
        key = f"{context.strategy_id}:{context.strategy_version}"
        registration = self._registrations.get(key)
        fresh: StrategyLogic | None = None
        if registration is not None:
            with suppress(Exception):
                fresh = registration.logic_factory()
        if fresh is not None:
            context.logic = fresh
        context.bars.clear()
        context.state = StrategyState()

    def _rebuild_from_session_history(self, bars: Sequence[Bar]) -> int:
        """Reconstruct strategy state from validated history without trading.

        Fed through the driver's warmup path, so recovered historical signals
        are evaluated for state only and never submitted as new live orders.
        Entries stay blocked until broker reconciliation succeeds; existing
        positions and protective exits are untouched.
        """
        session_start = self._config.session_start or DEFAULT_SESSION_START
        interval = 1800.0
        if self._health_policy is not None:
            interval = float(self._health_policy.interval_seconds)
        elif bars:
            interval = float(timeframe_seconds(bars[0].bar_size) or 1800.0)
        ref_index = 3
        for context in self._contexts.values():
            cfg = getattr(getattr(context.logic, "engine", None), "cfg", None)
            with suppress(TypeError, ValueError):
                ref_index = max(ref_index, int(getattr(cfg, "refIndex", ref_index) or ref_index))
        combined: dict[tuple[str, str], Bar] = {}
        for context in self._contexts.values():
            for bar in context.bars:
                stamp = venue_datetime(bar.timestamp)
                combined[(bar.symbol, stamp.isoformat() if stamp else str(bar.timestamp))] = bar
        for bar in bars:
            stamp = venue_datetime(bar.timestamp)
            combined[(bar.symbol, stamp.isoformat() if stamp else str(bar.timestamp))] = bar
        today = ist_session_date()
        # Prior-day warmup is not part of today's C1/reference sequence, but
        # the engine derives prevDayClose/metaLabel from it. Keep that context
        # across the rebuild so recovered state matches an uninterrupted run.
        carryover = sorted(
            (
                bar
                for bar in combined.values()
                if (stamp := venue_datetime(bar.timestamp)) is not None
                and stamp.date().isoformat() < today
            ),
            key=lambda b: (parse_iso_epoch(b.timestamp), str(b.timestamp), b.symbol),
        )
        aligned, reason = _validated_session_history(
            list(combined.values()),
            session_start=session_start,
            interval_seconds=interval,
            ref_index=ref_index,
            session_date=today,
        )
        if reason:
            self._entry_block_reason = f"strategy state rebuild blocked: {reason}"
            self._journal.record("STRATEGY_REBUILD_BLOCKED", reason=reason)
            return 0

        fed = 0
        for context in self._contexts.values():
            # The rejected/partial stream may already sit inside the current
            # logic instance. Rebuild from a clean instance so ordinals match
            # an uninterrupted run instead of layering history on corruption.
            self._reset_derived_strategy_state(context)
            history = (*carryover, *aligned)
            fed = max(fed, LiveStrategyDriver(context).warmup(history))
        self._refresh_session_slots()

        # Seen progress must describe exactly what the rebuilt window holds;
        # never carry stale keys forward and never invent a candleCount.
        symbols = {b.symbol for b in aligned}
        for key in list(self._seen_candle_keys):
            if key[0] not in symbols:
                continue
            stamp = venue_datetime(key[2])
            if stamp is not None and stamp.date().isoformat() == today:
                self._seen_candle_keys.discard(key)
        for bar in aligned:
            self._seen_candle_keys.add(_candle_key(bar.symbol, bar.bar_size, bar.timestamp))
            self._seen_candle_stamps[bar.symbol] = bar.timestamp

        self._rebuild_pending = False
        if self._broker is not None:
            try:
                reconciliation = self.reconcile_truth()
                if reconciliation.blocks_live:
                    self._entry_block_reason = (
                        "strategy state rebuilt; broker reconciliation still blocks entries"
                    )
                else:
                    self._entry_block_reason = ""
                    self._journal.record("RECOVERY_RECONCILED", candles=fed)
            except Exception as exc:  # noqa: BLE001 - recovery must not fake readiness
                self._entry_block_reason = (
                    f"strategy state rebuilt; broker reconciliation failed: {exc}"
                )
        else:
            self._entry_block_reason = (
                "strategy state rebuilt; broker reconciliation pending before entries"
            )
        self._journal.record(
            "STRATEGY_STATE_REBUILT",
            candles=len(aligned),
            fed=fed,
            entry_blocked=bool(self._entry_block_reason),
            reason=self._entry_block_reason,
        )
        self._persist_checkpoint_now()
        return len(aligned)

    def catchup_session_candles(
        self,
        bars: Sequence[Bar],
        now_epoch: float | None = None,
        current_quote: float | None = None,
    ) -> int:
        """Feed recovered completed session candles through strategy in chronological order.

        Reconstructs the strategy state (candleCount, reference range, breakout state)
        and detects any signals generated while offline. Validates each recovered
        signal against current market conditions, expiry (SL breach, session time
        cutoff, adverse drift), and existing positions/broker state (idempotency).

        Expired signals are recorded as SIGNAL_EXPIRED with the exact reason.
        Historical bars are a state-restoration and audit path: a validated entry
        is journaled (RECOVERED_SIGNAL_VALIDATED) but never submitted as a new live
        order (RECOVERED_SIGNAL_SUPPRESSED). Only fresh ticks after recovery/READY
        may open a position. Exits that reduce an already-restored position still
        flow through the normal pipeline.
        """
        from execution.recovery import VENUE_TZ, evaluate_recovered_signal

        now_ts = now_epoch if now_epoch is not None else time.time()
        now_dt = datetime.fromtimestamp(now_ts, VENUE_TZ)
        replayed = 0

        # One session-alignment rule for live, replay, catchup and recovery.
        session_start = self._config.session_start or DEFAULT_SESSION_START
        valid_bars: list[Bar] = []
        for b in bars:
            if is_pre_session_candle(b.timestamp, session_start):
                self._journal.record(
                    "CANDLE_PREMARKET_SKIPPED",
                    symbol=b.symbol,
                    timestamp=b.timestamp,
                    session_start=session_start,
                )
                continue
            valid_bars.append(b)

        sorted_bars = sorted(
            valid_bars,
            key=lambda b: (parse_iso_epoch(b.timestamp), str(b.timestamp), b.symbol),
        )
        if not self._rebuild_pending:
            misalignment = self._interval_alignment_reason(
                [(b.symbol, b.timestamp) for b in sorted_bars]
            )
            if misalignment:
                self._rebuild_pending = True
                self._journal.record(
                    "CATCHUP_INTERVAL_MISALIGNED",
                    reason=misalignment,
                )
        if self._rebuild_pending:
            return self._rebuild_from_session_history(sorted_bars)
        for idx, bar in enumerate(sorted_bars):
            c_key = _candle_key(bar.symbol, bar.bar_size, bar.timestamp)
            last_ts = self._seen_candle_stamps.get(bar.symbol)
            if (last_ts is not None and is_older_or_equal(bar.timestamp, last_ts)) or (
                c_key in self._seen_candle_keys
            ):
                self._journal.record(
                    "CANDLE_DUPLICATE_SKIPPED",
                    symbol=bar.symbol,
                    timestamp=bar.timestamp,
                    source="session_catchup",
                )
                continue
            self._seen_candle_stamps[bar.symbol] = bar.timestamp
            self._seen_candle_keys.add(c_key)
            self._note_session_slot(bar.symbol, bar.timestamp)

            event = CandleEvent(
                symbol=bar.symbol,
                timestamp=bar.timestamp,
                seq=idx + 1,
                source="session_recovery",
                open=bar.open,
                high=bar.high,
                low=bar.low,
                close=bar.close,
                volume=bar.volume,
                timeframe=bar.bar_size,
                is_closed=True,
            )

            regime = self._regime.update(event.close, float(event.volume))
            self._working_memory.regime = regime.value

            for context in self._contexts.values():
                try:
                    driver = LiveStrategyDriver(context)
                    signal = driver.on_candle(event)
                except Exception as exc:
                    self._journal.record(
                        "STRATEGY_ERROR", strategy_id=context.strategy_id, reason=str(exc)
                    )
                    continue

                if signal is None:
                    continue

                self._journal.record(
                    "RECOVERED_SIGNAL_DETECTED",
                    strategy_id=signal.strategy_id,
                    signal_id=signal.signal_id,
                    side=str(getattr(signal, "side", "") or ""),
                    candle_timestamp=bar.timestamp,
                )

                subsequent = sorted_bars[idx + 1 :]
                existing_pos: tuple[Any, ...] = ()
                existing_ord: tuple[Any, ...] = ()
                if self._broker is not None:
                    with suppress(Exception):
                        existing_pos = tuple(self._broker.positions() or ())
                    with suppress(Exception):
                        existing_ord = tuple(self._broker.open_orders() or ())

                is_valid, expiry_reason = evaluate_recovered_signal(
                    signal,
                    now_dt=now_dt,
                    current_quote=current_quote,
                    subsequent_bars=subsequent,
                    existing_positions=existing_pos,
                    existing_orders=existing_ord,
                )

                if not is_valid:
                    self._journal.record(
                        "SIGNAL_EXPIRED",
                        strategy_id=signal.strategy_id,
                        signal_id=signal.signal_id,
                        side=signal.side,
                        price=signal.price,
                        stop_loss=signal.stop_loss,
                        candle_timestamp=bar.timestamp,
                        reason=expiry_reason,
                    )
                    continue

                self._journal.record(
                    "RECOVERED_SIGNAL_VALIDATED",
                    strategy_id=signal.strategy_id,
                    signal_id=signal.signal_id,
                    side=signal.side,
                    price=signal.price,
                )
                self._working_memory.note_signal(signal.signal_id, signal.side)
                ledger_qty, _, _ = self._ledger.strategy_state_for(signal.symbol)
                raw_side = str(getattr(signal, "side", "")).upper()
                is_exit = (
                    (raw_side == "CLOSE" and ledger_qty != 0)
                    or (raw_side == "SELL" and ledger_qty > 0)
                    or (raw_side == "BUY" and ledger_qty < 0)
                )
                if not is_exit:
                    # Historical bars restore state and audit would-be signals;
                    # they never become new live orders. Entries are only taken
                    # from fresh post-recovery ticks, after the session is READY
                    # and broker reconciliation has cleared.
                    self._journal.record(
                        "RECOVERED_SIGNAL_SUPPRESSED",
                        strategy_id=signal.strategy_id,
                        signal_id=signal.signal_id,
                        side=signal.side,
                        candle_timestamp=bar.timestamp,
                        reason="historical entry is not re-submitted as a live order",
                    )
                    continue
                try:
                    self._handle_signal(context, signal, now_ts)
                except Exception as exc:
                    self._journal.record(
                        "STRATEGY_ERROR", strategy_id=context.strategy_id, reason=str(exc)
                    )

            if self._broker is not None:
                self._broker.on_market_price(bar.symbol, bar.close, bar.timestamp)
            replayed += 1

        self._journal.record(
            "SESSION_RECOVERY_COMPLETED",
            replayed_candles=replayed,
            symbols=list({b.symbol for b in sorted_bars}),
        )
        return replayed

    def arm(self, reason: str = "") -> LiveArm:
        """Explicit live arming: DISARMED → ARMING → ARMED. Journaled.

        Arming never starts order flow by itself (that needs RUNNING +
        per-signal risk approval); it only *permits* LIVE submissions.
        Paper/sandbox sessions ignore arming entirely.
        """
        self._armed = arm_transition(self._armed, LiveArm.ARMING)
        self._armed = arm_transition(self._armed, LiveArm.ARMED)
        self._journal.record("LIVE_ARMED", reason=reason)
        return self._armed

    def disarm(self, reason: str = "") -> LiveArm:
        """Release arming from any armed state. Journaled.

        Takes the dispatch lock: when this returns, any in-flight pre-order
        check has finished and no NEW check can pass (it re-reads
        ``_armed`` under the same lock). This is what makes
        "disarm BEFORE timer shutdown" a hard guarantee rather than a
        race the tick thread happens to lose.
        """
        with self._dispatch_lock:
            if self._armed != LiveArm.DISARMED:
                self._armed = arm_transition(self._armed, LiveArm.DISARMED)
                self._journal.record("LIVE_DISARMED", reason=reason)
            if self._meta_candidates:
                cleared = len(self._meta_candidates)
                self._meta_candidates.clear()
                self._journal.record("META_CANDIDATES_CLEARED", reason=reason, count=cleared)
        return self._armed

    @property
    def armed(self) -> LiveArm:
        return self._armed

    def stop(self, disconnect_broker: bool = False) -> None:
        # Disarm FIRST, unconditionally: a direct session.stop() (teardown,
        # build-failure path) must never leave an armed session behind.
        # The service stops its timer only after every disarm has landed.
        with suppress(Exception):
            self.disarm("stop")
        with suppress(Exception):
            self._lifecycle.transition(LifecycleState.STOPPING, reason="stop requested")
        if disconnect_broker:
            with suppress(Exception):
                if self._broker is not None:
                    self._broker.disconnect()
        with suppress(Exception):
            self._lifecycle.transition(LifecycleState.STOPPED, reason="stopped")

    # ── introspection (UI/ops consume these; UI never touches the broker) ──

    def state(self) -> dict[str, Any]:
        """Full runtime snapshot for operations/UI. No broker handles inside.

        Covers mode, broker identity/health, account environment, connection,
        strategies, positions, orders, fills, PnL, risk, reconciliation,
        latency and lifecycle. Secrets never appear (account ids only).
        """
        broker = self._broker
        broker_state: dict[str, Any] = {"connected": False}
        fills = 0
        if broker is not None:
            healthy, reason = broker.health()
            fills = len(getattr(broker, "fills", ()))
            try:
                account = broker.account()
            except Exception:
                account = {}
            broker_state = {
                "connected": healthy,
                "reason": reason,
                "name": broker.name,
                "mode": self._mode.value,
                "account_id": str(account.get("account_id", "")),
                "environment": str(account.get("environment", account.get("mode", ""))),
                "fills": fills,
                "broker_calls": self._broker_calls,
                "stream_errors": self._broker_stream_errors,
            }
        kinds: dict[str, int] = {}
        for entry in self._journal.entries:
            kinds[entry.kind] = kinds.get(entry.kind, 0) + 1
        marks = {p.symbol: p.avg_price for p in self._ledger.all_positions()}
        snapshot = self._ledger.snapshot(marks)
        stream_health: dict[str, Any] = {"supported": False}
        if broker is not None:
            stream_fn: Any = getattr(broker, "order_stream_health", None)
            if callable(stream_fn):
                try:
                    stream_result: Any = stream_fn()
                    stream_ok, stream_reason = bool(stream_result[0]), str(stream_result[1])
                    stream_health = {
                        "supported": True,
                        "connected": bool(stream_ok),
                        "reason": str(stream_reason),
                    }
                except Exception as exc:
                    stream_health = {"supported": True, "connected": False, "reason": str(exc)}
        return {
            "mode": self._mode.value,
            "armed": self._armed.value,
            "lifecycle": self._lifecycle.state.value,
            "strategies": {
                key: {
                    "lifecycle": ctx.lifecycle.state.value,
                    "event_seq": ctx.event_seq,
                    "signals": ctx.signal_seq,
                }
                for key, ctx in self._contexts.items()
            },
            "broker": broker_state,
            "risk": {"kill_halted": self._risk.kill_switch.is_halted()},
            "positions": [
                {"symbol": p.symbol, "quantity": p.quantity, "avg_price": p.avg_price}
                for p in self._ledger.all_positions()
            ],
            "orders": {
                "open": len(self._engine.open_orders()),
                "total": len(self._engine._orders),
            },
            "fills": fills,
            "pnl": snapshot.day_pnl,
            "journal": kinds,
            "reconciliation": {"blocks_live": self._reconciliation.blocks_live},
            "recovery": {
                "entry_block_reason": self._entry_block_reason,
                "consistency": dict(self._recovery_consistency),
                "rebuild_pending": self._rebuild_pending,
            },
            "uncertain_orders": list(self._uncertain_orders.values()),
            "order_stream": stream_health,
            "stop_protection": {
                symbol: {
                    "stop_price": prot.get("stop_price"),
                    "quantity": prot.get("quantity"),
                    "state": prot.get("state"),
                }
                for symbol, prot in self._stop_protection.items()
            },
            "sl_attention": sorted(self._sl_attention),
            "sl_links": {k: dict(v) for k, v in self._sl_links.items()},
            "strategy_positions": {
                sym: {sid: dict(st) for sid, st in book.items()}
                for sym, book in self._strategy_positions.items()
            },
            "pending_strategy_attributions": {
                k: dict(v) for k, v in self._pending_strategy_attributions.items()
            },
            "unresolved_prior_day": {k: dict(v) for k, v in self._unresolved_prior_day.items()},
            "order_audit": self._order_audit.export_state(),
            "incomplete_confirmations": dict(self._incomplete_confirmations),
            "safety": self.safety_snapshot().to_dict(),
            "latency": {stage: self._latency.summary(stage) for stage in self._latency.stages()},
        }

    def safety_snapshot(self) -> SafetySnapshot:
        """Full point-in-time trading safety snapshot per Phase 1 spec."""
        broker = self._broker
        broker_connected = False
        broker_name = broker.name if broker else ""
        broker_env = self._mode.value.lower()
        broker_health_reason = ""
        if broker is not None:
            healthy, reason = broker.health()
            broker_connected = healthy
            broker_health_reason = reason
        gates = self._config.gates
        rec = self._reconciliation
        verdict = rec.verdict()
        marks = {p.symbol: p.avg_price for p in self._ledger.all_positions()}
        snapshot = self._ledger.snapshot(marks)
        capital_valid = snapshot.available_capital > 0 and snapshot.equity > 0
        base = build_safety_snapshot(
            kill_switch_engaged=self._kill_switch.is_halted(),
            kill_switch_reason=self._kill_switch.state().reason,
            kill_switch_level=self._kill_switch.state().level,
            gates_live_trading_enabled=gates.live_trading_enabled,
            gates_broker_live_enabled=gates.broker_live_enabled,
            gates_account_confirmed=gates.account_confirmed,
            gates_risk_limits_valid=gates.risk_limits_valid,
            gates_kill_switch_off=gates.kill_switch_off,
            broker_connected=broker_connected,
            broker_name=broker_name,
            broker_environment=broker_env,
            broker_health_reason=broker_health_reason,
            reconciliation_healthy=not rec.blocks_live,
            reconciliation_status=verdict.status.value,
            reconciliation_reasons=verdict.reasons,
            risk_ready=not self._kill_switch.is_halted() and broker_connected,
            capital_valid=capital_valid,
            last_risk_denial_reason=self._last_risk_denial_reason,
            sl_tracker=self._sl_tracker,
            armed=self._armed.value,
            session_lifecycle=self._lifecycle.state.value,
            last_block_reason=self._last_block_reason,
        )
        return self._recovery.build_snapshot(base)

    @property
    def recovery(self) -> RecoveryCoordinator:
        return self._recovery

    @property
    def sl_tracker(self) -> SlProtectionTracker:
        return self._sl_tracker

    @property
    def kill_switch(self) -> KillSwitch:
        return self._kill_switch

    @property
    def risk_policy(self) -> RiskPolicy:
        return self._risk.policy

    @property
    def mode(self) -> ExecutionMode:
        return self._mode

    @property
    def journal(self) -> ExecutionJournal:
        return self._journal

    @property
    def latency(self) -> LatencyTracker:
        return self._latency

    @property
    def ledger(self) -> PositionLedger:
        return self._ledger

    @property
    def engine(self) -> ExecutionEngine:
        return self._engine

    @property
    def recorder(self) -> LiveEventRecorder:
        return self._recorder

    @property
    def reconciliation(self) -> ReconciliationState:
        return self._reconciliation

    @property
    def uncertain_orders(self) -> dict[str, dict[str, str]]:
        """Copy of unresolved UNKNOWN orders awaiting broker confirmation."""
        return {k: dict(v) for k, v in self._uncertain_orders.items()}

    def _resolve_session_account_id(self) -> str:
        if self._account_id:
            return self._account_id
        acct = str(getattr(self._broker, "account_id", "") or "").strip()
        if acct:
            self._account_id = acct
        return self._account_id

    def _find_matching_order_row(
        self, tracked: BrokerOrder, rows: Sequence[dict[str, Any]], known_cids: Sequence[str]
    ) -> dict[str, Any] | None:
        cid = tracked.client_order_id
        bid = str(tracked.broker_order_id or "").strip()
        for row in rows:
            row_cid = str(row.get("client_order_id", "") or "").strip()
            if not row_cid and row.get("order_tag"):
                row_cid = from_broker_tag(row.get("order_tag"), known_cids)
            row_bid = str(row.get("broker_order_id", "") or "").strip()
            if row_cid == cid or (bid and row_bid == bid):
                return row
        return None

    def _matching_trades_for_order(
        self, tracked: BrokerOrder, trades: Sequence[dict[str, Any]], known_cids: Sequence[str]
    ) -> list[dict[str, Any]]:
        cid = tracked.client_order_id
        bid = str(tracked.broker_order_id or "").strip()
        matched: list[dict[str, Any]] = []
        for tr in trades:
            tr_cid = str(tr.get("client_order_id", "") or "").strip()
            if not tr_cid and tr.get("order_tag"):
                tr_cid = from_broker_tag(tr.get("order_tag"), known_cids)
            tr_bid = str(tr.get("broker_order_id", "") or "").strip()
            if tr_cid == cid or (bid and tr_bid == bid):
                matched.append(tr)
        return matched

    def _update_sl_after_unknown(
        self,
        sl_sym: str,
        target_status: str,
        raw_o: dict[str, Any],
        cid: str,
        updated_ord: BrokerOrder,
    ) -> None:
        if target_status == OrderState.ACKNOWLEDGED.value:
            prot = self._stop_protection.get(sl_sym)
            if prot is not None:
                prot["state"] = "WORKING"
                bid = str(raw_o.get("broker_order_id", "") or "")
                if bid:
                    prot["broker_order_id"] = bid
            self._sl_attention.discard(sl_sym)
            eid = self._entry_intents.get(sl_sym, "")
            if eid:
                with suppress(Exception):
                    broker_sl_id = str(
                        raw_o.get("broker_order_id") or updated_ord.broker_order_id or cid
                    )
                    self._sl_tracker.confirm_sl(eid, broker_sl_id)
        elif target_status in (
            OrderState.REJECTED.value,
            OrderState.CANCELLED.value,
            OrderState.EXPIRED.value,
        ):
            prot = self._stop_protection.get(sl_sym)
            if prot is not None:
                prot["state"] = "FAILED"
            self._sl_attention.add(sl_sym)
            eid = self._entry_intents.get(sl_sym, "")
            if eid:
                with suppress(Exception):
                    self._sl_tracker.mark_protection_failed(
                        eid, reason=f"SL {target_status.lower()} on broker"
                    )

    def _reconcile_unknown_orders(
        self,
        scoped_orders_raw: Sequence[dict[str, Any]],
        scoped_trades_raw: Sequence[dict[str, Any]],
    ) -> None:
        """Resolve UNKNOWN orders against both order book and trade book."""
        unknown_orders = [o for o in self._engine.open_orders() if o.state == OrderState.UNKNOWN]
        if not unknown_orders:
            self._uncertain_orders.clear()
            return
        known_cids = tuple(self._engine._orders.keys())
        for tracked in unknown_orders:
            cid = tracked.client_order_id
            raw_o = self._find_matching_order_row(tracked, scoped_orders_raw, known_cids)
            matching_trades = self._matching_trades_for_order(
                tracked, scoped_trades_raw, known_cids
            )
            if raw_o is None and not matching_trades:
                reason = (
                    tracked.reason or "broker order book and trade book show no confirmed match"
                )
                self._uncertain_orders[cid] = {
                    "client_order_id": cid,
                    "symbol": tracked.symbol,
                    "side": tracked.side,
                    "quantity": f"{tracked.quantity:g}",
                    "reason": reason,
                    "message": (
                        f"ऑर्डर की पुष्टि बाकी — {cid}: broker order book व trade book "
                        f"दोनों में पहचान पक्की नहीं हुई ({reason})"
                    ),
                }
                self._journal.record(
                    "ORDER_UNCERTAIN_UNRESOLVED", client_order_id=cid, reason=reason
                )
                continue
            status = (
                str(raw_o.get("status", "ACKNOWLEDGED")).upper() if raw_o is not None else "FILLED"
            )
            target_status = _reconciled_order_state(status)
            if matching_trades or (
                target_status == OrderState.FILLED.value
                and raw_o is not None
                and float(raw_o.get("traded_price", 0.0) or 0.0) > 0.0
                and float(raw_o.get("filled_quantity", raw_o.get("filled_qty", 0.0)) or 0.0) > 0.0
            ):
                with suppress(Exception):
                    ack_ord = self._engine.reconcile(
                        cid,
                        OrderState.ACKNOWLEDGED.value,
                        reason="proven on broker order/trade book",
                    )
                    if matching_trades:
                        for tr in matching_trades:
                            fid = _build_broker_fill_id(tr, source="trade")
                            qty = float(tr.get("quantity", 0.0) or 0.0)
                            price = float(tr.get("price", 0.0) or 0.0)
                            if qty <= 0.0 or price <= 0.0:
                                continue
                            latest = self._engine.get(cid) or ack_ord
                            if latest.state in TERMINAL_STATES:
                                break
                            fill_obj = Fill(
                                client_order_id=cid,
                                broker_order_id=str(
                                    tr.get("broker_order_id") or ack_ord.broker_order_id or ""
                                )
                                or None,
                                symbol=str(tr.get("symbol") or tracked.symbol),
                                side=str(tr.get("side") or tracked.side),
                                fill_qty=qty,
                                fill_price=price,
                                commission=0.0,
                                timestamp=str(tr.get("timestamp") or ""),
                                partial=(latest.filled_qty + qty) < float(latest.quantity or 0.0),
                            )
                            self._apply_fill(latest, fill_obj, fill_id=fid)
                    elif raw_o is not None:
                        fid = _build_broker_fill_id(raw_o, source="order")
                        qty = float(
                            raw_o.get("filled_quantity", raw_o.get("filled_qty", 0.0)) or 0.0
                        )
                        price = float(raw_o.get("traded_price", 0.0) or 0.0)
                        latest = self._engine.get(cid) or ack_ord
                        if latest.state not in TERMINAL_STATES and qty > 0.0 and price > 0.0:
                            fill_obj = Fill(
                                client_order_id=cid,
                                broker_order_id=str(raw_o.get("broker_order_id") or "") or None,
                                symbol=self._canonical_symbol(
                                    str(raw_o.get("symbol") or tracked.symbol)
                                ),
                                side=tracked.side,
                                fill_qty=qty,
                                fill_price=price,
                                commission=0.0,
                                timestamp=str(raw_o.get("order_date_time") or ""),
                                partial=qty < float(latest.quantity or 0.0),
                            )
                            self._apply_fill(latest, fill_obj, fill_id=fid)
                    if target_status in (
                        OrderState.CANCELLED.value,
                        OrderState.REJECTED.value,
                        OrderState.EXPIRED.value,
                    ):
                        latest = self._engine.get(cid)
                        if latest is not None and latest.state not in TERMINAL_STATES:
                            self._engine.reconcile(
                                cid,
                                target_status,
                                reason=f"reconciled terminal {target_status.lower()}",
                            )
                    self._uncertain_orders.pop(cid, None)
                    if cid.startswith("sl:") and raw_o is not None:
                        latest = self._engine.get(cid) or ack_ord
                        self._update_sl_after_unknown(
                            self._canonical_symbol(tracked.symbol),
                            latest.state.value,
                            raw_o,
                            cid,
                            latest,
                        )
                continue
            with suppress(Exception):
                assert raw_o is not None
                updated_ord = self._engine.reconcile(
                    cid,
                    target_status,
                    broker_filled_qty=float(
                        raw_o.get("filled_quantity", raw_o.get("filled_qty", 0.0)) or 0.0
                    ),
                    reason="reconciled from broker open orders",
                )
                self._uncertain_orders.pop(cid, None)
                if cid.startswith("sl:"):
                    self._update_sl_after_unknown(
                        self._canonical_symbol(tracked.symbol),
                        target_status,
                        raw_o,
                        cid,
                        updated_ord,
                    )

    def _reconcile_tracked_tradebook_fills(
        self,
        scoped_trades_raw: Sequence[dict[str, Any]],
        scoped_orders_raw: Sequence[dict[str, Any]] = (),
    ) -> bool:
        """Apply missed tradebook/order fills for tracked open OR terminal orders once."""
        mutated = False
        known_cids = tuple(self._engine._orders.keys())
        by_bid = {
            str(o.broker_order_id).strip(): o
            for o in self._engine._orders.values()
            if o.broker_order_id
        }
        order_row_by_cid: dict[str, dict[str, Any]] = {}
        order_row_by_bid: dict[str, dict[str, Any]] = {}
        for row in scoped_orders_raw:
            rcid = str(row.get("client_order_id", "") or "").strip()
            rbid = str(row.get("broker_order_id", "") or "").strip()
            if rcid:
                order_row_by_cid[rcid] = row
            if rbid:
                order_row_by_bid[rbid] = row

        seen_ids = self._recorded_fill_ids | set(self._ledger.export_seen_fill_ids())
        today_str = ist_session_date()
        ordered_trades = [
            tr
            for _, tr in sorted(
                ((_trade_sort_key(tr, idx), tr) for idx, tr in enumerate(scoped_trades_raw)),
                key=lambda pair: pair[0],
            )
        ]
        for tr in ordered_trades:
            fid = _build_broker_fill_id(tr, source="trade")
            if not fid or fid in seen_ids or fid in self._recorded_fill_ids:
                continue
            tr_date = _parse_broker_timestamp_date(
                tr.get("timestamp") or tr.get("orderDateTime") or tr.get("order_date_time")
            )
            cid = str(tr.get("client_order_id", "") or "").strip()
            if not cid and tr.get("order_tag"):
                cid = from_broker_tag(tr.get("order_tag"), known_cids)
            bid = str(tr.get("broker_order_id", "") or "").strip()
            tracked = self._engine.get(cid) if cid else None
            if tracked is None and bid:
                tracked = by_bid.get(bid)
            if tracked is None or tracked.state == OrderState.UNKNOWN:
                continue
            if tr_date and tr_date != today_str and tracked.session_date != tr_date:
                continue
            # Refresh latest tracked view in engine across multiple fills for one order
            tracked = self._engine.get(tracked.client_order_id) or tracked
            if tracked.state == OrderState.REJECTED:
                continue
            qty = float(tr.get("quantity", 0.0) or 0.0)
            price = float(tr.get("price", 0.0) or 0.0)
            if qty <= 0.0 or price <= 0.0:
                continue
            order_row = order_row_by_cid.get(tracked.client_order_id) or (
                order_row_by_bid.get(str(tracked.broker_order_id or "").strip())
                if tracked.broker_order_id
                else None
            )
            if order_row is not None:
                broker_cum = float(
                    order_row.get("filled_quantity", order_row.get("filled_qty", 0.0)) or 0.0
                )
                if broker_cum > 0.0 and tracked.filled_qty >= broker_cum - 1e-9:
                    # WS / OnOrders already folded this cumulative fill qty.
                    self._recorded_fill_ids.add(fid)
                    self._ledger.restore_seen_fill_ids(self._recorded_fill_ids)
                    seen_ids.add(fid)
                    continue
                if broker_cum > 0.0 and tracked.filled_qty + qty > broker_cum + 1e-9:
                    qty = max(0.0, broker_cum - tracked.filled_qty)
                    if qty <= 1e-9:
                        self._recorded_fill_ids.add(fid)
                        self._ledger.restore_seen_fill_ids(self._recorded_fill_ids)
                        seen_ids.add(fid)
                        continue
            if tracked.filled_qty + qty > float(tracked.quantity or 0.0) + 1e-9:
                continue
            is_partial = (tracked.filled_qty + qty) < float(tracked.quantity or 0.0) - 1e-9
            if order_row is not None and str(order_row.get("status", "")).upper() in (
                "CANCELLED",
                "CANCELED",
                "EXPIRED",
            ):
                is_partial = True
            fill_obj = Fill(
                client_order_id=tracked.client_order_id,
                broker_order_id=bid or tracked.broker_order_id,
                symbol=str(tr.get("symbol") or tracked.symbol),
                side=str(tr.get("side") or tracked.side),
                fill_qty=qty,
                fill_price=price,
                commission=0.0,
                timestamp=str(tr.get("timestamp") or ""),
                partial=is_partial,
            )
            if tracked.state in TERMINAL_STATES:
                if self._apply_terminal_fill(tracked, fill_obj, fill_id=fid) is not None:
                    mutated = True
            else:
                self._apply_fill(tracked, fill_obj, fill_id=fid)
                mutated = True
            seen_ids.add(fid)

        # Fallback: orderBook shows partial/filled qty not reflected via tradebook or WS
        for tracked in tuple(self._engine._orders.values()):
            if tracked.state in (OrderState.UNKNOWN, OrderState.REJECTED):
                continue
            row = order_row_by_cid.get(tracked.client_order_id) or (
                order_row_by_bid.get(str(tracked.broker_order_id or "").strip())
                if tracked.broker_order_id
                else None
            )
            if row is None:
                continue
            broker_cum = float(row.get("filled_quantity", row.get("filled_qty", 0.0)) or 0.0)
            traded_price = float(row.get("traded_price", 0.0) or 0.0)
            missing_qty = broker_cum - float(tracked.filled_qty or 0.0)
            if missing_qty <= 1e-9 or traded_price <= 0.0:
                continue
            if broker_cum > float(tracked.quantity or 0.0) + 1e-9:
                continue
            fid = (
                f"order:{row.get('broker_order_id') or tracked.client_order_id}:cum_{broker_cum:g}"
            )
            if fid in seen_ids or fid in self._recorded_fill_ids:
                continue
            row_status = str(row.get("status", "") or "").upper()
            is_partial = row_status in ("CANCELLED", "CANCELED", "EXPIRED") or (
                broker_cum < float(tracked.quantity or 0.0) - 1e-9
            )
            fill_obj = Fill(
                client_order_id=tracked.client_order_id,
                broker_order_id=str(row.get("broker_order_id") or tracked.broker_order_id or "")
                or None,
                symbol=self._canonical_symbol(str(row.get("symbol") or tracked.symbol)),
                side=tracked.side,
                fill_qty=missing_qty,
                fill_price=traded_price,
                commission=0.0,
                timestamp=str(row.get("order_date_time") or ""),
                partial=is_partial,
            )
            if tracked.state in TERMINAL_STATES:
                if self._apply_terminal_fill(tracked, fill_obj, fill_id=fid) is not None:
                    mutated = True
            else:
                self._apply_fill(tracked, fill_obj, fill_id=fid)
                mutated = True
            seen_ids.add(fid)
        return mutated

    def _reconcile_manual_exits(
        self,
        scoped_positions: Sequence[dict[str, Any]],
        scoped_orders_raw: Sequence[dict[str, Any]],
        scoped_trades_raw: Sequence[dict[str, Any]],
    ) -> bool:
        """Fold confirmed external/manual exit fills once by broker fill identity."""
        mutated = False
        broker_qty_by_sym: dict[str, float] = {}
        for pos in scoped_positions:
            sym = self._canonical_symbol(str(pos.get("symbol", "") or ""))
            if sym:
                broker_qty_by_sym[sym] = broker_qty_by_sym.get(sym, 0.0) + float(
                    pos.get("quantity", 0.0) or 0.0
                )

        known_cids = set(self._engine._orders.keys()) | set(self._sl_links.keys())
        known_bids = {
            str(o.broker_order_id).strip()
            for o in self._engine._orders.values()
            if o.broker_order_id
        } | {
            str(linfo.get("broker_order_id") or "").strip()
            for linfo in self._sl_links.values()
            if linfo.get("broker_order_id")
        }
        seen_ids = self._recorded_fill_ids | set(self._ledger.export_seen_fill_ids())
        today_str = ist_session_date()

        candidates: list[tuple[tuple[str, str, int], str, dict[str, Any], Fill]] = []
        if scoped_trades_raw:
            for idx, tr in enumerate(scoped_trades_raw):
                tr_date = _parse_broker_timestamp_date(
                    tr.get("timestamp") or tr.get("orderDateTime") or tr.get("order_date_time")
                )
                if tr_date and tr_date != today_str:
                    sym_cand = self._canonical_symbol(str(tr.get("symbol", "") or ""))
                    if f"pos:{sym_cand}" not in self._unresolved_prior_day:
                        continue
                cid = str(tr.get("client_order_id", "") or "").strip()
                if not cid and tr.get("order_tag"):
                    cid = from_broker_tag(tr.get("order_tag"), known_cids)
                bid = str(tr.get("broker_order_id", "") or "").strip()
                if (cid and cid in known_cids) or (bid and bid in known_bids):
                    continue
                qty = float(tr.get("quantity", 0.0) or 0.0)
                price = float(tr.get("price", 0.0) or 0.0)
                if qty <= 0.0 or price <= 0.0:
                    continue
                fid = _build_broker_fill_id(tr, source="trade")
                if not fid or fid in seen_ids:
                    continue
                sym = self._canonical_symbol(str(tr.get("symbol", "") or ""))
                side = str(tr.get("side", "") or "").upper()
                if not sym or side not in ("BUY", "SELL"):
                    continue
                candidates.append(
                    (
                        _trade_sort_key(tr, idx),
                        fid,
                        tr,
                        Fill(
                            client_order_id=cid or str(tr.get("order_tag") or bid or fid),
                            broker_order_id=bid or None,
                            symbol=sym,
                            side=side,
                            fill_qty=qty,
                            fill_price=price,
                            commission=0.0,
                            timestamp=str(tr.get("timestamp") or ""),
                            partial=False,
                        ),
                    )
                )
        else:
            for idx, row in enumerate(scoped_orders_raw):
                status = str(row.get("status", "") or "").upper()
                if status not in ("FILLED", "TRADED", "COMPLETE"):
                    continue
                row_date = _parse_broker_timestamp_date(row.get("order_date_time"))
                if row_date and row_date != today_str:
                    sym_cand = self._canonical_symbol(str(row.get("symbol", "") or ""))
                    if f"pos:{sym_cand}" not in self._unresolved_prior_day:
                        continue
                cid = str(row.get("client_order_id", "") or "").strip()
                if not cid and row.get("order_tag"):
                    cid = from_broker_tag(row.get("order_tag"), known_cids)
                bid = str(row.get("broker_order_id", "") or "").strip()
                if (cid and cid in known_cids) or (bid and bid in known_bids):
                    continue
                qty = float(row.get("filled_quantity", row.get("filled_qty", 0.0)) or 0.0)
                price = float(row.get("traded_price", 0.0) or 0.0)
                if qty <= 0.0 or price <= 0.0:
                    continue
                fid = _build_broker_fill_id(row, source="order")
                if not fid or fid in seen_ids:
                    continue
                sym = self._canonical_symbol(str(row.get("symbol", "") or ""))
                raw_side = row.get("side")
                is_buy = raw_side == 1 or str(raw_side or "").upper() in ("1", "BUY")
                side = "BUY" if is_buy else "SELL"
                if not sym:
                    continue
                candidates.append(
                    (
                        _trade_sort_key(row, idx),
                        fid,
                        row,
                        Fill(
                            client_order_id=cid or str(row.get("order_tag") or bid or fid),
                            broker_order_id=bid or None,
                            symbol=sym,
                            side=side,
                            fill_qty=qty,
                            fill_price=price,
                            commission=0.0,
                            timestamp=str(row.get("order_date_time") or ""),
                            partial=False,
                        ),
                    )
                )

        candidates.sort(key=lambda item: item[0])
        for _sk, fid, row, ext_fill in candidates:
            if fid in self._recorded_fill_ids or fid in self._ledger.export_seen_fill_ids():
                continue
            sym = ext_fill.symbol
            local_pos = self._ledger.position(sym)
            if local_pos.flat:
                continue
            delta = ext_fill.fill_qty if ext_fill.side == "BUY" else -ext_fill.fill_qty
            if (local_pos.quantity > 0 and delta >= 0) or (local_pos.quantity < 0 and delta <= 0):
                continue
            if ext_fill.fill_qty > abs(local_pos.quantity) + 1e-9:
                continue
            broker_qty = broker_qty_by_sym.get(sym, 0.0)
            if (
                abs((local_pos.quantity + delta) - broker_qty)
                > abs(local_pos.quantity - broker_qty) + 1e-9
            ):
                continue
            open_strats = self._open_strategies_on_symbol(sym)
            tag_owner = ""
            raw_ext_cid = str(ext_fill.client_order_id or "")
            raw_ext_tag = str(row.get("order_tag") or "")
            for candidate_sid in open_strats:
                if raw_ext_cid.startswith(f"{candidate_sid}:") or raw_ext_tag.startswith(
                    f"{candidate_sid}:"
                ):
                    tag_owner = candidate_sid
                    break
            ambiguous_multi_strategy = len(open_strats) >= 2 and not tag_owner
            new_pos = self._ledger.apply_fill(ext_fill, fill_id=fid)
            self._recorded_fill_ids.add(fid)
            mutated = True
            qty, side_str, entry = self._ledger.strategy_state_for(sym)
            self._working_memory.position_qty = qty
            if ambiguous_multi_strategy:
                self._pending_strategy_attributions[sym] = {
                    "symbol": sym,
                    "open_strategies": list(open_strats),
                    "account_qty": str(new_pos.quantity),
                    "unattributed_exit_qty": str(ext_fill.fill_qty),
                    "exit_price": str(ext_fill.fill_price),
                    "message": (
                        f"{sym}: दो रणनीतियाँ ({', '.join(open_strats)}) सक्रिय हैं और "
                        f"बाहरी एग्ज़िट ({ext_fill.fill_qty:g}) का मालिक स्पष्ट नहीं — "
                        f"खाते की वास्तविक मात्रा {new_pos.quantity:g}, रणनीति मिलान लंबित"
                    ),
                }
                self._journal.record(
                    "STRATEGY_ATTRIBUTION_PENDING",
                    symbol=sym,
                    open_strategies=list(open_strats),
                    account_qty=new_pos.quantity,
                    exit_qty=ext_fill.fill_qty,
                )
            elif len(open_strats) == 1 or tag_owner:
                owner_sid = tag_owner or open_strats[0]
                self._update_strategy_ledger(
                    sym, owner_sid, ext_fill.side, ext_fill.fill_qty, ext_fill.fill_price
                )
            if side_str is None:
                if not ambiguous_multi_strategy:
                    for ctx in self._contexts.values():
                        ctx.state = StrategyState()
            else:
                if not ambiguous_multi_strategy:
                    target_strategy = tag_owner or self._strategy_of_intent(
                        self._entry_intents.get(sym, "")
                    )
                    for ctx in self._contexts.values():
                        if not target_strategy or ctx.strategy_id == target_strategy:
                            ctx.state = StrategyState.open(side_str, entry or 0.0, 0)
                prot = self._stop_protection.get(sym)
                if prot is not None:
                    prot["quantity"] = abs(new_pos.quantity)
                    if prot.get("state") in ("WORKING", "ACKNOWLEDGED", "SENT"):
                        prot["state"] = "RESIZE_NEEDED"
                        self._sl_attention.add(sym)
            self._journal.record(
                "MANUAL_BROKER_EXIT_RECORDED",
                symbol=sym,
                fill_id=fid,
                broker_order_id=ext_fill.broker_order_id or "",
                order_tag=str(row.get("order_tag") or ""),
                side=ext_fill.side,
                fill_qty=ext_fill.fill_qty,
                fill_price=ext_fill.fill_price,
                product=_normalize_product(row.get("product") or row.get("productType")),
                account_id=str(row.get("account_id") or self._resolve_session_account_id() or ""),
                realized_pnl=new_pos.realized_pnl,
                new_quantity=new_pos.quantity,
            )
        return mutated

    def _reconcile_flat_sl_cleanup(
        self, symbol: str, scoped_orders_raw: Sequence[dict[str, Any]]
    ) -> None:
        """Clean up flat SL metadata ONLY when no open local or broker SL stays unconfirmed.

        Position == 0 alone NEVER assumes a live SL order is cancelled and
        read-only reconciliation NEVER places a broker CANCEL request.
        """
        has_open_broker_sl = any(
            _symbols_equivalent(str(r.get("symbol", "") or ""), symbol)
            and str(r.get("status", "") or "").upper() not in _BROKER_CLOSED_STATUSES
            and (
                str(r.get("client_order_id", "") or "").startswith("sl:")
                or (
                    symbol in self._stop_protection
                    and bool(self._stop_protection[symbol].get("broker_order_id"))
                    and str(r.get("broker_order_id", "") or "")
                    == str(self._stop_protection[symbol].get("broker_order_id") or "")
                )
            )
            for r in scoped_orders_raw
            if isinstance(r, dict)
        )
        if has_open_broker_sl:
            prot = self._stop_protection.get(symbol)
            if prot is not None:
                prot["state"] = "LEFT_OPEN_FLAT"
            self._sl_attention.add(symbol)
            self._incomplete_confirmations[f"sl:{symbol}"] = (
                f"{symbol}: पोज़िशन 0 है, पर ब्रोकर पर SL ऑर्डर अभी भी सक्रिय (OPEN) है — "
                "कैंसल की पुष्टि बाकी"
            )
            return
        open_local_sls = [
            o
            for o in self._engine.open_orders()
            if o.intent_id.startswith("sl:") and _symbols_equivalent(o.symbol, symbol)
        ]
        if open_local_sls:
            for open_ord in open_local_sls:
                self._incomplete_confirmations[open_ord.client_order_id] = (
                    f"ऑर्डर {open_ord.client_order_id} ({symbol}): पोज़िशन 0 है, पर "
                    "ब्रोकर से SL CANCELLED/FILLED होने की पुष्टि बाकी है"
                )
            self._sl_attention.add(symbol)
            return
        self._stop_protection.pop(symbol, None)
        entry_intent = self._entry_intents.pop(symbol, None)
        if entry_intent:
            with suppress(Exception):
                self._sl_tracker.close_position(entry_intent)
        self._sl_attention.discard(symbol)
        clear_reason = "manual broker exit reconciled"
        today = self._active_trading_date or ist_session_date()
        for eng_ord in self._engine._orders.values():
            if not _symbols_equivalent(eng_ord.symbol, symbol):
                continue
            if (eng_ord.session_date or today) != today or float(eng_ord.filled_qty or 0.0) <= 0.0:
                continue
            if eng_ord.intent_id.startswith("sl:"):
                clear_reason = "protective stop filled (reconciled)"
                break
            if eng_ord.intent_id.startswith(("eod_exit_time:", "fno_exit_time:")):
                clear_reason = "EOD exit filled (reconciled)"
                break
        self._journal.record("SL_CLEARED", symbol=symbol, reason=clear_reason)

    def update_broker(self, broker: BrokerAdapter) -> None:
        """Update the underlying broker adapter (e.g. after venue re-authentication)."""
        self._broker = broker

    def _ro_broker_order_state(self, ro_broker: Any, broker_order_id: str) -> dict[str, Any] | None:
        """Read-only per-order query via ``ro_broker`` (never mutates broker)."""
        if ro_broker is None or not broker_order_id:
            return None
        query = getattr(ro_broker, "order_state", None)
        if not callable(query):
            return None
        try:
            state = query(str(broker_order_id))
        except Exception as exc:  # noqa: BLE001 - unknown, not a negative answer
            self._journal.record("SL_STATE_UNKNOWN", reason=str(exc))
            return None
        return state if isinstance(state, dict) else None

    def reconcile_truth(self, broker_view: Any | None = None) -> ReconciliationState:
        """Strictly read-only broker-vs-app reconciliation (NO BUY, SELL, or CANCEL).

        Safe to run at app open, connection return, idle checks, and before
        LIVE START. Produces one unified Positions + Orders + Verdict result.
        """
        if broker_view is None and self._config.adapter_name:
            with suppress(Exception):
                current_broker, _, _ = resolve_broker(
                    self._config.mode,
                    self._config.gates,
                    adapter_name=self._config.adapter_name,
                    connect=False,
                )
                if current_broker is not None and current_broker is not self._broker:
                    self._broker = current_broker
        target_broker = broker_view if broker_view is not None else self._broker
        if target_broker is None:
            if self._lifecycle.state == LifecycleState.RUNNING and self._mode == ExecutionMode.LIVE:
                orders = ReconciliationReport(
                    matched=False,
                    mismatches=(
                        ReconciliationMismatch(
                            kind="orders",
                            symbol_or_id="all",
                            local="missing_broker",
                            broker="no broker attached in LIVE mode",
                        ),
                    ),
                )
                self._reconciliation = ReconciliationState(orders=orders)
            return self._reconciliation

        ro_broker = _ReconcileReadOnlyView(target_broker)
        owned_symbols = set(self._known_symbols())
        sibling_symbols = {
            s
            for s in self._config.shared_account_symbols
            if not any(_symbols_equivalent(s, owned) for owned in owned_symbols)
        }
        session_account = self._resolve_session_account_id()
        session_product = self._product

        def _is_sibling_symbol(candidate_sym: str) -> bool:
            if not candidate_sym or not sibling_symbols:
                return False
            if any(_symbols_equivalent(candidate_sym, owned) for owned in owned_symbols):
                return False
            return any(_symbols_equivalent(candidate_sym, sib) for sib in sibling_symbols)

        self._in_readonly_reconcile = True
        try:
            scoped_positions: list[dict[str, Any]] = []
            scoped_orders_raw: list[dict[str, Any]] = []
            broker_open: list[str] = []
            positions = ReconciliationReport(matched=True)
            orders = ReconciliationReport(matched=True)
            any_mutated = False

            for attempt in range(2):
                start_ws = getattr(target_broker, "_order_ws_messages_received", 0)
                start_epoch = getattr(target_broker, "_account_snapshot_epoch", 0)
                try:
                    seed_fn = getattr(ro_broker, "seed_known_orders", None)
                    if callable(seed_fn):
                        known_pairs: list[tuple[str, str, str]] = [
                            (
                                o.client_order_id,
                                str(o.broker_order_id or ""),
                                o.state.value,
                            )
                            for o in self._engine._orders.values()
                        ]
                        for lcid, linfo in self._sl_links.items():
                            known_pairs.append(
                                (
                                    lcid,
                                    str(linfo.get("broker_order_id") or ""),
                                    str(linfo.get("status") or ""),
                                )
                            )
                        with suppress(Exception):
                            seed_fn(known_pairs)
                    broker_trades_raw: list[dict[str, Any]] = []
                    snapshot_reader = getattr(ro_broker, "reconciliation_snapshot", None)
                    if callable(snapshot_reader):
                        raw_snap = snapshot_reader()
                        if isinstance(raw_snap, tuple) and len(raw_snap) >= 3:
                            broker_positions, broker_orders_raw, raw_trades = (
                                raw_snap[0],
                                raw_snap[1],
                                raw_snap[2],
                            )
                            if isinstance(raw_trades, list):
                                broker_trades_raw = raw_trades
                        else:
                            broker_positions, broker_orders_raw = cast(
                                tuple[list[dict[str, Any]], list[dict[str, Any]]],
                                raw_snap,
                            )
                    else:
                        broker_positions = ro_broker.positions()
                        broker_orders_raw = ro_broker.open_orders()
                except Exception as exc:
                    self._journal.record("RECONCILE_ERROR", reason=str(exc))
                    if self._mode == ExecutionMode.LIVE:
                        orders = ReconciliationReport(
                            matched=False,
                            mismatches=(
                                ReconciliationMismatch(
                                    kind="orders",
                                    symbol_or_id="all",
                                    local="transport_error",
                                    broker=f"reconcile transport error: {exc}",
                                ),
                            ),
                        )
                        self._reconciliation = ReconciliationState(orders=orders)
                    return self._reconciliation

                scoped_positions = []
                for raw_p in broker_positions:
                    if not isinstance(raw_p, dict):
                        continue
                    raw_sym = str(raw_p.get("symbol", "") or "")
                    if _is_sibling_symbol(raw_sym):
                        continue
                    if not _row_matches_scope(
                        raw_p, session_account=session_account, session_product=session_product
                    ):
                        continue
                    qty_val = _extract_broker_qty(raw_p)
                    canon = self._canonical_symbol(raw_sym)
                    if abs(qty_val) <= 1e-9 and not any(
                        _symbols_equivalent(canon, o) for o in owned_symbols
                    ):
                        continue
                    scoped_positions.append({"symbol": canon, "quantity": qty_val})
                scoped_positions.sort(key=lambda r: str(r.get("symbol") or ""))

                if not broker_trades_raw:
                    prelim_positions = reconcile_positions(
                        tuple(self._ledger.all_positions()), scoped_positions
                    )
                    needs_trades = (
                        bool(prelim_positions.mismatches)
                        or bool(self._engine.open_orders())
                        or bool(self._unresolved_prior_day)
                    )
                    if needs_trades:
                        trades_fn = getattr(ro_broker, "trades", None)
                        if callable(trades_fn):
                            try:
                                fetched_trades = trades_fn()
                                if isinstance(fetched_trades, list):
                                    broker_trades_raw = fetched_trades
                            except NotImplementedError:
                                broker_trades_raw = []
                            except Exception as exc:
                                self._journal.record("RECONCILE_ERROR", reason=str(exc))
                                if self._mode == ExecutionMode.LIVE:
                                    orders = ReconciliationReport(
                                        matched=False,
                                        mismatches=(
                                            ReconciliationMismatch(
                                                kind="orders",
                                                symbol_or_id="all",
                                                local="transport_error",
                                                broker=f"reconcile transport error: {exc}",
                                            ),
                                        ),
                                    )
                                    self._reconciliation = ReconciliationState(orders=orders)
                                return self._reconciliation

                known_cids = (
                    set(self._engine._orders.keys())
                    | set(self._sl_links.keys())
                    | {
                        str(p.get("client_order_id") or "")
                        for p in self._stop_protection.values()
                        if p.get("client_order_id")
                    }
                )
                known_cid_tuple = tuple(known_cids)
                bid_to_cid: dict[str, str] = {
                    str(o.broker_order_id).strip(): o.client_order_id
                    for o in self._engine._orders.values()
                    if o.broker_order_id
                }
                for lcid, linfo in self._sl_links.items():
                    lbid = str(linfo.get("broker_order_id") or "").strip()
                    if lbid and lbid not in bid_to_cid:
                        bid_to_cid[lbid] = lcid

                def _resolve_row_cid(
                    row: dict[str, Any],
                    k_cids: set[str] = known_cids,
                    k_tuple: tuple[str, ...] = known_cid_tuple,
                    b_map: dict[str, str] = bid_to_cid,
                ) -> str:
                    raw_cid = str(row.get("client_order_id", "") or "").strip()
                    if raw_cid and raw_cid in k_cids:
                        return raw_cid
                    raw_tag = row.get("order_tag") or row.get("orderTag") or row.get("ordertag")
                    if raw_tag:
                        decoded = from_broker_tag(raw_tag, k_tuple)
                        if decoded and decoded in k_cids:
                            return decoded
                    raw_bid = str(row.get("broker_order_id") or row.get("id") or "").strip()
                    if raw_bid and raw_bid in b_map:
                        return b_map[raw_bid]
                    return raw_cid

                scoped_orders_raw = []
                broker_open = []
                for raw_o in broker_orders_raw:
                    if not isinstance(raw_o, dict):
                        continue
                    order_sym = str(raw_o.get("symbol", "") or "")
                    if _is_sibling_symbol(order_sym):
                        continue
                    if not _row_matches_scope(
                        raw_o, session_account=session_account, session_product=session_product
                    ):
                        continue
                    resolved_cid = _resolve_row_cid(raw_o)
                    item = dict(raw_o)
                    if resolved_cid:
                        item["client_order_id"] = resolved_cid
                    scoped_orders_raw.append(item)
                    if (
                        resolved_cid
                        and str(item.get("status", "")).upper() not in _BROKER_CLOSED_STATUSES
                    ):
                        broker_open.append(resolved_cid)

                scoped_trades_raw: list[dict[str, Any]] = []
                for raw_t in broker_trades_raw:
                    if not isinstance(raw_t, dict):
                        continue
                    trade_sym = str(raw_t.get("symbol", "") or "")
                    if _is_sibling_symbol(trade_sym):
                        continue
                    if not _row_matches_scope(
                        raw_t, session_account=session_account, session_product=session_product
                    ):
                        continue
                    t_item = dict(raw_t)
                    resolved_tcid = _resolve_row_cid(t_item)
                    if resolved_tcid:
                        t_item["client_order_id"] = resolved_tcid
                    scoped_trades_raw.append(t_item)

                self._incomplete_confirmations.clear()
                if self._reconcile_unknown_orders(scoped_orders_raw, scoped_trades_raw):
                    any_mutated = True
                if self._reconcile_tracked_tradebook_fills(scoped_trades_raw, scoped_orders_raw):
                    any_mutated = True
                if self._reconcile_manual_exits(
                    scoped_positions, scoped_orders_raw, scoped_trades_raw
                ):
                    any_mutated = True

                orders_by_cid = {
                    str(r.get("client_order_id", "") or ""): r
                    for r in scoped_orders_raw
                    if r.get("client_order_id")
                }
                orders_by_bid = {
                    str(r.get("broker_order_id", "") or ""): r
                    for r in scoped_orders_raw
                    if r.get("broker_order_id")
                }

                # Reconcile EVERY non-terminal engine order (including flat/unlinked SLs).
                for tracked in tuple(self._engine.open_orders()):
                    if tracked.state == OrderState.UNKNOWN:
                        continue
                    cid = tracked.client_order_id
                    bid = str(tracked.broker_order_id or "").strip()
                    sym = self._canonical_symbol(tracked.symbol)
                    row = orders_by_cid.get(cid) or (orders_by_bid.get(bid) if bid else None)
                    if row is None and bid and cid not in self._unresolved_prior_day:
                        state_info = self._ro_broker_order_state(ro_broker, bid)
                        if (
                            state_info is not None
                            and bool(state_info.get("listed", True))
                            and str(state_info.get("status", "") or "").upper() != "UNKNOWN"
                        ):
                            row = {
                                "client_order_id": str(state_info.get("client_order_id") or cid),
                                "broker_order_id": bid,
                                "status": str(state_info.get("status") or ""),
                                "filled_qty": float(
                                    state_info.get(
                                        "filled_qty", state_info.get("filled_quantity", 0.0)
                                    )
                                    or 0.0
                                ),
                            }
                    if row is not None:
                        v_status = str(row.get("status", "") or "").upper()
                        broker_cum = float(
                            row.get("filled_quantity", row.get("filled_qty", 0.0)) or 0.0
                        )
                        rest_trigger = (
                            row.get("trigger_price")
                            if "trigger_price" in row
                            else row.get("stopPrice")
                        )
                        rest_audit = self._order_audit.record_broker_confirmation(
                            cid,
                            broker_order_id=str(
                                row.get("broker_order_id") or tracked.broker_order_id or ""
                            ),
                            broker_status=v_status,
                            accepted_order_type=row.get("order_type") or row.get("type"),
                            accepted_trigger_price=rest_trigger,
                            accepted_limit_price=row.get("limit_price", row.get("limitPrice")),
                            accepted_quantity=row.get("quantity", row.get("qty")),
                            pending_quantity=row.get("remaining_qty", row.get("remainingQuantity")),
                            filled_quantity=broker_cum,
                            rejection_reason=str(row.get("message") or ""),
                            broker_timestamp=str(row.get("order_date_time") or ""),
                            confirmation_source="rest_order_book",
                            tick_size=self._tick_size(sym),
                        )
                        if (
                            rest_audit is not None
                            and rest_audit.verification_state == VerificationState.VERIFIED_MISMATCH
                        ):
                            self._journal.record(
                                "ORDER_VERIFICATION_MISMATCH",
                                client_order_id=cid,
                                broker_order_id=str(row.get("broker_order_id") or ""),
                                symbol=sym,
                                mismatches=list(rest_audit.mismatches),
                            )
                        if v_status in (
                            "FILLED",
                            "TRADED",
                            "COMPLETE",
                            "CANCELLED",
                            "CANCELED",
                            "REJECTED",
                            "REJECT",
                            "EXPIRED",
                        ):
                            target = _reconciled_order_state(v_status)
                            with suppress(Exception):
                                self._engine.reconcile(
                                    cid,
                                    target,
                                    broker_filled_qty=broker_cum,
                                    reason=f"broker {v_status.lower()}",
                                )
                                any_mutated = True
                            self._unresolved_prior_day.pop(cid, None)
                            self._incomplete_confirmations.pop(cid, None)
                            latest_ord = self._engine.get(cid) or tracked
                            if cid.startswith("sl:") or tracked.intent_id.startswith("sl:"):
                                self._record_sl_link(
                                    cid,
                                    symbol=sym,
                                    broker_order_id=str(
                                        row.get("broker_order_id")
                                        or latest_ord.broker_order_id
                                        or ""
                                    )
                                    or None,
                                    status=latest_ord.state.value,
                                    filled_qty=latest_ord.filled_qty,
                                    session_date=latest_ord.session_date,
                                )
                            prot = self._stop_protection.get(sym)
                            pos_now = self._ledger.position(sym)
                            if prot is not None and prot.get("client_order_id") == cid:
                                if target == OrderState.FILLED.value:
                                    prot["state"] = "SAFE" if pos_now.flat else "PARTIALLY_FILLED"
                                    if pos_now.flat:
                                        self._sl_attention.discard(sym)
                                elif pos_now.flat:
                                    self._stop_protection.pop(sym, None)
                                    self._sl_attention.discard(sym)
                                else:
                                    prot["state"] = (
                                        "PARTIALLY_FILLED_UNPROTECTED"
                                        if broker_cum > 0.0
                                        else "FAILED"
                                    )
                                    self._sl_attention.add(sym)
                                    eid = self._entry_intents.get(sym, "")
                                    if eid:
                                        with suppress(Exception):
                                            self._sl_tracker.mark_protection_failed(
                                                eid, reason=f"broker SL {v_status.lower()}"
                                            )
                                    self._journal.record(
                                        "UNPROTECTED_LIVE_POSITION",
                                        symbol=sym,
                                        quantity=abs(pos_now.quantity),
                                        reason=f"protective stop {v_status.lower()} at broker",
                                    )
                        elif v_status in (
                            "OPEN",
                            "PENDING",
                            "WORKING",
                            "ACKNOWLEDGED",
                            "TRANSIT",
                        ):
                            self._unresolved_prior_day.pop(cid, None)
                            if tracked.state == OrderState.SUBMITTED:
                                with suppress(Exception):
                                    self._engine.transition(
                                        cid, OrderState.ACKNOWLEDGED, reason="broker working"
                                    )
                                    any_mutated = True
                    elif cid not in self._unresolved_prior_day:
                        pos_now = self._ledger.position(sym)
                        if tracked.intent_id.startswith("sl:") and pos_now.flat:
                            self._incomplete_confirmations[cid] = (
                                f"ऑर्डर {cid} ({sym}): पोज़िशन 0 है, पर "
                                "FYERS से SL CANCELLED/FILLED होने की पुष्टि बाकी है"
                            )
                        else:
                            self._incomplete_confirmations[cid] = (
                                f"ऑर्डर {cid} ({sym}): FYERS orderBook में नहीं मिला — "
                                "अंतिम स्थिति की पुष्टि बाकी है"
                            )

                # Clear flat SL bookkeeping ONLY once no unconfirmed SL order remains.
                for sym in list(self._stop_protection.keys()):
                    if self._ledger.position(sym).flat:
                        self._reconcile_flat_sl_cleanup(sym, scoped_orders_raw)
                for attn_sym in tuple(self._sl_attention):
                    has_open_sl = any(
                        o.intent_id.startswith("sl:") and _symbols_equivalent(o.symbol, attn_sym)
                        for o in self._engine.open_orders()
                    )
                    if (
                        self._ledger.position(attn_sym).flat
                        and attn_sym not in self._stop_protection
                        and not has_open_sl
                    ):
                        self._sl_attention.discard(attn_sym)

                # Resolve prior-day position keys only when actually flat or matched on FYERS.
                broker_qty_map = {str(p["symbol"]): float(p["quantity"]) for p in scoped_positions}
                for pkey in list(self._unresolved_prior_day.keys()):
                    info = self._unresolved_prior_day[pkey]
                    if info.get("kind") != "position":
                        continue
                    psym = str(info.get("symbol") or "")
                    cur_local = self._ledger.position(psym).quantity
                    b_qty = broker_qty_map.get(psym, 0.0)
                    if abs(cur_local) <= 1e-9 or (
                        abs(b_qty) > 1e-9 and abs(cur_local - b_qty) <= 1e-9
                    ):
                        self._unresolved_prior_day.pop(pkey, None)

                # Adopt open SL orders preserved across same-day recovery when still live on broker.
                for raw_o in scoped_orders_raw:
                    cid = str(raw_o.get("client_order_id", "") or "")
                    if not cid or not cid.startswith("sl:") or self._engine.get(cid) is not None:
                        continue
                    status_up = str(raw_o.get("status", "") or "").upper()
                    if status_up in _BROKER_CLOSED_STATUSES:
                        continue
                    order_sym = self._canonical_symbol(str(raw_o.get("symbol", "") or ""))
                    prot = self._stop_protection.get(order_sym)
                    if prot is None or prot.get("client_order_id") != cid:
                        continue
                    pos = self._ledger.position(order_sym)
                    if pos.flat:
                        continue
                    side_val = str(
                        raw_o.get("side", "") or ("SELL" if pos.quantity > 0 else "BUY")
                    ).upper()
                    try:
                        qty_val = float(
                            raw_o.get("quantity", raw_o.get("qty", abs(pos.quantity))) or 0.0
                        )
                    except (TypeError, ValueError):
                        qty_val = abs(pos.quantity)
                    if qty_val <= 0:
                        qty_val = abs(pos.quantity)
                    intent_val = cid[:-3] if cid.endswith(":o1") else cid
                    bid_val = str(
                        raw_o.get("broker_order_id", "") or prot.get("broker_order_id") or ""
                    )
                    with suppress(Exception):
                        adopted = BrokerOrder(
                            client_order_id=cid,
                            intent_id=intent_val,
                            symbol=order_sym,
                            side=side_val,
                            quantity=qty_val,
                            session_date=ist_session_date(),
                            order_type="STOP_MARKET",
                        )
                        self._engine.create(adopted)
                        self._engine.transition(
                            cid, OrderState.VALIDATED, reason="recovered protective stop"
                        )
                        self._engine.transition(
                            cid,
                            OrderState.SUBMITTED,
                            reason="recovered live on broker",
                            broker_order_id=bid_val,
                        )
                        if status_up in ("ACKNOWLEDGED", "WORKING", "OPEN", "TRIGGER_PENDING"):
                            self._engine.transition(
                                cid, OrderState.ACKNOWLEDGED, reason="broker open after recovery"
                            )
                        prot["state"] = "WORKING"
                        if bid_val:
                            prot["broker_order_id"] = bid_val
                        self._record_sl_link(
                            cid,
                            symbol=order_sym,
                            broker_order_id=bid_val or None,
                            status="ACKNOWLEDGED",
                            quantity=qty_val,
                            session_date=ist_session_date(),
                        )
                        any_mutated = True

                # Re-check if a live WS fill or snapshot epoch updated mid-check.
                end_ws = getattr(target_broker, "_order_ws_messages_received", 0)
                end_epoch = getattr(target_broker, "_account_snapshot_epoch", 0)
                if attempt == 0 and (end_ws != start_ws or end_epoch != start_epoch):
                    self._journal.record(
                        "RECONCILE_MIDCHECK_RETRY",
                        ws_delta=end_ws - start_ws,
                        epoch_delta=end_epoch - start_epoch,
                    )
                    continue
                break

            pos_report = reconcile_positions(tuple(self._ledger.all_positions()), scoped_positions)
            pos_mismatches = list(pos_report.mismatches)
            for psym, pattr in sorted(self._pending_strategy_attributions.items()):
                pos_mismatches.append(
                    ReconciliationMismatch(
                        kind="strategy",
                        symbol_or_id=psym,
                        local="pending_attribution",
                        broker=str(pattr.get("message") or f"{psym}: strategy attribution pending"),
                    )
                )
            existing_pos_syms = {m.symbol_or_id for m in pos_mismatches}
            for uinfo in self._unresolved_prior_day.values():
                if uinfo.get("kind") == "position":
                    usym = str(uinfo.get("symbol") or "")
                    if usym not in existing_pos_syms:
                        pos_mismatches.append(
                            ReconciliationMismatch(
                                kind="positions",
                                symbol_or_id=usym,
                                local=str(uinfo.get("quantity") or "0"),
                                broker=str(
                                    uinfo.get("message") or "prior day position unconfirmed"
                                ),
                            )
                        )
            positions = ReconciliationReport(
                matched=not pos_mismatches, mismatches=tuple(pos_mismatches)
            )

            raw_orders_report = reconcile_orders(
                tuple(o.client_order_id for o in self._engine.open_orders()),
                tuple(sorted(set(broker_open))),
            )
            order_mismatches = list(raw_orders_report.mismatches)
            by_order_id = {m.symbol_or_id: m for m in order_mismatches}
            for cid, info in self._unresolved_prior_day.items():
                if info.get("kind") == "order":
                    msg = str(info.get("message") or "prior day order unconfirmed")
                    by_order_id[cid] = ReconciliationMismatch(
                        kind="orders",
                        symbol_or_id=cid,
                        local="local-only",
                        broker=msg,
                    )
            for cid, msg in self._incomplete_confirmations.items():
                by_order_id[cid] = ReconciliationMismatch(
                    kind="orders",
                    symbol_or_id=cid,
                    local="local-only",
                    broker=msg,
                )
            orders = ReconciliationReport(
                matched=not by_order_id,
                mismatches=tuple(by_order_id[k] for k in sorted(by_order_id)),
            )
            self._reconciliation = ReconciliationState(positions=positions, orders=orders)

            if not self._capital_reseed_done:
                with suppress(Exception):
                    self._reseed_ledger_capital(ro_broker)
            verdict = self._reconciliation.verdict()
            self._journal.record(
                "RECONCILED",
                matched=not self._reconciliation.blocks_live,
                mismatches=len(positions.mismatches) + len(orders.mismatches),
                status=verdict.status.value,
            )

            # Read-only inspection of current SL protection vs open positions (never places orders).
            for position in self._ledger.all_positions():
                if position.flat:
                    continue
                existing = self._stop_protection.get(position.symbol)
                existing_cid = str((existing or {}).get("client_order_id") or "")
                tracked_sl = self._engine.get(existing_cid) if existing_cid else None
                if tracked_sl is not None and tracked_sl.state in TERMINAL_STATES:
                    continue
                if existing is not None and existing.get("state") in (
                    "UNKNOWN",
                    "CANCEL_UNCONFIRMED",
                    "CANCELLED_FOR_EOD",
                ):
                    continue
                required_qty = abs(position.quantity)
                expected_stop_raw = (existing or {}).get("stop_price")
                if expected_stop_raw is None:
                    expected_stop_raw = self._resolve_stop_level(position.symbol)
                expected_stop = (
                    float(expected_stop_raw)
                    if expected_stop_raw is not None and float(expected_stop_raw) > 0.0
                    else None
                )
                audit_state, audit_issues = OrderAuditTracker.verify_protective_sl(
                    symbol=position.symbol,
                    position_qty=position.quantity,
                    expected_stop_price=expected_stop,
                    broker_orders=scoped_orders_raw,
                    tick_size=self._tick_size(position.symbol),
                )
                if (
                    audit_state
                    in (
                        VerificationState.VERIFIED_MISMATCH,
                        VerificationState.UNVERIFIED,
                    )
                    and audit_issues
                ):
                    self._journal.record(
                        "SL_VERIFICATION_AUDIT",
                        symbol=position.symbol,
                        verification_state=audit_state.value,
                        expected_stop=expected_stop,
                        issues=list(audit_issues),
                    )
                working_row, covered_qty, sl_reason = self._broker_working_sl_check(
                    position.symbol,
                    position.quantity,
                    scoped_orders_raw,
                    existing,
                    expected_stop=expected_stop,
                )
                eid = self._entry_intents.get(position.symbol, "")
                if working_row is not None and abs(covered_qty - required_qty) <= 1e-6:
                    if existing is None:
                        default_stop = self._resolve_stop_level(position.symbol)
                        self._stop_protection[position.symbol] = {
                            "stop_price": working_row.get(
                                "trigger_price",
                                working_row.get("stopPrice", default_stop),
                            ),
                            "quantity": covered_qty,
                            "state": "WORKING",
                            "client_order_id": working_row.get("client_order_id"),
                            "broker_order_id": working_row.get("broker_order_id"),
                        }
                    else:
                        existing["state"] = "WORKING"
                        existing["quantity"] = covered_qty
                        if working_row.get("broker_order_id"):
                            existing["broker_order_id"] = working_row["broker_order_id"]
                        if working_row.get("client_order_id"):
                            existing["client_order_id"] = working_row["client_order_id"]
                    if eid:
                        with suppress(Exception):
                            self._sl_tracker.confirm_sl(
                                eid,
                                str(
                                    working_row.get("broker_order_id")
                                    or working_row.get("client_order_id")
                                    or existing_cid
                                ),
                            )
                    self._sl_attention.discard(position.symbol)
                elif working_row is not None and covered_qty > required_qty + 1e-6:
                    if existing is None:
                        self._stop_protection[position.symbol] = {
                            "stop_price": working_row.get(
                                "trigger_price", working_row.get("stopPrice", expected_stop)
                            ),
                            "quantity": covered_qty,
                            "state": "OVER_PROTECTED",
                            "client_order_id": working_row.get("client_order_id"),
                            "broker_order_id": working_row.get("broker_order_id"),
                        }
                    else:
                        existing["state"] = "OVER_PROTECTED"
                        existing["quantity"] = covered_qty
                    self._sl_attention.add(position.symbol)
                    if eid:
                        with suppress(Exception):
                            self._sl_tracker.mark_sl_attention(
                                eid,
                                reason=(
                                    f"overlapping protective orders cover {covered_qty:g} "
                                    f"> position {required_qty:g}"
                                ),
                            )
                    self._journal.record(
                        "UNPROTECTED_LIVE_POSITION",
                        symbol=position.symbol,
                        quantity=required_qty,
                        covered_qty=covered_qty,
                        reason=(
                            f"overlapping protective orders cover {covered_qty:g} "
                            f"> position {required_qty:g}"
                        ),
                    )
                elif working_row is not None and covered_qty > 0.0:
                    gap_qty = max(0.0, required_qty - covered_qty)
                    if existing is None:
                        self._stop_protection[position.symbol] = {
                            "stop_price": working_row.get(
                                "trigger_price", working_row.get("stopPrice", expected_stop)
                            ),
                            "quantity": covered_qty,
                            "state": "PARTIALLY_PROTECTED",
                            "client_order_id": working_row.get("client_order_id"),
                            "broker_order_id": working_row.get("broker_order_id"),
                        }
                    else:
                        existing["state"] = "PARTIALLY_PROTECTED"
                        existing["quantity"] = covered_qty
                        if working_row.get("broker_order_id"):
                            existing["broker_order_id"] = working_row["broker_order_id"]
                        if working_row.get("client_order_id"):
                            existing["client_order_id"] = working_row["client_order_id"]
                    self._sl_attention.add(position.symbol)
                    self._set_protection_state(position.symbol, ProtectionState.PARTIALLY_PROTECTED)
                    if eid:
                        with suppress(Exception):
                            self._sl_tracker.mark_protection_failed(
                                eid,
                                reason=(
                                    f"partial protection only: {covered_qty:g}/{required_qty:g} "
                                    f"shares covered ({gap_qty:g} unprotected)"
                                ),
                            )
                    self._journal.record(
                        "UNPROTECTED_LIVE_POSITION",
                        symbol=position.symbol,
                        quantity=gap_qty,
                        covered_qty=covered_qty,
                        required_qty=required_qty,
                        reason=(
                            f"partial protection only: {covered_qty:g}/{required_qty:g} "
                            f"shares covered"
                        ),
                    )
                elif existing is not None and existing.get("state") in (
                    "PENDING",
                    "SENT",
                    "ACKNOWLEDGED",
                    "WORKING",
                    "SAFE",
                    "PARTIALLY_PROTECTED",
                    "OVER_PROTECTED",
                ):
                    existing["state"] = "FAILED"
                    existing["quantity"] = 0.0
                    existing["broker_order_id"] = None
                    self._sl_attention.add(position.symbol)
                    if eid:
                        with suppress(Exception):
                            self._sl_tracker.mark_protection_failed(eid, reason=sl_reason)
                    self._journal.record(
                        "UNPROTECTED_LIVE_POSITION",
                        symbol=position.symbol,
                        quantity=required_qty,
                        reason=sl_reason,
                    )
            if any_mutated:
                self._persist_checkpoint_now()
            return self._reconciliation
        finally:
            self._in_readonly_reconcile = False

    def _sync_protective_stops_after_reconcile(self) -> None:
        """Place missing protective stops ONLY outside read-only reconciliation."""
        if (
            self._mode != ExecutionMode.LIVE
            or self._reconciliation.blocks_live
            or self._lifecycle.state
            not in (LifecycleState.RECONCILING, LifecycleState.VALIDATING, LifecycleState.RUNNING)
        ):
            return
        for position in self._ledger.all_positions():
            if position.flat:
                continue
            existing = self._stop_protection.get(position.symbol)
            existing_cid = str((existing or {}).get("client_order_id") or "")
            tracked_sl = self._engine.get(existing_cid) if existing_cid else None
            has_live_sl = (
                tracked_sl is not None
                and tracked_sl.state not in TERMINAL_STATES
                and existing is not None
                and existing.get("state") in ("SENT", "ACKNOWLEDGED", "WORKING", "UNKNOWN")
            ) or (
                existing is not None and existing.get("state") == "WORKING" and tracked_sl is None
            )
            if not has_live_sl:
                self._place_protective_stop(position.symbol)

    def reconcile_now(self) -> ReconciliationState:
        """Reconcile truth strictly read-only, then re-arm SLs if live-synced."""
        state = self.reconcile_truth()
        if not state.blocks_live:
            self._sync_protective_stops_after_reconcile()
        else:
            for position in self._ledger.all_positions():
                if position.flat:
                    continue
                existing = self._stop_protection.get(position.symbol)
                existing_cid = str((existing or {}).get("client_order_id") or "")
                tracked_sl = self._engine.get(existing_cid) if existing_cid else None
                is_working = (
                    existing is not None
                    and existing.get("state") in ("SENT", "ACKNOWLEDGED", "WORKING", "UNKNOWN")
                    and (tracked_sl is None or tracked_sl.state not in TERMINAL_STATES)
                )
                if not is_working and position.symbol not in self._sl_attention:
                    self._sl_attention.add(position.symbol)
                    self._journal.record(
                        "UNPROTECTED_LIVE_POSITION",
                        symbol=position.symbol,
                        quantity=abs(position.quantity),
                        reason="open position without protective stop while reconciliation blocked",
                    )
        return state

    def _reseed_ledger_capital(self, broker_view: Any | None = None) -> None:
        """Adopt the venue's cash as the ledger basis (LIVE, flat, once).

        Uses the adapter's ``funds()`` when present. Called only from
        ``reconcile_truth`` (bounded cadence) and only when the ledger book is
        fully flat, so the venue number can never inflate a margined book.
        """
        if self._mode != ExecutionMode.LIVE or self._capital_reseed_done:
            return
        if not all(p.flat for p in self._ledger.all_positions()):
            return
        funds_fn = getattr(broker_view if broker_view is not None else self._broker, "funds", None)
        if not callable(funds_fn):
            return
        funds = funds_fn() or {}
        if not isinstance(funds, dict):
            return
        equity: float | None = None
        for key in ("equity", "total", "available", "available_margin"):
            raw = funds.get(key)
            try:
                value = float(raw)  # pyright: ignore[reportArgumentType]
            except (TypeError, ValueError):
                continue
            if value > 0.0:
                equity = value
                break
        if equity is None or not self._ledger.reseed_capital(equity):
            return
        self._capital_reseed_done = True
        src_broker = broker_view if broker_view is not None else self._broker
        self._journal.record(
            "CAPITAL_RESEEDED",
            broker=str(getattr(src_broker, "name", "") or ""),
            equity=equity,
        )
