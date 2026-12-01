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
import threading
import time
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta, timezone
from math import floor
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
    DEFAULT_SESSION_START,
    MarketDataHealthPolicy,
    is_pre_session_candle,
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
from execution.planner import ExecutionPreferences, OrderPlanner
from execution.portfolio.ledger import PositionLedger
from execution.portfolio.reconcile import (
    ReconciliationMismatch,
    ReconciliationReport,
    ReconciliationState,
    reconcile_orders,
    reconcile_positions,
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
from market import Bar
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


def _candle_key(symbol: str, timeframe: str, timestamp: str) -> tuple[str, str, str]:
    """Stable candle identity: (symbol, timeframe, normalized_timestamp)."""
    return (
        str(symbol).strip().upper(),
        str(timeframe or "").strip().lower(),
        normalize_stamp(str(timestamp)),
    )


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
    memory_path: str | None = None
    kill_switch_path: str | Path | None = None
    session_start: str | None = None
    session_end: str | None = None
    market_holidays: tuple[str, ...] = ()
    adapter_name: str = ""  # sandbox/live venue key for resolve_broker; "" = none
    shared_account_symbols: tuple[str, ...] = ()  # sibling sessions' symbols on shared broker
    account_id: str = ""
    product: str = ""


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
        self._journal = ExecutionJournal(config.journal_path)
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
        self._account_id: str = str(config.account_id or "").strip()
        self._product: str = _normalize_product(config.product)
        # Per-strategy initialization failures (see register_strategy): a
        # failed strategy is excluded from ticking, never from reporting.
        self._init_blockers: dict[str, str] = {}
        # Deduplication and periodic reconciliation tracking
        self._processed_signals: set[tuple[str, int]] = set()
        self._seen_candle_stamps: dict[str, str] = {}
        self._seen_candle_keys: set[tuple[str, str, str]] = set()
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
        # captured at start(); any increase fails the live order gate closed.
        self._overflow_baseline: int | None = None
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
        self._provider.open(symbols, timeframe)
        self._overflow_baseline = _overflow_count(getattr(self._provider, "overflow_dropped", 0))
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
                    continue
                self._working_memory.note_event(type(event).__name__, event.symbol, event.seq)
                self._on_event(event, now_epoch)
                delivered += 1
                self._strategy_events_delivered += 1
        self._drain_broker(now_epoch)
        return delivered

    def _on_event(self, event: MarketEvent, now_epoch: float) -> None:
        if not isinstance(event, CandleEvent):
            if isinstance(event, HeartbeatEvent):
                return
            self._update_market_state(event)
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
            if not getattr(eng, "isIdle", lambda: False)():
                continue  # already filled — the SL owns the exit, not a cancel
            ref_high = getattr(eng, "refHigh", None)
            if ref_high is None or float(price) < float(ref_high):
                continue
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
            try:
                confirmed = bool(self._broker.cancel_order(broker_id))
            except Exception as exc:  # noqa: BLE001 - cancellation is risk reducing
                confirmed = False
                self._journal.record(
                    "EOD_CANCEL_FAILED",
                    symbol=symbol,
                    client_order_id=order.client_order_id,
                    reason=str(exc),
                )
            if not confirmed:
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
        self._sl_seq += 1
        intent_id = f"{reason}:{symbol}:{self._sl_seq}"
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

    def _handle_signal(
        self, context: StrategyContext, signal: StrategySignal, now_epoch: float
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
            preferred_order_type="LIMIT" if preferences.get("prefer_limit") else "MARKET",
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
            prefer_limit=bool(preferences.get("prefer_limit")),
            size_multiplier=1.0,
        )
        plan = self._planner.plan(intent, signal.price, prefs)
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
            self._journal.record("RISK_DENIED", intent_id=intent_id, reasons=[verdict.reason])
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
            if dropped_now > baseline:
                lost = dropped_now - baseline
                reason = f"market data unreliable: {lost} ticks dropped since session start"
                return ("ORDER_BLOCKED", reason)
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
                if callable(funds_fn):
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
        self._journal.record(
            "ORDER_PLANNED",
            intent_id=intent.intent_id,
            client_order_id=client_order_id,
            order_type=plan.order_type,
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
        self._broker_calls += 1
        tracked = self._engine.transition(
            tracked.client_order_id,
            OrderState.SUBMITTED,
            reason="sent to broker",
            broker_order_id=str(broker_id),
        )
        self._journal.record(
            "ORDER_SUBMITTED",
            client_order_id=client_order_id,
            broker_order_id=broker_id,
            broker=self._broker.name,
            environment=self._mode.value.lower(),
        )
        self._emit(OrderSubmitted(self._request_id, client_order_id))
        self._orders_today += 1
        self._last_order_epoch = now_epoch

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
        if dedup_fill_id:
            self._recorded_fill_ids.add(dedup_fill_id)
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
        if tracked.intent_id.startswith("sl:"):
            return  # protective-stop fills only fold; state via _note_sl_event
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
    def _broker_working_sl(
        symbol: str,
        pos_qty: float,
        orders_raw: list[dict[str, Any]],
        existing: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        """Return matching working protective SL row from broker open orders, if present."""
        required_side = "SELL" if pos_qty > 0 else "BUY"
        required_qty = abs(pos_qty)
        existing_cid = str((existing or {}).get("client_order_id") or "")
        existing_bid = str((existing or {}).get("broker_order_id") or "")
        for raw_o in orders_raw:
            status = str(raw_o.get("status", "") or "").upper()
            if status in _BROKER_CLOSED_STATUSES:
                continue
            raw_sym = str(raw_o.get("symbol", "") or "")
            if raw_sym and not _symbols_equivalent(raw_sym, symbol):
                continue
            cid = str(raw_o.get("client_order_id", "") or "")
            bid = str(raw_o.get("broker_order_id", "") or "")
            if (existing_cid and cid == existing_cid) or (existing_bid and bid == existing_bid):
                return raw_o
            otype = str(raw_o.get("order_type", raw_o.get("type", "")) or "").upper()
            oside = str(raw_o.get("side", "") or "").upper()
            try:
                oqty = float(raw_o.get("quantity", raw_o.get("qty", 0.0)) or 0.0)
            except (TypeError, ValueError):
                oqty = 0.0
            if (
                otype in ("STOP_MARKET", "SL-M", "SL", "3", "4")
                and (not oside or oside == required_side)
                and (oqty <= 0 or abs(oqty - required_qty) <= 1e-6)
            ):
                return raw_o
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
        stop = self._resolve_stop_level(symbol)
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
        if (
            existing is not None
            and existing.get("state") in ("SENT", "ACKNOWLEDGED", "WORKING", "UNKNOWN")
            and self._sl_order_open(str(existing.get("client_order_id", "")))
            and (existing.get("state") == "UNKNOWN" or existing.get("quantity") == required_qty)
        ):
            return  # correctly sized or unresolved protection already in flight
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
        self._sl_seq += 1
        intent_id = f"sl:{symbol}:{self._sl_seq}"
        client_order_id = f"{intent_id}:o1"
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
        )
        try:
            self._engine.create(order)
            self._engine.transition(client_order_id, OrderState.VALIDATED, reason="protective stop")
        except Exception as exc:
            self._fail_stop_protection(symbol, stop, required_qty, client_order_id, str(exc))
            return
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
        self._stop_protection[symbol] = {
            "stop_price": stop,
            "quantity": required_qty,
            "state": "SENT",
            "client_order_id": client_order_id,
            "broker_order_id": broker_id,
        }
        entry_intent = self._entry_intents.get(symbol, "")
        if entry_intent:
            with suppress(Exception):
                self._sl_tracker.confirm_sl(entry_intent, str(broker_id))
        self._journal.record(
            "SL_SENT",
            symbol=symbol,
            client_order_id=client_order_id,
            broker_order_id=broker_id,
            quantity=required_qty,
            stop_price=stop,
        )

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
        """Record unprotected exposure: FAILED state + attention flag."""
        self._stop_protection[symbol] = {
            "stop_price": stop,
            "quantity": quantity,
            "state": "FAILED",
            "client_order_id": client_order_id,
            "broker_order_id": None,
        }
        self._sl_attention.add(symbol)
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
        if not broker_id or not callable(cancel):
            # No order is working at the venue under this id: there is no
            # cancellation left to prove.
            self._record_stop_state(symbol, "CANCELLED")
            return True

        confirmed = False
        outcome_unknown = False
        failure = ""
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
        self._record_stop_state(symbol, "CANCELLED")
        self._journal.record("SL_CANCELLED", symbol=symbol, reason=reason)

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
        self._record_stop_state(symbol, "FAILED")
        self._sl_attention.add(symbol)
        self._journal.record(
            # No "CANCEL" in the kind: the remote classifies journal kinds by
            # keyword, and this order was NOT cancelled — it was rejected or
            # expired at the venue.
            "SL_FINISHED_AT_VENUE",
            symbol=symbol,
            reason=f"venue reported {venue_status.lower()}",
            cause=reason,
        )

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

    def _clear_stop_protection(self, symbol: str, reason: str) -> None:
        """Drop protection bookkeeping once the position is flat."""
        if symbol not in self._stop_protection:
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
        self._journal.record("SL_CLEARED", symbol=symbol, reason=reason)

    def _note_sl_event(self, client_order_id: str, kind: str, event: dict) -> None:
        """Fold venue acks/fills/rejects for protective stops (never raises).

        Only broker responses advance SL state: SENT → ACKNOWLEDGED →
        WORKING → SAFE, or FAILED (venue reject/cancel) with the symbol
        flagged for immediate attention.
        """
        try:
            for symbol, prot in self._stop_protection.items():
                if prot.get("client_order_id") != client_order_id:
                    continue
                entry_intent = self._entry_intents.get(symbol, "")
                if kind == "ack":
                    broker_id = str(event.get("broker_order_id", "") or "")
                    if broker_id:
                        prot["broker_order_id"] = broker_id
                    prot["state"] = "WORKING"
                    self._sl_attention.discard(symbol)
                    if entry_intent:
                        with suppress(Exception):
                            self._sl_tracker.confirm_sl(
                                entry_intent,
                                str(prot.get("broker_order_id") or client_order_id),
                            )
                    self._journal.record(
                        "SL_ACKNOWLEDGED",
                        symbol=symbol,
                        client_order_id=client_order_id,
                        broker_order_id=prot.get("broker_order_id"),
                    )
                elif kind == "fill":
                    prot["state"] = "SAFE"
                    self._sl_attention.discard(symbol)
                    self._journal.record("SL_SAFE", symbol=symbol, client_order_id=client_order_id)
                elif kind in ("reject", "cancel", "expired"):
                    reason_text = str(event.get("reason", kind))
                    prot["state"] = "FAILED"
                    self._sl_attention.add(symbol)
                    if entry_intent:
                        with suppress(Exception):
                            self._sl_tracker.mark_protection_failed(
                                entry_intent, reason=reason_text
                            )
                    self._journal.record(
                        "SL_FAILED",
                        symbol=symbol,
                        client_order_id=client_order_id,
                        reason=reason_text,
                    )
                    pos = self._ledger.position(symbol)
                    if self._mode == ExecutionMode.LIVE and not pos.flat:
                        self._journal.record(
                            "UNPROTECTED_LIVE_POSITION",
                            symbol=symbol,
                            quantity=abs(pos.quantity),
                            reason=f"protective stop {kind}: {reason_text}",
                        )
                break
        except Exception:
            return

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
                if tracked.state == OrderState.UNKNOWN:
                    updated = self._engine.reconcile(
                        client_order_id, OrderState.ACKNOWLEDGED.value, reason="broker ack"
                    )
                else:
                    updated = self._engine.transition(
                        client_order_id, OrderState.ACKNOWLEDGED, reason="broker ack"
                    )
                self._journal.record(
                    "ORDER_ACK",
                    client_order_id=client_order_id,
                    broker_order_id=str(event.get("broker_order_id", "")),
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
                if tracked.state == OrderState.UNKNOWN:
                    tracked = self._engine.reconcile(
                        client_order_id, OrderState.ACKNOWLEDGED.value, reason="pre-fill reconcile"
                    )
                fill = event.get("fill")
                if fill is None:
                    self._journal.record(
                        "BROKER_EVENT_IGNORED",
                        reason=f"fill event without fill: {client_order_id}",
                    )
                    return
                self._apply_fill(tracked, fill)
                self._note_sl_event(client_order_id, kind, event)
            elif kind == "reject":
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
                self._engine.reconcile(
                    client_order_id, OrderState.CANCELLED.value, reason="venue cancel"
                )
                self._journal.record("ORDER_CANCELLED", client_order_id=client_order_id)
                self._note_sl_event(client_order_id, kind, event)
            elif kind == "expired":
                # The venue expired the order: it is finished, not cancelled.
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
        return {
            "mode": self._mode.value,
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
        }

    def recover(self, checkpoint: dict[str, Any]) -> None:
        """Restore windows for re-warm (logic state rebuilds via warmup)."""
        if self._lifecycle.state == LifecycleState.RUNNING:
            self._lifecycle.transition(LifecycleState.STOPPING, reason="recover requested")
            self._lifecycle.transition(LifecycleState.STOPPED, reason="recover requested")
        if self._lifecycle.state != LifecycleState.RECOVERING:
            self._lifecycle.transition(LifecycleState.RECOVERING, reason="recover requested")
        windows = checkpoint.get("windows", {})
        for key, ctx in self._contexts.items():
            # Fresh operational lifecycle; data comes from the checkpoint.
            # Position state rebuilds from fills (ledger is the truth).
            ctx.lifecycle = StrategyLifecycle()
            ctx.state = StrategyState()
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
            LiveStrategyDriver(ctx).restore_window(bars)
        today_date_str = ist_session_date()
        cp_date = str(checkpoint.get("session_date") or "")
        is_same_day = cp_date == today_date_str

        # Seed seen candle timestamps and stable keys
        if is_same_day:
            raw_stamps = checkpoint.get("seen_candle_stamps", {})
            if isinstance(raw_stamps, dict):
                for sym, stamp in raw_stamps.items():
                    self._seen_candle_stamps[str(sym)] = str(stamp)
            raw_keys = checkpoint.get("seen_candle_keys", [])
            if isinstance(raw_keys, list):
                for item in raw_keys:
                    if isinstance(item, (list, tuple)) and len(item) == 3:
                        self._seen_candle_keys.add((str(item[0]), str(item[1]), str(item[2])))

        # Always seed seen_candle_stamps and seen_candle_keys from ctx.bars
        for ctx in self._contexts.values():
            for b in ctx.bars:
                k = _candle_key(b.symbol, b.bar_size, b.timestamp)
                self._seen_candle_keys.add(k)
                curr = self._seen_candle_stamps.get(b.symbol)
                if curr is None or not is_older_or_equal(b.timestamp, curr):
                    self._seen_candle_stamps[b.symbol] = b.timestamp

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
            self._stop_protection.clear()
            self._sl_seq = 0
            self._eod_date = ""
            self._eod_done = set()
            self._eod_attempts = {}
            self._eod_exit_order = {}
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
        # Idempotency state rebuilds BEFORE any new submission (FINAL §K):
        # restored orders (incl. UNKNOWN) must reconcile before trading.
        engine_data = checkpoint.get("engine", {})
        if engine_data:
            self._engine.restore(engine_data)
            restored = self._engine.snapshot()["orders"]
            unknowns = sum(1 for o in restored if o["state"] == OrderState.UNKNOWN.value)
            self._journal.record(
                "IDEMPOTENCY_RESTORED",
                orders=len(restored),
                unknown_orders=unknowns,
                reconcile_required=bool(restored),
            )
        if is_same_day:
            raw_fill_ids = checkpoint.get("recorded_fill_ids", ())
            if isinstance(raw_fill_ids, (list, tuple, set)):
                for fid in raw_fill_ids:
                    text = str(fid or "").strip()
                    if text:
                        self._recorded_fill_ids.add(text)
            for entry in self._journal.entries:
                fid = str(entry.payload.get("fill_id") or "").strip()
                if entry.kind in ("FILL", "MANUAL_BROKER_EXIT_RECORDED") and fid:
                    self._recorded_fill_ids.add(fid)
            jpath = getattr(self._journal, "_path", None)
            if jpath is not None and Path(jpath).is_file():
                with suppress(Exception):
                    for line in Path(jpath).read_text(encoding="utf-8").splitlines():
                        if not line.strip():
                            continue
                        row = json.loads(line)
                        if not isinstance(row, dict):
                            continue
                        ts = str(row.get("ts") or "")
                        if ts and today_date_str not in ts:
                            # Convert UTC ISO ts to IST date if possible before skipping old days
                            with suppress(Exception):
                                dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                                if dt.astimezone(VENUE_TZ).strftime("%Y-%m-%d") != today_date_str:
                                    continue
                        fid = str(row.get("fill_id") or "").strip()
                        if row.get("kind") in ("FILL", "MANUAL_BROKER_EXIT_RECORDED") and fid:
                            self._recorded_fill_ids.add(fid)
            self._ledger.restore_seen_fill_ids(self._recorded_fill_ids)
            self._ledger.restore_pnl_state(
                checkpoint.get("realized_by_symbol"), checkpoint.get("day_pnl")
            )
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
        # Ends at RECOVERING; start() moves RECOVERING -> VALIDATING explicitly.

    def catchup_session_candles(
        self,
        bars: Sequence[Bar],
        now_epoch: float | None = None,
        current_quote: float | None = None,
    ) -> int:
        """Feed recovered completed session candles through strategy in chronological order.

                Reconstructs the strategy state (candleCount, reference range, breakout state)
                and detects any signals generated while offline.

        '        Validates any recovered signal against:
                - Current market conditions
                - Signal expiry (SL breach, session time cutoff, adverse drift)
                - Existing positions and broker orderbook/tradebook (idempotency)

                Expired signals are recorded as SIGNAL_EXPIRED with exact reason.
                Valid signals are executed through the normal risk and order pipeline.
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
        self, scoped_trades_raw: Sequence[dict[str, Any]]
    ) -> None:
        """Apply missed tradebook fills for tracked open orders exactly once."""
        if not scoped_trades_raw:
            return
        known_cids = tuple(self._engine._orders.keys())
        by_bid = {
            str(o.broker_order_id).strip(): o
            for o in self._engine._orders.values()
            if o.broker_order_id
        }
        seen_ids = self._recorded_fill_ids | set(self._ledger.export_seen_fill_ids())
        for tr in scoped_trades_raw:
            fid = _build_broker_fill_id(tr, source="trade")
            if not fid or fid in seen_ids or fid in self._recorded_fill_ids:
                continue
            cid = str(tr.get("client_order_id", "") or "").strip()
            if not cid and tr.get("order_tag"):
                cid = from_broker_tag(tr.get("order_tag"), known_cids)
            bid = str(tr.get("broker_order_id", "") or "").strip()
            tracked = self._engine.get(cid) if cid else None
            if tracked is None and bid:
                tracked = by_bid.get(bid)
            if (
                tracked is None
                or tracked.state in TERMINAL_STATES
                or tracked.state == OrderState.UNKNOWN
            ):
                continue
            qty = float(tr.get("quantity", 0.0) or 0.0)
            price = float(tr.get("price", 0.0) or 0.0)
            if qty <= 0.0 or price <= 0.0:
                continue
            if tracked.filled_qty + qty > float(tracked.quantity or 0.0) + 1e-9:
                continue
            fill_obj = Fill(
                client_order_id=tracked.client_order_id,
                broker_order_id=bid or tracked.broker_order_id,
                symbol=str(tr.get("symbol") or tracked.symbol),
                side=str(tr.get("side") or tracked.side),
                fill_qty=qty,
                fill_price=price,
                commission=0.0,
                timestamp=str(tr.get("timestamp") or ""),
                partial=(tracked.filled_qty + qty) < float(tracked.quantity or 0.0),
            )
            self._apply_fill(tracked, fill_obj, fill_id=fid)
            seen_ids.add(fid)

    def _reconcile_manual_exits(
        self,
        scoped_positions: Sequence[dict[str, Any]],
        scoped_orders_raw: Sequence[dict[str, Any]],
        scoped_trades_raw: Sequence[dict[str, Any]],
    ) -> None:
        """Fold confirmed external/manual exit fills once by broker fill identity."""
        broker_qty_by_sym: dict[str, float] = {}
        for pos in scoped_positions:
            sym = self._canonical_symbol(str(pos.get("symbol", "") or ""))
            if sym:
                broker_qty_by_sym[sym] = broker_qty_by_sym.get(sym, 0.0) + float(
                    pos.get("quantity", 0.0) or 0.0
                )

        known_cids = set(self._engine._orders.keys())
        known_bids = {
            str(o.broker_order_id).strip()
            for o in self._engine._orders.values()
            if o.broker_order_id
        }
        seen_ids = self._recorded_fill_ids | set(self._ledger.export_seen_fill_ids())

        candidates: list[tuple[str, dict[str, Any], Fill]] = []
        if scoped_trades_raw:
            for tr in scoped_trades_raw:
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
            for row in scoped_orders_raw:
                status = str(row.get("status", "") or "").upper()
                if status not in ("FILLED", "TRADED", "COMPLETE"):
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

        for fid, row, ext_fill in candidates:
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
            new_pos = self._ledger.apply_fill(ext_fill, fill_id=fid)
            self._recorded_fill_ids.add(fid)
            qty, side_str, entry = self._ledger.strategy_state_for(sym)
            self._working_memory.position_qty = qty
            if side_str is None:
                for ctx in self._contexts.values():
                    ctx.state = StrategyState()
                self._reconcile_flat_sl_cleanup(sym, scoped_orders_raw)
            else:
                target_strategy = self._strategy_of_intent(self._entry_intents.get(sym, ""))
                for ctx in self._contexts.values():
                    if not target_strategy or ctx.strategy_id == target_strategy:
                        ctx.state = StrategyState.open(side_str, entry or 0.0, 0)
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

    def _reconcile_flat_sl_cleanup(
        self, symbol: str, scoped_orders_raw: Sequence[dict[str, Any]]
    ) -> None:
        """Clear local SL state once flat unless a live SL order stays open at broker."""
        has_open_broker_sl = any(
            _symbols_equivalent(str(r.get("symbol", "") or ""), symbol)
            and str(r.get("status", "") or "").upper() not in _BROKER_CLOSED_STATUSES
            and (
                str(r.get("client_order_id", "") or "").startswith("sl:")
                or (
                    symbol in self._stop_protection
                    and str(r.get("broker_order_id", "") or "")
                    == str(self._stop_protection[symbol].get("broker_order_id") or "")
                )
            )
            for r in scoped_orders_raw
            if isinstance(r, dict)
        )
        if has_open_broker_sl:
            self._clear_stop_protection(symbol, "manual broker exit reconciled")
            return
        for open_ord in tuple(self._engine.open_orders()):
            if open_ord.intent_id.startswith("sl:") and _symbols_equivalent(
                open_ord.symbol, symbol
            ):
                with suppress(Exception):
                    self._engine.reconcile(
                        open_ord.client_order_id,
                        OrderState.CANCELLED.value,
                        reason="manual broker exit flattened position; SL cleared",
                    )
        self._stop_protection.pop(symbol, None)
        entry_intent = self._entry_intents.pop(symbol, None)
        if entry_intent:
            with suppress(Exception):
                self._sl_tracker.close_position(entry_intent)
        self._sl_attention.discard(symbol)
        self._journal.record("SL_CLEARED", symbol=symbol, reason="manual broker exit reconciled")

    def update_broker(self, broker: BrokerAdapter) -> None:
        """Update the underlying broker adapter (e.g. after venue re-authentication)."""
        self._broker = broker

    def reconcile_now(self) -> ReconciliationState:
        """Compare ledger vs broker truth; live stays blocked on mismatch."""
        if self._config.adapter_name:
            with suppress(Exception):
                # Identity swap only — no verification probe. A forced
                # connect() here ran a profile REST call plus a shared account
                # cache invalidation per session per step (22x/30s), which
                # saturated the venue rate limiter and convoyed every
                # snapshot caller behind one lock-held network read. The
                # venue is verified once at registration (the manager's
                # activation); a stale token still fails closed at the next
                # account read as a blocking RECONCILE_ERROR.
                current_broker, _, _ = resolve_broker(
                    self._config.mode,
                    self._config.gates,
                    adapter_name=self._config.adapter_name,
                    connect=False,
                )
                if current_broker is not None and current_broker is not self._broker:
                    self._broker = current_broker
        if self._broker is None:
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
        try:
            # One authenticated adapter can serve many per-symbol sessions.
            # Prefer its coalesced account snapshot so a fleet reconciliation
            # reads positions/open orders once instead of once per symbol
            # (an unthrottled burst is answered with HTTP 429). Adapters
            # without the optional surface keep the direct-read behaviour.
            broker_trades_raw: list[dict[str, Any]] = []
            snapshot_reader = getattr(self._broker, "reconciliation_snapshot", None)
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
                broker_positions = self._broker.positions()
                broker_orders_raw = self._broker.open_orders()
            broker_open = [
                str(o.get("client_order_id", ""))
                for o in broker_orders_raw
                if isinstance(o, dict)
                and o.get("client_order_id")
                and str(o.get("status", "")).upper() not in _BROKER_CLOSED_STATUSES
            ]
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

        scoped_positions: list[dict[str, Any]] = []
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
            # Ignore flat broker rows for unrelated equity history (e.g.
            # closed day trade reported with netQty=0) while preserving
            # non-zero rows for parity or mismatch detection.
            if abs(qty_val) <= 1e-9 and not any(
                _symbols_equivalent(canon, o) for o in owned_symbols
            ):
                continue
            scoped_positions.append({"symbol": canon, "quantity": qty_val})

        if not broker_trades_raw:
            prelim_positions = reconcile_positions(
                tuple(self._ledger.all_positions()), scoped_positions
            )
            needs_trades = bool(prelim_positions.mismatches) or bool(self._engine.open_orders())
            if needs_trades:
                trades_fn = getattr(self._broker, "trades", None)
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

        scoped_orders_raw: list[dict[str, Any]] = []
        broker_open: list[str] = []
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
            scoped_orders_raw.append(raw_o)
            cid = str(raw_o.get("client_order_id", "") or "")
            if cid and str(raw_o.get("status", "")).upper() not in _BROKER_CLOSED_STATUSES:
                broker_open.append(cid)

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
            scoped_trades_raw.append(raw_t)

        # Reconcile any UNKNOWN local orders against both broker orderBook and tradebook
        self._reconcile_unknown_orders(scoped_orders_raw, scoped_trades_raw)
        # Fold any confirmed tradebook fills on tracked open orders missed by stream
        self._reconcile_tracked_tradebook_fills(scoped_trades_raw)
        # Reconcile confirmed external/manual exit fills once by broker fill identity
        self._reconcile_manual_exits(scoped_positions, scoped_orders_raw, scoped_trades_raw)
        # Clean up lingering flat SL markers once no working broker SL remains
        for sym in list(self._stop_protection.keys()):
            if self._ledger.position(sym).flat:
                self._reconcile_flat_sl_cleanup(sym, scoped_orders_raw)
        for attn_sym in tuple(self._sl_attention):
            if self._ledger.position(attn_sym).flat and attn_sym not in self._stop_protection:
                self._sl_attention.discard(attn_sym)

        # Cross-check tracked active SL orders against broker order statuses:
        # a dropped WS reject/cancel/expiry must not leave SL looking WORKING.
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
        for sym, prot in list(self._stop_protection.items()):
            if prot.get("state") not in ("PENDING", "SENT", "ACKNOWLEDGED", "WORKING"):
                continue
            pos = self._ledger.position(sym)
            if pos.flat:
                continue
            cid = str(prot.get("client_order_id", "") or "")
            bid = str(prot.get("broker_order_id", "") or "")
            row = orders_by_cid.get(cid) or orders_by_bid.get(bid)
            if row is None:
                continue
            v_status = str(row.get("status", "") or "").upper()
            if v_status in ("REJECTED", "REJECT", "CANCELLED", "CANCELED", "EXPIRED"):
                target = _reconciled_order_state(v_status)
                if cid:
                    with suppress(Exception):
                        self._engine.reconcile(cid, target, reason=f"broker SL {v_status.lower()}")
                prot["state"] = "FAILED"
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
                    quantity=abs(pos.quantity),
                    reason=f"protective stop {v_status.lower()} at broker",
                )

        # Adopt open SL orders preserved across same-day recovery when they
        # are still live at the broker, so order reconciliation stays SYNCED.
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
            side_val = str(raw_o.get("side", "") or ("SELL" if pos.quantity > 0 else "BUY")).upper()
            try:
                qty_val = float(raw_o.get("quantity", raw_o.get("qty", abs(pos.quantity))) or 0.0)
            except (TypeError, ValueError):
                qty_val = abs(pos.quantity)
            if qty_val <= 0:
                qty_val = abs(pos.quantity)
            intent_val = cid[:-3] if cid.endswith(":o1") else cid
            bid_val = str(raw_o.get("broker_order_id", "") or prot.get("broker_order_id") or "")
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

        positions = reconcile_positions(tuple(self._ledger.all_positions()), scoped_positions)
        orders = reconcile_orders(
            tuple(o.client_order_id for o in self._engine.open_orders()), tuple(broker_open)
        )
        self._reconciliation = ReconciliationState(positions=positions, orders=orders)
        # Adopt the venue's own cash truth exactly once per broker (flat
        # books only): the constructed ₹10,00,000 ledger basis otherwise
        # feeds the risk kernel a fabricated capital the venue never had.
        if not self._capital_reseed_done:
            with suppress(Exception):
                self._reseed_ledger_capital()
        verdict = self._reconciliation.verdict()
        self._journal.record(
            "RECONCILED",
            matched=not self._reconciliation.blocks_live,
            mismatches=len(positions.mismatches) + len(orders.mismatches),
            status=verdict.status.value,
        )
        # Post-reconcile SL check & re-arm (restart safety §17): open positions
        # with a known strategy stop and no working protection get re-armed ONLY
        # once the broker truth matches. Unprotected open positions when blocked
        # still surface immediately in attention/snapshot instead of failing silent.
        for position in self._ledger.all_positions():
            if position.flat:
                continue
            existing = self._stop_protection.get(position.symbol)
            existing_cid = str((existing or {}).get("client_order_id") or "")
            tracked_sl = self._engine.get(existing_cid) if existing_cid else None
            if tracked_sl is not None and tracked_sl.state in TERMINAL_STATES:
                active_sl = False
            elif (
                tracked_sl is not None
                and existing is not None
                and existing.get("state") in ("SENT", "ACKNOWLEDGED", "WORKING", "UNKNOWN")
            ):
                active_sl = True
            else:
                working_row = self._broker_working_sl(
                    position.symbol, position.quantity, scoped_orders_raw, existing
                )
                if working_row is not None:
                    active_sl = True
                    if existing is None:
                        default_stop = self._resolve_stop_level(position.symbol)
                        self._stop_protection[position.symbol] = {
                            "stop_price": working_row.get(
                                "trigger_price",
                                working_row.get("stop_price", default_stop),
                            ),
                            "quantity": abs(position.quantity),
                            "state": "WORKING",
                            "client_order_id": working_row.get("client_order_id"),
                            "broker_order_id": working_row.get("broker_order_id"),
                        }
                    else:
                        existing["state"] = "WORKING"
                        if working_row.get("broker_order_id"):
                            existing["broker_order_id"] = working_row["broker_order_id"]
                        if working_row.get("client_order_id"):
                            existing["client_order_id"] = working_row["client_order_id"]
                    self._sl_attention.discard(position.symbol)
                else:
                    active_sl = False
                    if existing is not None and existing.get("state") in (
                        "PENDING",
                        "SENT",
                        "ACKNOWLEDGED",
                        "WORKING",
                        "SAFE",
                    ):
                        existing["state"] = "FAILED"
                        existing["broker_order_id"] = None
            if active_sl:
                continue
            if not self._reconciliation.blocks_live:
                self._place_protective_stop(position.symbol)
            elif position.symbol not in self._sl_attention:
                self._sl_attention.add(position.symbol)
                self._journal.record(
                    "UNPROTECTED_LIVE_POSITION",
                    symbol=position.symbol,
                    quantity=abs(position.quantity),
                    reason="open position without protective stop while reconciliation blocked",
                )
        return self._reconciliation

    def _reseed_ledger_capital(self) -> None:
        """Adopt the venue's cash as the ledger basis (LIVE, flat, once).

        Uses the adapter's ``funds()`` when present. Called only from
        ``reconcile_now`` (bounded cadence) and only when the ledger book is
        fully flat, so the venue number can never inflate a margined book.
        """
        if self._mode != ExecutionMode.LIVE or self._capital_reseed_done:
            return
        if not all(p.flat for p in self._ledger.all_positions()):
            # Wait for a flat reading — do not burn the one-shot on a
            # margined number, and do not let it drift into a mismatch.
            return
        funds_fn = getattr(self._broker, "funds", None)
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
            # Either the venue withheld usable funds or the book flipped mid
            # call: the next reconciliation retries while still flat.
            return
        self._capital_reseed_done = True
        self._journal.record(
            "CAPITAL_RESEEDED",
            broker=self._broker.name if self._broker else "",
            equity=equity,
        )
