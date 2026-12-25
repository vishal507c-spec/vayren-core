"""LiveTradingService — Strategy Lab → LIVE bridge (00_app composition).

Owns UI-driven live/paper trading over the EXISTING execution stack, one
:class:`LiveSession` per symbol (independent OBR state per stock by
construction). The strategy is NEVER copied: the same
``StrategyRecord.code`` that Strategy Lab compiles is compiled here and
driven through the same ``LiveStrategyDriver.on_candle → logic.on_bar``
path the backtest uses (``execute_bars`` calls the identical method).

Safety posture (mirrors the repo's fail-closed layers):
- PAPER is the default; LIVE needs explicit confirmation + session arming.
- START validates everything first and returns exact blockers; the UI
  disables START while any blocker exists.
- STOP halts ticking immediately (no new signals), disarms, stops every
  session, then persists. Already-submitted orders stay tracked in the
  persisted engine snapshot and reconcile before any restart.
- PAPER restarts are clean (paper venues are in-memory; DB history rebuilds
  windows). LIVE checkpoints are NEVER auto-dropped — a mismatch blocks
  with reasons until the operator resolves it.
- Secrets are never touched here (broker resolution stays inside the
  session); nothing credential-like is logged or exposed in snapshots.
"""

from __future__ import annotations

import contextlib
import inspect
import json
import logging
import math
import os
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast

from app.observable import IntervalTimer, Signal
from app.services.tick_master_service import apply_to_registry
from broker.error_taxonomy import redact
from broker.market_data_fanout import MarketDataFanout
from execution import (
    ExecutionMode,  # pyright: ignore[reportAttributeAccessIssue]
    LiveSession,  # pyright: ignore[reportAttributeAccessIssue]
    SessionConfig,  # pyright: ignore[reportAttributeAccessIssue]
    SqliteTailProvider,  # pyright: ignore[reportAttributeAccessIssue]
)
from execution.modes import ModeGates  # pyright: ignore[reportMissingImports]
from market import Bar, SymbolRepository  # pyright: ignore[reportAttributeAccessIssue]
from risk import RiskPolicy  # pyright: ignore[reportAttributeAccessIssue]
from risk.sizing import (
    BROKER_CAPITAL_UNAVAILABLE,
    LEVERAGE_MULTIPLIER,
    PER_TRADE_RISK_PCT,
    READY,
    BrokerCapital,
)
from strategy import StrategyDefinition, StrategyParameters
from strategy.instrument_master import TickSizeRegistry, catalog_path
from strategy.language.compiler import compile_strategy
from strategy.language.storage import (
    StrategyRecord,
    list_strategies,
    load_strategy_record,
)
from strategy.language.storage import (
    strategy_dir as resolve_strategy_dir,
)
from strategy.universe_store import StrategyUniverseStore, UniverseStoreError

# Backward-compatible default: the shared resolver picks env var → data_dir →
# per-user folder. Kept as a module constant because callers and the public
# ``__all__`` reference it; it is no longer a hardcoded drive letter.
DEFAULT_STRATEGY_DIR = resolve_strategy_dir(None)
_WARMUP_BARS = 120
_ACTIVITY_CAP = 500
# Market-data pump cadence. 1s let FYERS tick bursts overflow the 50k
# upstream buffer (MARKET_QUEUE_OVERFLOW). 200ms keeps the fanout drained
# without touching strategy logic (candles still evaluate on close only).
_TICK_MS = 100
#: Bounded START-time order-WebSocket proof (the adapter waits, never retries).
_LIVE_ORDER_STREAM_VERIFY_TIMEOUT_S = 1.0
#: A venue mark stays "live" only while ticks keep arriving. The window is
#: wider than the 1 s poll (an illiquid symbol must not flip stale between
#: trades) yet far shorter than a session, so a dead socket can never keep
#: presenting the last price of a previous run as current market data.
_VENUE_TZ = timezone(timedelta(hours=5, minutes=30))
_LIVE_MARK_MAX_AGE_S = 180.0

#: Recovery phases that mean the operator still has an interrupted run to
#: resolve. A restart while desired==RUNNING is the normal way to enter one.
_RECOVERY_PENDING_PHASES = frozenset({"RECOVERING", "AWAITING_OPERATOR", "BLOCKED", "FAILED"})
_RECOVERY_PHASE_NOT_REQUIRED = "NOT_REQUIRED"
_RECOVERY_PHASE_RECOVERING = "RECOVERING"
_RECOVERY_PHASE_AWAITING = "AWAITING_OPERATOR"
_RECOVERY_PHASE_BLOCKED = "BLOCKED"
_RECOVERY_PHASE_FAILED = "FAILED"
_RECOVERY_PHASE_COMPLETE = "COMPLETE"
_RECOVERY_AUTH_PHASES = frozenset(
    {_RECOVERY_PHASE_AWAITING, _RECOVERY_PHASE_BLOCKED, _RECOVERY_PHASE_FAILED}
)
_RECOVERY_CODE_RESTART = "GATEWAY_RESTART_WHILE_RUNNING"
_RECOVERY_CODE_BLOCKED = "RESUME_BLOCKED"
_RECOVERY_CODE_TICK_FAILED = "WORKER_TICK_FAILED"

#: Strategy-owned checkpoint fields. An execution-only inspection session
#: (idle/broker reconciliation) may update orders/fills/positions, but it must
#: never replace candle windows, replay progress, or strategy attribution.
_STRATEGY_CHECKPOINT_KEYS = (
    "windows",
    "session_date",
    "seen_candle_stamps",
    "seen_candle_keys",
    "strategy_positions",
    "pending_strategy_attributions",
    "checkpoint_authoritative",
    "recovery",
)


def _planned_short_levels(engine: Any, ref_high: Any) -> tuple[float | None, float | None]:
    """Planned entry/stop for an armed OBR SLM SELL (display projection only).

    The break candle only arms ``ccSellSet``/``ccSellLow``; the engine sets
    ``entryPrice``/``slPrice`` on a later bar when the SLM fills. The planned
    levels are already deterministic at arm time: the fill will use the same
    slippage-adjusted ``ccSellLow`` and the REF high as the stop (see
    ``obr_c1c4_engine.py`` LAYER 7). Returning them here lets the watchlist
    size risk on the break-candle close without mutating engine state or
    changing any trigger rule. Execution levels always take precedence at
    the call site.
    """
    if not getattr(engine, "ccSellSet", False):
        return None, None
    cc_sell_low = getattr(engine, "ccSellLow", None)
    if cc_sell_low is None or ref_high is None:
        return None, None
    price_fn = getattr(engine, "_sell_entry_price", None)
    if price_fn is None:
        return None, None
    slippage = getattr(getattr(engine, "cfg", None), "sellSlippagePct", 0.0)
    try:
        planned_entry = float(price_fn(float(cc_sell_low), float(slippage)))
        planned_stop = float(ref_high)
    except (TypeError, ValueError):
        return None, None
    if planned_entry <= 0.0 or planned_stop <= 0.0:
        return None, None
    return planned_entry, planned_stop


def _visible_reference_levels(engine: Any, today: date) -> tuple[Any | None, Any | None]:
    """Return today's captured REF high/low, or ``(None, None)`` when not valid.

    The engine captures the reference ON the reference candle's close
    (``candleCount == refIndex - 1``); requiring a later bar delayed a valid
    REF by one candle. Yesterday's retained levels are hidden on the first two
    bars of the new day. Availability is not entry readiness.
    """
    ref_index = getattr(getattr(engine, "cfg", None), "refIndex", 3)
    try:
        ref_index = int(ref_index)
        candle_count = int(getattr(engine, "candleCount", 0) or 0)
    except (TypeError, ValueError):
        return None, None
    if getattr(engine, "prev_date_key", None) != today:
        return None, None
    if not getattr(engine, "refSet", False):
        return None, None
    if candle_count < ref_index - 1:
        return None, None
    high = getattr(engine, "refHigh", None)
    low = getattr(engine, "refLow", None)
    if high is None or low is None:
        return None, None
    return high, low


#: LIVE event categories — the fixed filter vocabulary the native UI renders.
#: Every activity entry carries exactly one; unknown journal kinds land in
#: SYSTEM rather than inventing a new bucket the UI cannot render.
_EVENT_CATEGORIES = ("BROKER", "MARKET DATA", "STRATEGY", "ORDERS", "RISK", "SYSTEM")

#: Journal-kind prefixes mapped to their category (first match wins).
_KIND_CATEGORY_PREFIXES = (
    ("BROKER_", "BROKER"),
    ("VENUE_", "BROKER"),
    ("ACCOUNT_", "BROKER"),
    ("CONNECTION_", "BROKER"),
    ("LOGIN_", "BROKER"),
    ("DATA_", "MARKET DATA"),
    ("FEED_", "MARKET DATA"),
    ("MARKET_DATA_", "MARKET DATA"),
    ("STALE_DATA", "MARKET DATA"),
    ("SIGNAL_", "STRATEGY"),
    ("STRATEGY_", "STRATEGY"),
    ("REFERENCE_", "STRATEGY"),
    ("BREAK_", "STRATEGY"),
    ("WARMUP_", "STRATEGY"),
    ("ORDER_", "ORDERS"),
    ("FILL", "ORDERS"),
    ("POSITION_", "ORDERS"),
    ("SL_", "ORDERS"),
    ("RISK_", "RISK"),
)


def _category_for_kind(kind: str) -> str:
    """Map a journal kind to its fixed UI category (default SYSTEM)."""
    name = str(kind or "").upper()
    for prefix, category in _KIND_CATEGORY_PREFIXES:
        if name.startswith(prefix):
            return category
    return "SYSTEM"


def _category_for_event(text: str) -> str:
    """Map a free-text recorded event to its fixed UI category."""
    name = str(text or "").upper()
    if "RISK" in name or "DENIED" in name:
        return "RISK"
    if "ORDER" in name or "FILL" in name or " SL" in name or name.startswith("SL "):
        return "ORDERS"
    if "SIGNAL" in name or "BREAK" in name or "REFERENCE" in name or "STRATEGY" in name:
        return "STRATEGY"
    if "MARKET DATA" in name or "FEED" in name or "QUOTE" in name:
        return "MARKET DATA"
    if "BROKER" in name or "VENUE" in name or "ACCOUNT" in name:
        return "BROKER"
    return "SYSTEM"


def _clean_symbol(symbol: str) -> str:
    """Strip the venue prefix (``NSE:KAYNES`` → ``KAYNES``) for store lookups."""
    return str(symbol or "").split(":")[-1].strip().upper()


def _as_float(value: Any) -> float | None:
    """Defensive float coercion — non-numbers become ``None``, never 0.0."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


class _SharedReadOnlyBrokerView:
    """Per-pass read-only cache so multi-symbol reconcile reuses one broker fetch."""

    def __init__(self, adapter: Any) -> None:
        self._adapter = adapter
        self._pass_key: tuple[int, int] | None = None
        self._snap_result: tuple[Any, ...] | None = None
        self._snap_error: BaseException | None = None
        self._positions_result: list[dict[str, Any]] | None = None
        self._positions_error: BaseException | None = None
        self._orders_result: list[dict[str, Any]] | None = None
        self._orders_error: BaseException | None = None
        self._trades_result: list[dict[str, Any]] | None = None
        self._trades_error: BaseException | None = None
        self._funds_result: Any = None
        self._funds_loaded = False
        self._order_states: dict[str, dict[str, Any] | None] = {}
        self._seeded_pairs: set[tuple[str, str, str]] = set()

    def _current_key(self) -> tuple[int, int]:
        return (
            int(getattr(self._adapter, "_order_ws_messages_received", 0) or 0),
            int(getattr(self._adapter, "_account_snapshot_epoch", 0) or 0),
        )

    def _sync_epoch(self) -> None:
        key = self._current_key()
        if key != self._pass_key:
            self._pass_key = key
            self._snap_result = None
            self._snap_error = None
            self._positions_result = None
            self._positions_error = None
            self._orders_result = None
            self._orders_error = None
            self._trades_result = None
            self._trades_error = None
            self._funds_result = None
            self._funds_loaded = False
            self._order_states.clear()

    @property
    def _order_ws_messages_received(self) -> int:
        return int(getattr(self._adapter, "_order_ws_messages_received", 0) or 0)

    @property
    def _account_snapshot_epoch(self) -> int:
        return int(getattr(self._adapter, "_account_snapshot_epoch", 0) or 0)

    @property
    def name(self) -> str:
        return str(getattr(self._adapter, "name", "") or "")

    @property
    def connected(self) -> bool:
        return bool(getattr(self._adapter, "connected", False))

    @property
    def account_id(self) -> str:
        return str(getattr(self._adapter, "account_id", "") or "")

    @property
    def capabilities(self) -> Any:
        return getattr(self._adapter, "capabilities", ())

    def health(self) -> tuple[bool, str]:
        fn = getattr(self._adapter, "health", None)
        if callable(fn):
            return cast(tuple[bool, str], fn())
        return (self.connected, "")

    def seed_known_orders(self, pairs: list[tuple[str, str, str]]) -> None:
        fn = getattr(self._adapter, "seed_known_orders", None)
        if not callable(fn):
            return
        new_pairs = [p for p in pairs if p not in self._seeded_pairs]
        if not new_pairs:
            return
        self._seeded_pairs.update(new_pairs)
        fn(new_pairs)

    def positions(self) -> list[dict[str, Any]]:
        self._sync_epoch()
        if self._positions_error is not None:
            raise self._positions_error
        if self._positions_result is None:
            try:
                self._positions_result = [dict(r) for r in (self._adapter.positions() or [])]
            except BaseException as exc:
                self._positions_error = exc
                raise
        return [dict(r) for r in self._positions_result]

    def open_orders(self) -> list[dict[str, Any]]:
        self._sync_epoch()
        if self._orders_error is not None:
            raise self._orders_error
        if self._orders_result is None:
            try:
                self._orders_result = [dict(r) for r in (self._adapter.open_orders() or [])]
            except BaseException as exc:
                self._orders_error = exc
                raise
        return [dict(r) for r in self._orders_result]

    def reconciliation_snapshot(self) -> tuple[Any, ...]:
        self._sync_epoch()
        if self._snap_error is not None:
            raise self._snap_error
        if self._snap_result is None:
            reader = getattr(self._adapter, "reconciliation_snapshot", None)
            try:
                if callable(reader):
                    raw = reader()
                    if isinstance(raw, tuple):
                        self._snap_result = tuple(
                            [dict(r) if isinstance(r, dict) else r for r in item]
                            if isinstance(item, list)
                            else item
                            for item in raw
                        )
                    else:
                        self._snap_result = (self.positions(), self.open_orders())
                else:
                    self._snap_result = (self.positions(), self.open_orders())
            except BaseException as exc:
                self._snap_error = exc
                raise
        return tuple(
            [dict(r) if isinstance(r, dict) else r for r in item]
            if isinstance(item, list)
            else item
            for item in self._snap_result
        )

    def trades(self) -> list[dict[str, Any]]:
        self._sync_epoch()
        if self._trades_error is not None:
            raise self._trades_error
        if self._trades_result is None:
            fn = getattr(self._adapter, "trades", None)
            if not callable(fn):
                self._trades_error = NotImplementedError("trades unavailable")
                raise self._trades_error
            try:
                raw = fn()
                self._trades_result = (
                    [dict(r) for r in (raw or [])] if isinstance(raw, list) else []
                )
            except BaseException as exc:
                self._trades_error = exc
                raise
        return [dict(r) for r in self._trades_result]

    def funds(self) -> Any:
        self._sync_epoch()
        if not self._funds_loaded:
            fn = getattr(self._adapter, "funds", None)
            if callable(fn):
                self._funds_result = fn()
            self._funds_loaded = True
        return (
            dict(self._funds_result) if isinstance(self._funds_result, dict) else self._funds_result
        )

    def order_state(self, broker_order_id: str) -> dict[str, Any] | None:
        self._sync_epoch()
        if broker_order_id not in self._order_states:
            fn = getattr(self._adapter, "order_state", None)
            val = fn(broker_order_id) if callable(fn) else None
            self._order_states[broker_order_id] = dict(val) if isinstance(val, dict) else None
        cached = self._order_states[broker_order_id]
        return dict(cached) if isinstance(cached, dict) else None


def _risk_limit_text(value: float | int | None) -> str:
    """Operator-facing risk limit: ``None`` is an explicit uncapped policy."""
    return "UNCAPPED (DYNAMIC)" if value is None else f"{value:g}"


def format_duration(seconds: int | float) -> str:
    """Format elapsed seconds as HH:MM:SS."""
    secs = max(0, int(seconds))
    hrs = secs // 3600
    mins = (secs % 3600) // 60
    s = secs % 60
    return f"{hrs:02d}:{mins:02d}:{s:02d}"


class CapitalRiskEngine:
    """Authoritative capital risk sizing engine for Live Trading.

    Formula (single implementation lives in ``risk.sizing`` — this class
    only projects it for the UI/watchlist path, never restates it)::

        effective_capital = raw_capital * leverage
        max_allowed_risk = effective_capital * per_trade_risk_pct
        risk_per_share = abs(stop_price - entry_price)
        qty = floor(max_allowed_risk / risk_per_share)

    ``raw_capital`` is fed from REAL broker available capital in LIVE mode
    (see ``LiveTradingService._refresh_risk_capital``); it is NEVER left on
    a hardcoded default for live sizing — without broker capital the
    service reports NOT READY and sizes nothing.
    """

    def __init__(
        self,
        raw_capital: float = 100_000.0,
        leverage: float = LEVERAGE_MULTIPLIER,
        per_trade_risk_pct: float = PER_TRADE_RISK_PCT,
    ) -> None:
        self.raw_capital = float(raw_capital)
        self.leverage = float(leverage)
        self.per_trade_risk_pct = float(per_trade_risk_pct)

    @property
    def effective_capital(self) -> float:
        return self.raw_capital * self.leverage

    @property
    def max_allowed_risk(self) -> float:
        return self.effective_capital * self.per_trade_risk_pct

    def compute_qty(self, entry_price: float, stop_price: float) -> tuple[int, float, float, float]:
        risk_per_share = abs(stop_price - entry_price)
        if risk_per_share <= 0:
            return 0, 0.0, 0.0, 0.0
        max_risk = self.max_allowed_risk
        qty = int(math.floor(max_risk / risk_per_share))
        planned_risk = qty * risk_per_share
        risk_util = (planned_risk / max_risk) * 100.0 if max_risk > 0 else 0.0
        return qty, risk_per_share, planned_risk, risk_util

    def validate_planned_risk(
        self, qty: int, entry_price: float, stop_price: float
    ) -> tuple[bool, str]:
        risk_per_share = abs(stop_price - entry_price)
        planned = qty * risk_per_share
        max_risk = self.max_allowed_risk
        if planned <= max_risk:
            pct_str = f"{self.per_trade_risk_pct * 100:.2f}%"
            return (
                True,
                f"Position size within risk limit (≤ {pct_str} of capital)",
            )
        return False, f"Position risk ₹{planned:.2f} exceeds limit ₹{max_risk:.2f}"


class LiveConfigError(RuntimeError):
    """START rejected — UI shows the reasons, nothing was started."""


@dataclass
class LiveTradeConfig:
    """UI-owned session setup. Plain data; restored on reopen, never auto-started.

    NOTE: ``capital`` defaults to ₹10,00,000 for the LIVE tab while the Lab
    defaults to ₹10,000 — different surfaces, different sizing basis. Do not
    "unify" them without updating both tabs' copy.
    """

    strategy_name: str = ""
    symbols: tuple[str, ...] = ()
    timeframe: str = ""
    mode: str = "BACKTEST"
    quantity: float = 1.0
    capital: float = 1_000_000.0


class LiveSessionStore:
    """Atomic JSON persistence for live config + checkpoints (no secrets)."""

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)

    @property
    def path(self) -> Path:
        return self._path

    def load(self) -> dict[str, Any]:
        try:
            raw = self._path.read_text(encoding="utf-8")
        except OSError:
            return {}
        try:
            data = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            logging.getLogger(__name__).warning(
                "live session file %s is corrupt; starting fresh", self._path
            )
            return {}
        return data if isinstance(data, dict) else {}

    def save(self, data: dict[str, Any]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        text = json.dumps(data, indent=1)
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            with contextlib.suppress(OSError):
                os.fsync(handle.fileno())
        tmp.replace(self._path)
        with contextlib.suppress(OSError):
            dir_fd = os.open(str(self._path.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)


def _utcnow_iso() -> str:
    import datetime

    return datetime.datetime.now(datetime.UTC).isoformat()


def _ist_session_date() -> str:
    """Current IST trading-session date, matching the session checkpoint."""
    return datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%Y-%m-%d")


def _current_session_order(engine: Any, symbol: str, session_date: str) -> Any | None:
    """Latest order of ``symbol`` created in the given IST session.

    Orders restored from older checkpoints carry an empty session_date and
    are deliberately excluded: they are history, not today's status.
    """
    orders = [
        order
        for order in getattr(engine, "_orders", {}).values()
        if getattr(order, "symbol", "") == symbol
        and str(getattr(order, "session_date", "") or "") == session_date
    ]
    return orders[-1] if orders else None


class LiveTradingService:
    """Owns UI-driven sessions. Pure composition — no strategy math here."""

    state_changed = Signal()

    def __init__(
        self,
        data_dir: str | Path,
        strategy_dir: str | Path | None = None,
        selection_service: Any | None = None,
        broker_manager: Any | None = None,
    ) -> None:
        self._data_dir = Path(data_dir)
        self._strategy_dir = Path(strategy_dir) if strategy_dir else Path(DEFAULT_STRATEGY_DIR)
        self._selection = selection_service
        self._broker_manager = broker_manager
        self._repository = SymbolRepository(self._data_dir)
        self._store = LiveSessionStore(self._data_dir / "live" / "live_session.json")
        # Phase 1 strategy-scoped universes: strategy_id -> saved NSE symbols.
        # The store is the universe authority; the registry declaration and
        # the market-store discovery are never consulted as fallbacks here.
        self._universes = StrategyUniverseStore(self._data_dir / "live" / "strategy_universes.json")
        self._config = LiveTradeConfig()
        self._sessions: dict[str, LiveSession] = {}
        self._session_dirs: dict[str, Path] = {}
        self._journal_cursors: dict[str, int] = {}
        self._activity: deque[dict[str, Any]] = deque(maxlen=_ACTIVITY_CAP)
        self._marks: dict[str, float] = {}
        self._mark_times: dict[str, str] = {}
        # Provenance of each mark. A price copied from a local candle tail is
        # NOT a live tick; only marks written by a venue-backed provider (or
        # an explicit ``set_live_price`` push) may ever be labelled live.
        self._mark_sources: dict[str, str] = {}
        # Monotonic receipt epoch of the last NEW venue tick per alias. It is
        # deliberately not refreshed on every poll: a silent socket must age
        # the mark instead of looking fresh because the UI read it again.
        self._mark_epochs: dict[str, float] = {}
        self._mark_seen_ticks: dict[str, str] = {}
        self._prev_closes: dict[str, float] = {}
        self._open_since: dict[str, str] = {}
        self._last_signal: dict[str, str] = {}
        self._last_signal_side: dict[str, str] = {}
        self._signals_blocked: int = 0
        self._status = "STOPPED"
        self._status_reason = ""
        # Durable last-failure memory: the exact reason/timestamp of the
        # most recent ERROR, kept separate from the current _status_reason
        # so a restored STOPPED service still tells the operator WHY the
        # last run failed (Dec-16: reason existed only in RAM and the
        # health surface could not show it).
        self._last_error_reason = ""
        self._last_error_at = ""
        # Desired state is durable operator intent; observed status is what
        # this process is actually doing. They are persisted separately so a
        # gateway restart can never silently turn an interrupted LIVE run into
        # a clean STOPPED with no recovery story.
        self._desired_status = "STOPPED"
        self._desired_armed = False
        self._recovery_phase = _RECOVERY_PHASE_NOT_REQUIRED
        self._recovery_reason_code = ""
        self._recovery_reasons: tuple[str, ...] = ()
        self._recovery_interrupted_at = ""
        self._recovery_recovered_at = ""
        self._recovery_attempts = 0
        self._recovery_last_error = ""
        self._recovery_reconciliation = "NOT_RUN"
        self._last_reconciliation: dict[str, Any] = {}
        self._last_reconciled_positions: list[dict[str, Any]] = []
        self._last_reconciled_orders: list[dict[str, Any]] = []
        self._cp_persist_lock = threading.Lock()
        self._cp_fallback_cache: tuple[tuple[str, tuple[int, int] | None], Any] | None = None
        self._market_fanouts: list[MarketDataFanout] = []
        # True only after this process actually started the interval worker.
        # A manually-set RUNNING status in diagnostics/tests must not be
        # mistaken for a live worker that died.
        self._worker_started = False
        # Failed-START blockers are stored separately from genuine stop/error
        # reasons so they can be retired the moment the live validation no
        # longer reports them (broker reconnect, venue activation, data sync).
        self._blocked_start_reason = ""
        self._confirmed_live_at = ""
        self._strategy_version = ""
        self._feed_kind = "none"
        self._account_state: dict[str, Any] = {"ready": False, "reason": "session not running"}
        self._live_venue_id = ""
        self._validate_key: tuple | None = None
        self._validate_cache: tuple[str, ...] | None = None
        self._avail_strat_key: tuple | None = None
        self._avail_strat_files: tuple[str, ...] | None = None
        self._avail_strat_dir: Path | None = None
        self._avail_strat_dir_base: tuple[str, str] | None = None
        self._chart_cache_key: tuple | None = None
        self._chart_cache: tuple[Bar, ...] | None = None
        self._quotes_reader: Any | None = None
        self._compiled_cache: dict[str, tuple[str, Any]] = {}
        self._tick_count = 0
        # SYSTEM broker view (attached per poll by headless — never owned
        # here): last connectivity key for cache invalidation + last seen
        # triple for connect/disconnect transition records.
        self._last_broker_key: tuple = ()
        self._last_broker_seen: tuple = ()
        self._selected_symbol: str = "NSE:KAYNES"
        self._risk_engine: CapitalRiskEngine = CapitalRiskEngine()
        # Phase-7 unified eligibility: operator ARM mirror (headless sets it
        # alongside its own flag) + enforcement posture (default off — strict
        # evaluation needs configured mappings; diagnostics always available).
        self.armed: bool = False
        self._account_confirmed: bool = False
        self._confirmed_account_id: str = ""
        self._eligibility_enforcement: bool = False
        self._eligibility_mappings: Any = None
        self._eligibility_mappings_mtime: float | None = None
        # Phase-3 LIVE capital truth: resolved fresh on every snapshot from
        # the venue (LIVE) or the simulated source (PAPER). Sizing runs ONLY
        # while this holds a valid reading — otherwise the service reports
        # NOT READY and computes no quantity.
        self._risk_capital: BrokerCapital | None = None
        self._risk_status: str = "NOT READY"
        self._risk_reason: str = BROKER_CAPITAL_UNAVAILABLE
        self._started_at: str = ""
        self._stopped_at: str = ""
        self._session_start_epoch: float | None = None
        self._session_stop_epoch: float | None = None
        self._elapsed_seconds: int = 0
        self._signals_generated: int = 0
        self._timer = IntervalTimer(_TICK_MS, self.tick)
        # Exchange tick sizes for every LIVE symbol (single in-memory source;
        # order dispatch never downloads the symbol master). Loaded from the
        # existing cached NSE master; a missing/invalid tick blocks new
        # entries for that symbol with an exact reason (fail-closed).
        self._tick_registry = TickSizeRegistry(catalog_path(self._data_dir))
        # Local cache read only (no network on the trading path): the FYERS
        # tick master is refreshed pre-market by the daily startup phase.
        apply_to_registry(self._tick_registry, self._data_dir)
        # Optional shared-memory tick ring (Phase-3 IPC, opt-in via
        # VAYREN_MARKET_RING=1): fanout mirrors pumped quotes here for the
        # independent candle-engine process. Default off = no behavior change.
        self._ring_producer: Any = None
        # Async lifecycle coordination (gateway worker thread + poll thread):
        # _lifecycle_gen increments on EVERY start/stop transition so a
        # STOP racing a START build wins deterministically (the loser sees a
        # stale gen and aborts before RUNNING/timer-start). _state_lock
        # guards the short _status/_sessions handoffs only — never held
        # across network work, so snapshot() stays responsive.
        self._lifecycle_gen: int = 0
        self._state_lock = threading.Lock()
        self._tick_lock = threading.Lock()
        # Latest lifecycle progress (stage/detail) for snapshot readers.
        self._lifecycle_progress: dict[str, Any] = {}
        self._restore_config()

    def _journal_tick_readiness(self) -> None:
        """START-time tick-master readiness (independent of Auto-Start)."""
        status = self._tick_registry.status()
        logging.getLogger(__name__).info(
            "TICK_MASTER_READINESS source=%s symbols=%s invalid=%s instrument_date=%s",
            status.get("source", ""),
            status.get("symbols_with_tick_size", 0),
            status.get("invalid", False),
            status.get("instrument_date", ""),
        )

    def _attach_market_ring(self, fanout: MarketDataFanout) -> None:
        """Mirror fanout quotes into the shared-memory ring when enabled.

        Opt-in (``VAYREN_MARKET_RING=1``) so default production behavior is
        unchanged; failures degrade to in-process-only distribution with a
        logged warning — never a trading-path failure.
        """
        if os.environ.get("VAYREN_MARKET_RING", "").strip() != "1":
            return
        if self._ring_producer is None:
            try:
                from broker.market_data_ring import RingProducer

                name = os.environ.get("VAYREN_MARKET_RING_NAME", "").strip() or "vayren_tick_ring"
                capacity = int(os.environ.get("VAYREN_MARKET_RING_CAPACITY", "65536") or 65536)
                self._ring_producer = RingProducer(name, capacity=max(1024, capacity))
            except Exception as exc:  # noqa: BLE001 - brief says degrade, never break trading
                logging.getLogger(__name__).warning(
                    "market ring unavailable, in-process only: %s", exc
                )
                return
        fanout.set_ring_producer(self._ring_producer)

    def select_symbol(self, symbol: str) -> None:
        """Select a symbol for detailed inspection on the LIVE screen."""
        if symbol:
            self._selected_symbol = str(symbol).strip()
            self.state_changed.emit()

    def note_armed(self, armed: bool) -> None:
        """Mirror the operator ARM ceremony (set by headless per action)."""
        self.armed = bool(armed)

    def is_account_confirmed(self) -> bool:
        """Evaluate whether the broker account is legitimately confirmed.

        Satisfied when:
        1. Explicitly confirmed via confirm_account(), OR
        2. Connected broker venue reports a valid non-empty account ID and
           the account health check is not in a FAILED state.
        """
        if self._account_confirmed:
            view = self._broker_view()
            if isinstance(view, dict) and view.get("connected"):
                current_acc = str(view.get("account_id", "") or "").strip()
                if (
                    self._confirmed_account_id
                    and current_acc
                    and current_acc != self._confirmed_account_id
                ):
                    self._account_confirmed = False
                    self._confirmed_account_id = ""
                    return False
            return True
        view = self._broker_view()
        if not (isinstance(view, dict) and view.get("connected")):
            return False
        acc_id = str(view.get("account_id", "") or "").strip()
        if not acc_id:
            return False
        manager = self._broker_manager
        if manager is not None:
            name = self.broker_name()
            state = manager.state(name) or {}
            checks = state.get("checks", {})
            if isinstance(checks, dict) and str(checks.get("account", "") or "").startswith(
                "FAILED"
            ):
                return False
        return True

    def confirm_account(self, account_id: str = "") -> None:
        """Operator or system confirmation of the live trading account."""
        self._account_confirmed = True
        if account_id:
            self._confirmed_account_id = str(account_id).strip()
        self._persist_config()
        self.invalidate_validation_cache()
        self.state_changed.emit()

    def clear_account_confirmation(self) -> None:
        """Clear account confirmation (e.g. on broker switch or disconnect)."""
        self._account_confirmed = False
        self._confirmed_account_id = ""
        self._persist_config()
        self.invalidate_validation_cache()
        self.state_changed.emit()

    def confirm_live_execution(self) -> None:
        """Record explicit operator consent for LIVE execution.

        This is the persistent LIVE ARMED state: it arms every live session
        already built (so toggling ARM while a run is active re-permits new
        orders), and START itself requires it. It never places an order.
        """
        self._confirmed_live_at = _utcnow_iso()
        self.armed = True
        self._desired_armed = True
        with self._state_lock:
            sessions = list(self._sessions.values())
        for session in sessions:
            with contextlib.suppress(Exception):
                session.arm(f"operator armed at {self._confirmed_live_at}")
        self.invalidate_validation_cache()
        self.state_changed.emit()

    def clear_live_confirmation(self) -> None:
        """Clear operator consent AND disarm every live session.

        Disarming is the safety-relevant half: a cleared consent flag that
        left sessions armed would still let orders dispatch. Working orders
        are never cancelled here — only new dispatch is blocked.
        """
        self._confirmed_live_at = ""
        self.armed = False
        self._desired_armed = False
        with self._state_lock:
            sessions = list(self._sessions.values())
        for session in sessions:
            with contextlib.suppress(Exception):
                session.disarm("operator consent cleared")
        self.invalidate_validation_cache()
        self.state_changed.emit()

    def disarm_live_execution(self, reason: str = "operator disarmed") -> None:
        """Persistent LIVE ARMED OFF: clear consent + disarm, persist intent."""
        self.clear_live_confirmation()
        with contextlib.suppress(Exception):
            self._persist()
        self._record_activity(
            self._config.strategy_name or "session",
            "",
            f"LIVE DISARMED — {reason}",
            "info",
            "SYSTEM",
        )

    def is_live_confirmed(self) -> bool:
        """Whether explicit operator consent has been given."""
        return bool(self._confirmed_live_at)

    def _bind_runtime_provider(self) -> None:
        """Publish LIVE runtime facts to the broker manager (read-only).

        The manager used to report `live_armed=False, strategy_running=False`
        as hardcoded literals, so an armed, running LIVE session rendered as
        disarmed. It must never INFER either fact: consent comes only from
        `is_live_confirmed()` and the session state only from `_status`.
        """
        if self._broker_manager is None:
            return
        setter = getattr(self._broker_manager, "set_runtime_provider", None)
        if callable(setter):
            setter(self._runtime_state)

    def _runtime_state(self) -> dict[str, Any]:
        """Authoritative LIVE arming + session facts for status projections."""
        return {
            "live_armed": bool(self.is_live_confirmed()),
            "strategy_running": self._status == "RUNNING",
            "session_status": self._status,
            "consent_confirmed_at": str(self._confirmed_live_at or ""),
            "recovery_phase": getattr(self, "_recovery_phase", _RECOVERY_PHASE_NOT_REQUIRED),
            "recovery_required": getattr(self, "_recovery_phase", _RECOVERY_PHASE_NOT_REQUIRED)
            in _RECOVERY_PENDING_PHASES,
        }

    # ── desired vs observed state + recovery machine ────────────────────

    @property
    def desired_status(self) -> str:
        """Durable operator intent, independent of what this process observes."""
        return self._desired_status

    @property
    def recovery_pending(self) -> bool:
        """An interrupted run still needs explicit operator authorization."""
        return (
            self._desired_status == "RUNNING"
            and self._status != "RUNNING"
            and self._recovery_phase in _RECOVERY_PENDING_PHASES
        )

    def _set_recovery(
        self,
        phase: str,
        *,
        code: str = "",
        reasons: tuple[str, ...] = (),
        reconciliation: str | None = None,
        error: str = "",
    ) -> None:
        self._recovery_phase = phase
        self._recovery_reason_code = code
        self._recovery_reasons = tuple(reasons)
        if reconciliation is not None:
            self._recovery_reconciliation = reconciliation
        if error:
            self._recovery_last_error = error

    def _desired_state_dict(self) -> dict[str, Any]:
        return {
            "status": self._desired_status,
            "armed": bool(self._desired_armed or (self._status == "RUNNING" and self.armed)),
            "mode": self._config.mode,
            "strategy_name": self._config.strategy_name,
            "symbols": list(self._config.symbols),
            "timeframe": self._config.timeframe,
            "updated_at": _utcnow_iso(),
        }

    def recovery_status(self) -> dict[str, Any]:
        """Operator-visible recovery story; no secrets, no inferred success."""
        return {
            "phase": self._recovery_phase,
            "required": self.recovery_pending,
            "reason_code": self._recovery_reason_code,
            "reasons": list(self._recovery_reasons),
            "interrupted_at": self._recovery_interrupted_at,
            "recovered_at": self._recovery_recovered_at,
            "attempts": self._recovery_attempts,
            "last_error": self._recovery_last_error,
            "reconciliation": self._recovery_reconciliation,
            "operator_authorization_required": self._recovery_phase in _RECOVERY_AUTH_PHASES,
        }

    def _begin_resume_attempt(self) -> None:
        """Count one explicit operator resume attempt; never retry by itself."""
        if self._recovery_phase in _RECOVERY_PENDING_PHASES:
            self._recovery_attempts += 1

    def _degrade(self, reason: str, *, code: str = _RECOVERY_CODE_TICK_FAILED) -> None:
        """Stop the worker and report failure instead of a misleading RUNNING.

        Desired state stays RUNNING: the operator asked for a run, this
        process failed it, and the recovery block names the failure. Nothing
        is retried automatically and no order is submitted on the way down.
        """
        if self._status != "RUNNING":
            return
        with contextlib.suppress(Exception):
            self._timer.stop()
        self._worker_started = False
        for session in self._sessions.values():
            with contextlib.suppress(Exception):
                session.disarm(f"degraded: {reason}")
        self._status = "ERROR"
        self._status_reason = f"live worker stopped: {reason}"
        self._blocked_start_reason = ""
        self._desired_status = "RUNNING"
        self._desired_armed = True
        self._recovery_interrupted_at = _utcnow_iso()
        self._recovery_recovered_at = ""
        self._set_recovery(
            _RECOVERY_PHASE_FAILED,
            code=code,
            reasons=(reason,),
            reconciliation="UNKNOWN",
            error=reason,
        )
        # A degraded run is not authorized to resume itself. Even though the
        # operator consented to the original start, the next attempt needs a
        # fresh START with confirmation after they see this failure.
        self._confirmed_live_at = ""
        self.invalidate_validation_cache()
        self._record_activity(
            self._config.strategy_name or "session",
            "",
            f"RECOVERY REQUIRED — {reason}",
            "error",
            "SYSTEM",
        )
        self._persist()
        self.state_changed.emit()

    # ── catalog (Strategy Lab store + watchlist universe, never copied) ──

    def available_strategies(self) -> tuple[str, ...]:
        names: list[str] = []
        known: set[str] = set()

        # 1. Registered strategies (central authority: "OBR", "OBR C1C4" only)
        try:
            from strategy.registry import get_strategy_registry

            reg = get_strategy_registry()
            active = [d for d in reg.list() if d.enabled and (d.status == "ACTIVE" or not d.status)]
            if not active:
                active = list(reg.list())
            for d in active:
                display_name = (d.name or d.id or "").strip()
                if display_name and display_name.lower() not in known:
                    names.append(display_name)
                    known.add(display_name.lower())
                    if d.id:
                        known.add(d.id.lower())
        except Exception:
            pass

        # 2. File-backed library strategies (Strategy Lab store, e.g. "OBR")
        try:
            # Resolving the strategy root walks/creates directories on every
            # call; cache the PATH (not the listing) per data-dir/env while the
            # directory mtime below still detects real library changes.
            dir_base = (str(self._strategy_dir or ""), os.environ.get("VAYREN_STRATEGIES", ""))
            legacy_dir = Path(r"D:\VAYREN_STRATEGIES")
            if self._avail_strat_dir is not None and self._avail_strat_dir_base == dir_base:
                resolved_dir = self._avail_strat_dir
            else:
                target_dir = self._strategy_dir
                if (not target_dir or not Path(target_dir).is_dir()) and legacy_dir.is_dir():
                    target_dir = legacy_dir
                resolved_dir = resolve_strategy_dir(target_dir)
                self._avail_strat_dir = resolved_dir
                self._avail_strat_dir_base = dir_base
            dir_mtime_ns: int | None = None
            with contextlib.suppress(OSError):
                dir_mtime_ns = resolved_dir.stat().st_mtime_ns
            legacy_has_obr = False
            cache_key = (str(resolved_dir), dir_mtime_ns, os.environ.get("VAYREN_STRATEGIES", ""))
            if cache_key == self._avail_strat_key and self._avail_strat_files is not None:
                file_names = list(self._avail_strat_files)
            else:
                file_names = [str(n) for n in (list_strategies(resolved_dir) or [])]
                if (
                    "OBR" not in file_names
                    and legacy_dir.is_dir()
                    and (legacy_dir / "OBR.py").is_file()
                ):
                    file_names.append("OBR")
                    legacy_has_obr = True
                _ = legacy_has_obr
                self._avail_strat_key = cache_key
                self._avail_strat_files = tuple(file_names)

            for name in file_names:
                name_clean = str(name).strip()
                if not name_clean:
                    continue
                try:
                    from strategy.registry import get_strategy_registry

                    reg = get_strategy_registry()
                    if reg.contains(name_clean):
                        defn = reg.get(name_clean)
                        if defn.name:
                            known.add(defn.name.lower())
                        if defn.id:
                            known.add(defn.id.lower())
                        continue
                except Exception:
                    pass
                if name_clean.lower() not in known:
                    names.append(name_clean)
                    known.add(name_clean.lower())
        except Exception:
            pass

        return tuple(names)

    def _resolve_strategy_record(self, name: str | None) -> StrategyRecord | None:
        """Resolve a strategy record from registry or storage.

        Accepts user-facing display name ('OBR C1C4'), canonical id ('obr-c1c4'),
        kind ('obr_c1c4'), or file stem ('OBR').
        """
        if not name or not str(name).strip():
            return None
        target = str(name).strip()
        if target.lower().endswith(".py"):
            target = target[:-3].strip()
        if not target:
            return None

        # 1. Central strategy registry (authoritative)
        try:
            from strategy.registry import get_strategy_registry

            reg = get_strategy_registry(self._strategy_dir)
            if reg.contains(target):
                defn = reg.get(target)
                if defn.source_code:
                    return StrategyRecord(
                        id=defn.id,
                        name=defn.name,
                        code=defn.source_code,
                        created_at="",
                        updated_at="",
                        version=defn.version or "1.0",
                        status=getattr(defn, "status", "ACTIVE") or "ACTIVE",
                    )
                for candidate in (defn.id, defn.name):
                    try:
                        rec = load_strategy_record(candidate, self._strategy_dir)
                        if rec is not None:
                            return rec
                    except Exception:
                        pass
        except Exception:
            pass

        # 2. File-backed library strategies
        try:
            rec = load_strategy_record(target, self._strategy_dir)
            if rec is not None:
                return rec
        except Exception:
            pass

        # 3. Known aliases and normalization fallback
        target_norm = target.lower().replace("_", "-").replace(" ", "-")
        if target_norm in ("obr", "obr-c1c4"):
            try:
                rec = load_strategy_record("OBR", self._strategy_dir)
                if rec is not None:
                    return rec
            except Exception:
                pass

        return None

    def available_symbols(self, strategy_name: str | None = None) -> tuple[str, ...]:
        """Saved universe for one strategy — and nothing else (Phase 1).

        Precedence is flat: the strategy's saved universe, or empty. There
        is deliberately no registry-declaration fallback and no market-store
        discovery fallback here: an unsaved strategy shows the empty state,
        never a global list. Callers needing discovery use the repository
        directly (market-data concern, not strategy configuration).
        """
        strat = strategy_name or self._config.strategy_name
        if not strat:
            return ()
        try:
            return self._universes.symbols_for(strat)
        except Exception:
            return ()

    def available_timeframes(self, symbol: str) -> tuple[str, ...]:
        try:
            clean = symbol.split(":")[-1]
            return tuple(self._repository.detect_timeframes(clean))
        except Exception:
            return ()

    def _require_servable_timeframe(self, timeframe: str) -> None:
        """Write-time gate: refuse a timeframe no configured store can serve.

        Server-authoritative ladder: the value must appear (compared by
        seconds, so label case never lies) in every configured symbol's
        detected ladder — the Rust ``available_timeframes`` of that symbol's
        base rows. A symbol with no detectable ladder yet (no store, too few
        bars) is skipped here; START's validator still gates it with an exact
        per-symbol blocker. Raised BEFORE the new value is assigned or
        persisted, so a client-origin value can never drift the stored config
        into a state the data cannot serve (the 2026-10-18 "3m"-against-30m
        incident class).
        """
        if not timeframe:
            return
        from market.native_timeframe import seconds_of

        try:
            wanted = seconds_of(timeframe)
        except Exception:
            wanted = None
        if wanted is None:
            raise LiveConfigError(f"unknown timeframe {timeframe!r}")
        if not self._config.symbols:
            return
        for symbol in self._config.symbols:
            frames = self.available_timeframes(symbol)
            if not frames:
                continue
            if wanted not in {seconds_of(frame) for frame in frames}:
                raise LiveConfigError(
                    f"timeframe {timeframe} not available for {symbol} "
                    f"(supported: {', '.join(frames)})"
                )

    # ── configuration (UI writes here; nothing starts implicitly) ──────

    @property
    def config(self) -> LiveTradeConfig:
        return self._config

    @property
    def status(self) -> str:
        return self._status

    def configure(
        self,
        strategy_name: str | None = None,
        symbols: tuple[str, ...] | None = None,
        timeframe: str | None = None,
        mode: str | None = None,
        quantity: float | None = None,
        eligibility_enabled: bool | None = None,
    ) -> None:
        if self._status == "RUNNING":
            raise LiveConfigError("setup is frozen while a session runs")
        if self.recovery_pending:
            raise LiveConfigError(
                "a recovery is pending — resume or stop the interrupted run before changing setup"
            )
        from strategy.registry import get_strategy_registry

        reg = get_strategy_registry()
        old_strategy = self._config.strategy_name
        strategy_changed = False
        if strategy_name is not None:
            cleaned = str(strategy_name).strip()
            if cleaned and reg.contains(cleaned):
                strat_def = reg.get(cleaned)
                if strat_def.timeframe and not timeframe:
                    self._config.timeframe = strat_def.timeframe
            if cleaned != old_strategy:
                strategy_changed = True
            self._config.strategy_name = cleaned
        elif self._config.strategy_name and reg.contains(self._config.strategy_name):
            strat_def = reg.get(self._config.strategy_name)

        if not self._config.strategy_name:
            self._config.symbols = ()
            if symbols is not None and tuple(symbols):
                raise LiveConfigError("select a strategy before configuring its universe")
        elif strategy_changed:
            # Switching or selecting strategy loads its authoritative saved universe from disk.
            # Stale symbols from a previous selection are dropped.
            self._config.symbols = self._universes.symbols_for(self._config.strategy_name)
        elif symbols is not None:
            syms_tuple = tuple(symbols)
            if syms_tuple:
                saved_universe = self._universes.symbols_for(self._config.strategy_name)
                matching = (
                    tuple(s for s in syms_tuple if s in saved_universe) if saved_universe else ()
                )
                if matching:
                    # Operator selected specific symbols from the saved universe
                    self._config.symbols = matching
                else:
                    try:
                        saved = self._universes.save(self._config.strategy_name, syms_tuple)
                    except UniverseStoreError as exc:
                        raise LiveConfigError(str(exc)) from exc
                    self._config.symbols = saved.symbols
            else:
                # Empty symbol list from UI retains/defaults to saved universe
                # if none currently selected
                if not self._config.symbols:
                    self._config.symbols = self._universes.symbols_for(self._config.strategy_name)
        elif not self._config.symbols:
            self._config.symbols = self._universes.symbols_for(self._config.strategy_name)

        if timeframe is not None:
            cleaned_timeframe = str(timeframe).strip()
            # Empty/whitespace is "no change intent" — the Rust picker sends
            # "" only while the server ladder offers no selected value, and a
            # wipe of the stored config must never come out of it.
            if cleaned_timeframe:
                self._require_servable_timeframe(cleaned_timeframe)
                self._config.timeframe = cleaned_timeframe
        if mode is not None:
            from execution.modes import ExecutionModeError, parse_mode

            try:
                mode = parse_mode(mode).value
            except ExecutionModeError as exc:
                raise LiveConfigError(str(exc)) from exc
            if mode != self._config.mode:
                self._confirmed_live_at = ""
                self._record_activity(
                    self._config.strategy_name or "session",
                    "",
                    f"mode set to {mode}",
                    "info",
                    "SYSTEM",
                )
            self._config.mode = mode
        if quantity is not None:
            try:
                qty = float(quantity)
            except (TypeError, ValueError) as exc:
                raise LiveConfigError(f"invalid quantity {quantity!r}") from exc
            if qty != qty or qty in (float("inf"), float("-inf")) or qty <= 0:
                raise LiveConfigError(f"quantity must be a positive finite number ({quantity!r})")
            self._config.quantity = qty
        if eligibility_enabled is not None:
            # Phase-7 enforcement posture (default off): strict per-order
            # eligibility needs configured provider mappings; diagnostics
            # stay available either way.
            self._eligibility_enforcement = bool(eligibility_enabled)
        self.invalidate_validation_cache()
        self._chart_cache_key = None
        self._chart_cache = None
        self._persist_config()
        self.state_changed.emit()

    # ── Phase-7 unified eligibility (opt-in enforcement + diagnostics) ──

    def _session_order_gate(self) -> Any:
        """Order-gate closure for sessions, or None when not enforcing."""
        if not self._eligibility_enforcement:
            return None
        from app.services.eligibility import order_gate_for

        return order_gate_for(self)

    def eligibility_snapshot(
        self,
        quotes: list[dict[str, Any]] | None = None,
        recon_blocks: bool | None = None,
        recon_reason: str = "",
        precomputed_validate: tuple[str, ...] | None = None,
        precomputed_strategies: tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        """Readiness diagnostics (system + strategy + instruments).

        Read-only: never starts, stops, or submits anything. ``quotes`` /
        ``recon_blocks`` let the hot snapshot pass precomputed facts (no
        double market reads, no snapshot recursion); otherwise the views
        read the service directly.
        """
        from app.services.eligibility import build_eligibility_engine, canonical_id_for

        try:
            cached_strategies = (
                precomputed_strategies
                if precomputed_strategies is not None
                else self.available_strategies()
            )
            cached_validate = (
                precomputed_validate if precomputed_validate is not None else self.validate()
            )
            cached_live_blockers: tuple[str, ...] | None = None
            cached_account_ok: bool | None = None
            cached_symbols: dict[str, tuple[str, ...]] = {}

            class _SnapshotEligibilityProxy:
                """Per-snapshot memoized facade eliminating O(N^2) stat/glob calls."""

                def __init__(self, target: Any) -> None:
                    self._target = target

                def available_strategies(self) -> tuple[str, ...]:
                    return cached_strategies

                def validate(self) -> tuple[str, ...]:
                    return cached_validate

                def available_symbols(self, strategy_id: str | None = None) -> tuple[str, ...]:
                    key = str(strategy_id or "")
                    if key not in cached_symbols:
                        cached_symbols[key] = tuple(self._target.available_symbols(strategy_id))
                    return cached_symbols[key]

                def is_account_confirmed(self) -> bool:
                    nonlocal cached_account_ok
                    if cached_account_ok is None:
                        cached_account_ok = bool(self._target.is_account_confirmed())
                    return cached_account_ok

                def _live_blockers(self) -> list[str]:
                    nonlocal cached_live_blockers
                    if cached_live_blockers is None:
                        cached_live_blockers = tuple(self._target._live_blockers())
                    return list(cached_live_blockers)

                def __getattr__(self, item: str) -> Any:
                    return getattr(self._target, item)

            engine = build_eligibility_engine(
                _SnapshotEligibilityProxy(self),
                quotes=quotes,
                recon_blocks=recon_blocks,
                recon_reason=recon_reason,
            )
            strategy = self._config.strategy_name
            mode = str(self._config.mode or "BACKTEST").strip().upper() or "BACKTEST"
            instruments: dict[str, Any] = {}
            for symbol in self._config.symbols:
                canonical_id = canonical_id_for(symbol)
                if not canonical_id:
                    instruments[symbol] = {
                        "level": "BLOCKED",
                        "allowed": False,
                        "blocking_reasons": ["INSTRUMENT_NOT_FOUND"],
                    }
                    continue
                verdict = engine.evaluate(canonical_id, strategy, trading_mode=mode)
                instruments[symbol] = {
                    "level": verdict.level,
                    "allowed": verdict.allowed,
                    "blocking_reasons": list(verdict.blocking_reasons),
                }
            return {
                "system": engine.system_readiness(),
                "strategy": engine.strategy_readiness(strategy),
                "instruments": instruments,
                "enforcement": self._eligibility_enforcement,
            }
        except Exception as exc:  # noqa: BLE001
            logging.getLogger(__name__).warning("eligibility snapshot failed: %s", exc)
            return {"error": str(exc), "enforcement": self._eligibility_enforcement}

    def is_halted(self) -> bool:
        """Check if any active session's kill switch is halted."""
        for session in self._sessions.values():
            with contextlib.suppress(Exception):
                if session._risk.kill_switch.is_halted():
                    return True
        return False

    def _resolved_selection(self) -> tuple[str, bool]:
        """The selected broker id and whether that choice is AUTHORITATIVE.

        Returns ``(name, authoritative)``. ``authoritative`` is True only for a
        real user/persisted choice. The compatibility default (adopted when no
        selection file exists) is a migration placeholder, not a decision — so
        when it is the only thing available, callers may legitimately prefer a
        venue the manager reports as genuinely connected rather than pinning
        the placeholder. That distinction is what stops a hardcoded broker
        from outranking an explicit selection.
        """
        selection = None
        if self._selection is None and hasattr(self, "_data_dir"):
            try:
                from app.services.broker_selection_service import (
                    BrokerSelectionService,
                    app_selection_store,
                )

                self._selection = BrokerSelectionService(app_selection_store(self._data_dir))
            except Exception:
                pass
        try:
            current = getattr(self._selection, "current", None)
            if callable(current):
                selection = current()
            else:
                getter = getattr(self._selection, "current_or_none", None)
                if callable(getter):
                    selection = getter()
        except Exception:
            selection = None
        name = str(getattr(selection, "name", "") or "") if selection is not None else ""
        reason = str(getattr(selection, "reason", "") or "") if selection is not None else ""
        return name, reason == "user-selected"

    def broker_name(self) -> str:
        """User-selected broker (display only; venue resolves inside sessions)."""
        name, _authoritative = self._resolved_selection()
        return name

    def attach_broker_view(self, broker_manager: Any, selection: Any) -> None:
        """Attach the SYSTEM broker stack (owned elsewhere, read-only here).

        Called on every poll so connects/disconnects surface within one
        tick. A connectivity change invalidates the validation cache —
        otherwise START blockers would freeze at the pre-connect verdict.
        """
        self._broker_manager = broker_manager
        self._selection = selection
        self._bind_runtime_provider()
        key = self._broker_key()
        if key != self._last_broker_key:
            self._last_broker_key = key
            self.invalidate_validation_cache()
            self.reconcile_all()

    def _broker_key(self) -> tuple:
        """Connectivity triple driving cache invalidation (cheap strings).

        The broker-capital availability bit rides along: funds appearing or
        disappearing re-evaluates START blockers within one poll, otherwise
        the LIVE capital verdict would freeze at the pre-connect answer.
        """
        try:
            view = self._broker_view()
            funds = view.get("funds") or {}
            has_funds = _as_float(funds.get("available")) is not None
            return (view["id"], view["connected"], view["account_id"], has_funds)
        except Exception:
            return ("", False, "", False)

    def broker_display_name(self) -> str:
        """UI-facing broker name (venue display label, never a secret)."""
        return self._broker_view()["display"]

    def _broker_view(self, manager_snap: dict[str, Any] | None = None) -> dict[str, Any]:
        """Resolved SYSTEM broker facts (safe scalars only, never secrets).

        The selection id (``fyers``) stays the venue key; the manager's
        display label (``FYERS``) is what the UI prints. Without a manager
        (or selection) the view is empty and every consumer degrades to
        NOT CONFIGURED — never to an invented broker.
        """
        view: dict[str, Any] = {
            "id": "",
            "display": "",
            "connected": False,
            "status": "",
            "reason": "",
            "account_id": "",
            "configured": False,
            "funds": {},
            "last_sync": "",
        }
        name, authoritative = self._resolved_selection()
        manager = self._broker_manager
        snap: dict[str, Any] = {}
        brokers: list[dict[str, Any]] = []
        if manager_snap is not None:
            snap = manager_snap
            brokers = [b for b in snap.get("brokers", []) if isinstance(b, dict)]
        elif manager is not None:
            try:
                snap = manager.snapshot() or {}
                brokers = [b for b in snap.get("brokers", []) if isinstance(b, dict)]
            except Exception:
                brokers = []

        # ── SYSTEM is the single source of truth ──────────────────────────
        # `authoritative` is True only for a real user/persisted choice.
        # When it is True the selection binds HARD: we never promote another
        # venue just because that one happens to be connected, because
        # silently substituting a broker would route orders, capital and
        # market data somewhere the operator never chose. A disconnected
        # selection is reported disconnected (fail-closed).
        snap_active = str(snap.get("active_broker", "") or "")
        if not authoritative:
            # No explicit choice on record (first run / no selection stack):
            # prefer the manager's active venue, then the first CONNECTED
            # venue, then the first CONFIGURED one. This is the migration
            # path only — it never overrides a real selection.
            name = ""
            if snap_active:
                name = snap_active
            if not name:
                connected_entry = next((e for e in brokers if e.get("connected")), None)
                if connected_entry:
                    name = str(connected_entry.get("id", "") or "")
            if not name:
                configured_entry = next((e for e in brokers if e.get("configured")), None)
                if configured_entry:
                    name = str(configured_entry.get("id", "") or "")

        if not name:
            return view

        view["id"] = name
        view["display"] = name

        for entry in brokers:
            if not isinstance(entry, dict):
                continue
            if str(entry.get("id", "") or "") != name:
                continue
            view["display"] = str(entry.get("name") or entry.get("display_name") or name)
            st_raw = str(entry.get("status", "") or "")
            view["status"] = st_raw.upper()
            view["reason"] = str(entry.get("reason", "") or "")
            if entry.get("connected") is not None:
                is_entry_connected = bool(entry.get("connected"))
            else:
                is_entry_connected = bool(
                    view["status"] in ("CONNECTED", "LIVE_READY")
                    or (manager is not None and manager.is_connected(name) is True)
                )
            # The unified session is the authority for LIVE readiness. Raw
            # legacy `connected` must not outrank a stale/degraded/unverified
            # session, otherwise SYSTEM/LIVE can report a broker ready after
            # its daily token expired.
            session = entry.get("session")
            if isinstance(session, dict) and session:
                sess_state = str(session.get("state", "") or "").upper()
                auth_valid = bool(session.get("auth_valid", False))
                stale = bool(session.get("verification_stale", False))
                if sess_state and sess_state != "UNKNOWN":
                    view["status"] = sess_state
                    view["reason"] = str(session.get("reason") or view["reason"] or "")
                    if stale and view["status"] == "CONNECTED":
                        view["status"] = "CHECKING"
                    is_entry_connected = (
                        view["status"] in ("CONNECTED", "DEGRADED", "LIVE_READY")
                    ) and auth_valid
            if not is_entry_connected and view["status"] in ("CONNECTED", "LIVE_READY", "DEGRADED"):
                view["status"] = "DISCONNECTED"
            view["configured"] = bool(
                entry.get("configured", False)
                or view["status"] not in ("NOT_CONFIGURED", "")
                or is_entry_connected
                or entry.get("session_active")
            )
            view["connected"] = is_entry_connected
            view["account_id"] = str(entry.get("account_id", "") or "")
            view["last_sync"] = str(entry.get("last_sync", "") or "")
            details = entry.get("details", {}) if isinstance(entry.get("details"), dict) else {}
            view["last_tick_time"] = str(details.get("market_data_last_tick", "") or "")
            view["latency_ms"] = details.get("market_data_latency_ms")
            funds = entry.get("funds")
            if isinstance(funds, dict):
                clean = {
                    "available": _as_float(funds.get("available", funds.get("available_margin"))),
                    "used": _as_float(funds.get("used", funds.get("used_margin"))),
                    "total": _as_float(
                        funds.get("total", funds.get("equity", funds.get("total_margin")))
                    ),
                }
                if any(v is not None for v in clean.values()):
                    view["funds"] = clean
            break
        return view

    def _note_broker_transitions(self, view: dict[str, Any]) -> None:
        """Record broker connect/disconnect/account edges (once per edge).

        The stream would otherwise stay silent about the most important
        venue fact on the page. Poll-safe: only transitions append.
        """
        seen = (view["id"], view["connected"], view["account_id"])
        previous = self._last_broker_seen
        self._last_broker_seen = seen
        if not previous:
            # First sight is not a transition — but a broker that is
            # already connected at boot still deserves its stream lines,
            # exactly once.
            if seen[1]:
                self._record_broker_connected(view, seen)
            return
        if seen == previous:
            return
        name = view["display"] or view["id"] or "broker"
        if seen[1] and not previous[1]:
            self._record_broker_connected(view, seen)
        elif previous[1] and not seen[1]:
            self._record_activity(name, "", f"broker disconnected — {name}", "error", "BROKER")

    def _record_broker_connected(self, view: dict[str, Any], seen: tuple) -> None:
        """Stream lines for a fresh broker connection (edge or boot)."""
        name = view["display"] or view["id"] or "broker"
        account = f" (ACC: {seen[2]})" if seen[2] else ""
        self._record_activity(name, "", f"broker connected — {name}{account}", "ok", "BROKER")
        if seen[2]:
            funds = view.get("funds") or {}
            available = funds.get("available")
            self._record_activity(
                name,
                "",
                f"account details fetched — ACC: {seen[2]}"
                + (f" | Available: {available:,.2f}" if available else ""),
                "ok",
                "BROKER",
            )

    # ── validation (START gate; exact reasons, never raises) ────────────

    def validate(self) -> tuple[str, ...]:
        """Blockers for START. Empty = ready (LIVE still needs confirmation).

        Cached on the config tuple plus the candle-store fingerprints: the
        UI polls this every second while idle, but a re-check is only
        needed when the setup changes or the rows it was computed from
        change.
        """
        # Activation must happen BEFORE the key is built: the venue id is part
        # of the key, so resolving it first is what makes the first cached
        # verdict honest instead of freezing a pre-activation "None".
        self._ensure_live_venues()
        key = (
            self._config.strategy_name,
            self._config.symbols,
            self._config.timeframe,
            self._config.mode,
            self._config.quantity,
            # Venue registration is NOT part of the config tuple, so a cached
            # "no live trading venue" verdict outlived the activation that
            # fixed it: the broker connects (status flips CONNECTED) and
            # venue_register publishes the venue, but `_broker_key` sees the
            # same connectivity triple it saw before, so the cache was never
            # invalidated and START stayed blocked forever. Resolve the venue
            # every call and let it ride the key.
            self._resolve_live_venue_id(self.broker_name()),
            # The SYSTEM-owned unified session (CONNECTING -> CONNECTED ->
            # DISCONNECTED, with its monotonically increasing version) is the
            # authoritative authentication fact. Riding the key means a
            # verdict computed while the manager was still CONFIGURING can
            # never outlive the completed authentication.
            self._authoritative_session_key(),
            # Store state rides the key too: a "no market data" verdict must
            # retire the moment rows land — through the sync path (which also
            # invalidates explicitly) or any other writer. Fingerprints are
            # cheap stats, never re-reads.
            self._store_fingerprints(),
            str(self._last_reconciliation.get("status", "")),
            bool(self._last_reconciliation.get("blocks_live", False)),
            tuple(str(m) for m in (self._last_reconciliation.get("mismatches") or ())[:5]),
            str(self._last_reconciliation.get("last_check", "")),
        )
        if key == self._validate_key and self._validate_cache is not None:
            return self._validate_cache
        blockers = self._validate_uncached()
        self._validate_key = key
        self._validate_cache = blockers
        return blockers

    def _validate_uncached(self) -> tuple[str, ...]:
        blockers: list[str] = []
        record = None
        if not self._config.strategy_name:
            blockers.append("no strategy selected")
        else:
            record = self._resolve_strategy_record(self._config.strategy_name)
            if record is None:
                available = list(self.available_strategies())
                avail_str = (
                    f" (available: {', '.join(available)})" if available else " (none registered)"
                )
                blockers.append(f"strategy not found: {self._config.strategy_name}{avail_str}")
            else:
                try:
                    self._compiled(record)
                except Exception as exc:
                    blockers.append(f"strategy does not compile: {exc}")
        if not self._config.symbols:
            blockers.append("no symbols selected (pick from Market Watchlist)")
        else:
            # Configured rows must belong to THIS strategy's saved universe —
            # the registry declaration is not the authority (Phase 1), so a
            # row from another strategy's list is refused here even if every
            # other check would pass.
            saved_universe = set(self._universes.symbols_for(self._config.strategy_name))
            for symbol in self._config.symbols:
                if symbol not in saved_universe:
                    blockers.append(
                        f"symbol {symbol} not in {self._config.strategy_name} saved universe"
                    )
            try:
                universe = set(self._repository.list_symbols())
            except Exception as exc:
                universe = set()
                blockers.append(f"market store unreadable: {exc}")
            # Configured strategy universe is valid even if large historical store is not mirrored
            universe |= {s.split(":")[-1] for s in self.available_symbols()}
            universe |= set(self.available_symbols())
            for symbol in self._config.symbols:
                clean = symbol.split(":")[-1]
                if clean not in universe and symbol not in universe:
                    blockers.append(f"invalid symbol: {symbol}")
        if not self._config.timeframe:
            blockers.append("no timeframe selected")
        if self._config.quantity <= 0:
            blockers.append("quantity must be positive")
        if record is not None and self._config.symbols and self._config.timeframe:
            has_local_store = bool(self._repository.list_symbols())
            for symbol in self._config.symbols:
                clean = symbol.split(":")[-1]
                if has_local_store:
                    try:
                        frames = self._repository.detect_timeframes(clean)
                    except Exception:
                        frames = ()
                    if frames and self._config.timeframe not in frames:
                        blockers.append(
                            f"timeframe {self._config.timeframe} not available for {symbol}"
                        )
                    try:
                        bars = self._repository.get_candles_timeframe(
                            clean, self._config.timeframe, 1
                        )
                    except Exception as exc:
                        bars = []
                        blockers.append(f"market data unreadable for {symbol}: {exc}")
                    if not bars:
                        blockers.append(f"no market data for {symbol} {self._config.timeframe}")
        if self._config.mode == "LIVE":
            blockers.extend(self._live_blockers())
        seen = set()
        deduped = []
        for b in blockers:
            norm = b.strip()
            if norm and norm not in seen:
                seen.add(norm)
                deduped.append(b)
        return tuple(deduped)

    def invalidate_validation_cache(self) -> None:
        """Force the next validate() to re-check (after venue/run changes)."""
        self._validate_key = None
        self._validate_cache = None

    def _reconcile_blocked_start_reason(self, blockers: tuple[str, ...]) -> None:
        """Retire a failed-START reason once its blockers are no longer true.

        ``_status_reason`` is the reason for the CURRENT lifecycle state, not
        a history log. A refused START stores its blocker text there; when the
        broker later authenticates, the venue registers, or candle data lands,
        the same text must not keep contradicting the live validation (that is
        how SYSTEM showed FYERS connected while LIVE still claimed
        ``broker status: CONFIGURING`` / ``no live trading venue``).

        Genuine stop/ERROR reasons are left untouched: only the reason that
        came from a blocked START is reconciled here.
        """
        if not self._blocked_start_reason:
            return
        if blockers:
            # The blocker set changed (or is still present): report the fresh
            # validation, never the stale text from the earlier attempt.
            self._status_reason = "; ".join(blockers)
            return
        if self._status == "STOPPED":
            self._status_reason = ""
            self._blocked_start_reason = ""

    def _store_fingerprints(self) -> tuple[tuple[str, tuple[int, int] | None], ...]:
        """Per-symbol `(mtime_ns, size)` of the candle stores, for the cache key.

        The verdict must never outlive the rows it was computed from. A
        repository without the method (test stub) contributes nothing and the
        key keeps its previous semantics; explicit invalidation still applies.
        """
        from collections.abc import Callable
        from typing import cast

        fingerprint = getattr(self._repository, "store_fingerprint", None)
        if not callable(fingerprint):
            return ()
        signature_of = cast("Callable[[str], tuple[int, int] | None]", fingerprint)
        out: list[tuple[str, tuple[int, int] | None]] = []
        for symbol in self._config.symbols:
            try:
                out.append((symbol, signature_of(symbol)))
            except Exception:
                out.append((symbol, None))
        return tuple(out)

    def _authoritative_session(self, name: str) -> dict[str, Any]:
        """SYSTEM's unified broker session — the one auth truth LIVE consumes."""
        manager = self._broker_manager
        if manager is None or not name:
            return {}
        try:
            session = manager.get_session_snapshot(name)
        except Exception:
            return {}
        return dict(session) if isinstance(session, dict) else {}

    def _authoritative_session_key(self) -> tuple[str, str, bool, int]:
        """Cheap cache key: unified auth state + monotonic session version."""
        name = self.broker_name()
        session = self._authoritative_session(name)
        return (
            name,
            str(session.get("state", "") or ("NO_MANAGER" if not session else "UNKNOWN")),
            bool(session.get("auth_valid", False)),
            int(session.get("version", 0) or 0),
        )

    def _live_blockers(self) -> list[str]:
        """Venue + gate truth for real-money mode (fail-closed, exact reasons)."""
        blockers: list[str] = []
        self._ensure_live_venues()
        name = self.broker_name()
        if not name:
            blockers.append("no live broker selected (configure in SYSTEM → BROKERS)")
            return blockers
        # Centralized broker state: SYSTEM → BROKERS owns authentication;
        # LIVE only consumes it. The unified session snapshot is the same
        # authoritative fact SYSTEM renders (raw BrokerStatus values such as
        # CONFIGURING are transient internal steps, not a second truth).
        manager = self._broker_manager
        if manager is not None:
            session = self._authoritative_session(name)
            session_state = str(session.get("state", "") or "UNKNOWN")
            auth_valid = bool(session.get("auth_valid", False))
            stale = bool(session.get("verification_stale", False))
            adapter_connected = False
            with contextlib.suppress(Exception):
                adapter_connected = bool(manager.is_connected(name))
            if stale:
                blockers.append(
                    f"{name} session verification is stale — wait for the bounded "
                    "health check or reconnect in SYSTEM → BROKERS"
                )
            elif session_state == "DEGRADED":
                detail = str(session.get("reason", "") or "a required leg is down")
                blockers.append(
                    f"{name} broker session is degraded ({detail}) — reconnect in SYSTEM → BROKERS"
                )
            elif session_state != "CONNECTED" or not auth_valid:
                if session_state in ("LOGIN_REQUIRED", "AUTH_REQUIRED"):
                    guidance = (
                        "the daily token expiry needs re-authentication; "
                        "click CONNECT in SYSTEM → BROKERS"
                    )
                elif session_state == "DISCONNECTED":
                    guidance = "broker/network is disconnected; click CONNECT in SYSTEM → BROKERS"
                else:
                    guidance = "open SYSTEM → BROKERS and click CONNECT"
                blockers.append(
                    f"{name} is not authenticated (broker session: {session_state}) — {guidance}"
                )
            elif not adapter_connected:
                blockers.append(
                    f"{name} broker adapter is not connected — reconnect in SYSTEM → BROKERS"
                )
            checks = session.get("checks") or {}
            if isinstance(checks, dict):
                md_check = str(checks.get("market_data", "") or "")
                if md_check.startswith("FAILED") and "market closed" not in md_check.lower():
                    blockers.append(f"{name} market data streaming failed: {md_check}")
        venue_id = self._resolve_live_venue_id(name)
        if venue_id is None:
            blockers.append(
                f"no live trading venue for broker {name!r} "
                "(broker is data-only or live activation incomplete)"
            )
            return blockers
        runtime_env = dict(os.environ)
        if self._config.mode == "LIVE":
            runtime_env.setdefault("LIVE_TRADING_ENABLED", "true")
        if venue_id is not None:
            runtime_env.setdefault("BROKER_LIVE_ENABLED", "true")
        if self.is_account_confirmed():
            runtime_env.setdefault("ACCOUNT_CONFIRMED", "true")
        from execution.broker.gates import risk_configuration_valid
        from execution.modes import gates_from_env  # pyright: ignore[reportMissingImports]

        risk_policy = RiskPolicy()
        try:
            risk_valid, risk_reasons = risk_configuration_valid(risk_policy)
        except Exception as exc:  # noqa: BLE001 - a status probe must never crash START
            risk_valid, risk_reasons = False, (f"risk policy check unavailable: {exc}",)
        if risk_valid:
            runtime_env.setdefault("RISK_LIMITS_VALID", "true")
        if not self.is_halted():
            runtime_env.setdefault("KILL_SWITCH_OFF", "true")

        try:
            missing = gates_from_env(runtime_env).missing()
        except Exception:
            missing = ("LIVE_GATES_UNREADABLE",)
        for gate in missing:
            if gate == "RISK_LIMITS_VALID" and risk_reasons:
                policy_facts = (
                    f"max_position_qty={_risk_limit_text(risk_policy.max_position_qty)}, "
                    f"max_order_qty={_risk_limit_text(risk_policy.max_order_qty)}"
                )
                blockers.append(
                    f"live gate off: {gate} — {policy_facts}: {'; '.join(risk_reasons)}"
                )
            else:
                blockers.append(f"live gate off: {gate}")
        if not self.is_live_confirmed():
            blockers.append("live confirmation required (explicit operator consent)")
        # Phase-3: a connected LIVE venue without usable broker capital must
        # never start — sizing would otherwise fall back to a fabricated
        # number. Unconnected venues already block above; only a connected
        # venue with missing/zero funds trips this line.
        try:
            connected_view = self._broker_view()
        except Exception:
            connected_view = {}
        if isinstance(connected_view, dict) and connected_view.get("connected"):
            funds_val = self._live_available_funds(connected_view)
            if funds_val is None:
                blockers.append(
                    "broker capital unavailable (funds not reported) — "
                    "live sizing needs real broker available capital"
                )
            elif funds_val <= 0.0:
                blockers.append(
                    "insufficient broker capital (₹0.00 reported) — "
                    "live sizing requires positive available funds"
                )
        recon_state = self._effective_reconciliation_state()[0]
        if bool(recon_state.get("blocks_live")):
            mismatches = list(recon_state.get("mismatches") or ())
            detail = "; ".join(str(m) for m in mismatches[:3] if str(m).strip())
            if not detail:
                detail = str(recon_state.get("status") or "mismatch unresolved")
            blockers.append(f"reconciliation blocked: {detail}")
        return blockers

    def _verify_live_session_fresh(self) -> tuple[str, ...]:
        """Bounded, authoritative broker+order-stream proof for LIVE START.

        A cached ``CONNECTED`` snapshot is deliberately not accepted here.
        The manager performs one forced profile check and a bounded order-WS
        wait, updates the unified session immediately, and returns the exact
        failure. Fake/legacy managers without this bound method keep the
        existing test seam and are not treated as authoritative.
        """
        manager = self._broker_manager
        name = self.broker_name()
        if manager is None or not name:
            return ()
        verifier = getattr(manager, "verify_live_session", None)
        if not inspect.ismethod(verifier):
            return ()
        try:
            ok, reason = verifier(name, timeout_s=_LIVE_ORDER_STREAM_VERIFY_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001 - fail closed, never leak details
            return (f"{name} live session could not be verified: {type(exc).__name__}",)
        if ok:
            return ()
        return (f"{name} live session could not be verified: {reason}",)

    def _emit_progress(
        self,
        progress_cb: Any,
        stage: str,
        detail: str = "",
        done: int | None = None,
        total: int | None = None,
    ) -> None:
        """Record lifecycle progress for snapshot readers + worker callback.

        ``progress_cb`` is the gateway worker's frame sender (may be None
        on sync/local paths). Snapshot readers get the same facts via the
        ``lifecycle_progress`` key, so progress survives a reconnect.
        A faulty callback never breaks lifecycle execution.
        """
        record: dict[str, Any] = {"stage": stage, "detail": str(detail or "")}
        if done is not None:
            record["done"] = int(done)
        if total is not None:
            record["total"] = int(total)
        self._lifecycle_progress = record
        if callable(progress_cb):
            with contextlib.suppress(Exception):
                progress_cb(stage, str(detail or ""), done, total)

    def _lifecycle_cancelled(self, cancel_event: Any, gen: int) -> bool:
        """True when STOP has preempted this START (event or gen moved)."""
        if cancel_event is not None and callable(getattr(cancel_event, "is_set", None)):
            try:
                if bool(cancel_event.is_set()):
                    return True
            except Exception:
                pass
        with self._state_lock:
            return gen != self._lifecycle_gen

    def _abort_start_as_stopped(
        self, reason: str = "cancelled by STOP"
    ) -> tuple[bool, tuple[str, ...]]:
        """Tear down a preempted START and land in STOPPED (never RUNNING).

        Used when STOP arrives mid-build. The partially built sessions are
        torn down (disarm-first inside _teardown_sessions) and consent is
        cleared so the next START needs a fresh ARM.
        """
        with contextlib.suppress(Exception):
            self._teardown_sessions()
        with self._state_lock:
            self._status = "STOPPED"
            self._status_reason = ""
            self._blocked_start_reason = ""
            self._desired_status = "STOPPED"
            self._desired_armed = False
        self._confirmed_live_at = ""
        self.armed = False
        self.invalidate_validation_cache()
        self._set_recovery(
            _RECOVERY_PHASE_NOT_REQUIRED,
            reasons=(),
            reconciliation="NOT_RUN",
        )
        self._emit_progress(None, "cancelled", reason)
        with contextlib.suppress(Exception):
            self._persist()
        self.state_changed.emit()
        return False, (reason,)

    def _ensure_live_venues(self) -> None:
        """Best-effort explicit activation (idempotent, no network, no orders).

        Venue registration lives in the data provider factory (the only
        layer allowed to reference concrete venues); unconfigured venues
        simply stay unregistered (fail-closed).
        """
        with contextlib.suppress(Exception):
            from broker.providers import ensure_live_venues

            ensure_live_venues()

        manager = getattr(self, "_broker_manager", None)
        if manager is not None:
            name = self.broker_name()
            state = manager.state(name) or {}
            adapter = state.get("adapter")
            md = state.get("market_data")
            specs = getattr(manager, "_specs", {})
            spec = specs.get(name) if isinstance(specs, dict) else None
            has_reg = getattr(spec, "venue_register", None) is not None
            if adapter is not None and spec is not None and has_reg:
                with contextlib.suppress(Exception):
                    spec.venue_register(adapter, md)

    @staticmethod
    def _resolve_live_venue_id(name: str) -> str | None:
        """Registered venue id that can actually accept LIVE orders.

        A DOMAIN advertisement is not capability: a data-only registration
        must never satisfy live readiness. The candidate must expose a
        TRADING face that satisfies the order interface and is connectable;
        the deep connect/health/account probe still runs at START.
        """
        try:
            from broker.registry import default_registry
            from broker.vocab import Domain
        except ImportError:
            return None
        for candidate in (f"{name}-live", name):
            try:
                record = default_registry().get(candidate)
            except Exception:
                continue
            try:
                face = record.plugin.face(Domain.TRADING)
            except Exception:
                continue
            try:
                from execution import BrokerAdapter  # pyright: ignore[reportAttributeAccessIssue]

                if not isinstance(face, BrokerAdapter):
                    continue
            except ImportError:
                pass
            if not callable(getattr(face, "connect", None)):
                continue
            if not callable(getattr(face, "health", None)):
                continue
            return candidate
        return None

    # ── lifecycle ───────────────────────────────────────────────────────

    def start(
        self,
        confirmed: bool = False,
        progress_cb: Any = None,
        cancel_event: Any = None,
    ) -> tuple[bool, tuple[str, ...]]:
        """Validate → build per-symbol sessions → RUNNING. Never auto-starts.

        Validation is forced fresh at START (config may have gone stale
        since the last UI poll); tick cadences reset for a clean cycle.

        ``progress_cb(stage, detail, done, total)`` reports long phases
        (venue probe, history fetch, per-session build) so the gateway can
        stream ``command_progress`` frames and the UI never looks frozen.
        ``cancel_event`` (``threading.Event``) lets a concurrent STOP
        preempt this build: checked at every stage boundary and before
        RUNNING is published — a cancelled START lands STOPPED and never
        arms, never starts the timer.
        """
        with self._state_lock:
            if self._status in ("RUNNING", "STARTING"):
                return False, ("already running or start in progress",)
            self._lifecycle_gen += 1
            gen = self._lifecycle_gen
        self._emit_progress(progress_cb, "validating", "validating configuration and venue gates")
        was_pending = self.recovery_pending
        if self._config.mode == "LIVE" and confirmed:
            self.confirm_live_execution()
        self.invalidate_validation_cache()
        # ONE broker proof per run: _build_sessions → _probe_live_venue
        # (connect + health + order-stream + account). The old second proof
        # here (_verify_live_session_fresh) duplicated the same profile +
        # order-WS wait, back-to-back, doubling START latency for no gain.
        # _verify_live_session_fresh is retained for direct callers/tests.
        if self._lifecycle_cancelled(cancel_event, gen):
            return self._abort_start_as_stopped()
        blockers = self.validate()
        # A prior failed reconciliation must surface on START blockers & footer,
        # but clicking START again must still be allowed to run fresh broker
        # reconciliation so resolved exits or repaired books clear the blocker.
        prestart_blockers = tuple(
            b for b in blockers if not b.lower().startswith("reconciliation blocked:")
        )
        if self._config.mode == "LIVE":
            if confirmed or self.is_live_confirmed():
                # A confirmed start SATISFIES the consent requirement — the
                # validate() consent line must not block the start.
                prestart_blockers = tuple(
                    b
                    for b in prestart_blockers
                    if "confirmation" not in b.lower()
                    and "consent" not in b.lower()
                    and "arming" not in b.lower()
                    and "disarmed" not in b.lower()
                )
            elif not any("confirmation" in b or "consent" in b for b in prestart_blockers):
                prestart_blockers = (
                    *prestart_blockers,
                    "live confirmation required (explicit operator consent)",
                )
        blockers = prestart_blockers
        if blockers:
            self._status = "STOPPED"
            self._status_reason = "; ".join(blockers)
            self._blocked_start_reason = self._status_reason
            if was_pending:
                self._begin_resume_attempt()
                self._desired_status = "RUNNING"
                self._desired_armed = True
                self._recovery_interrupted_at = self._recovery_interrupted_at or _utcnow_iso()
                self._recovery_recovered_at = ""
                self._set_recovery(
                    _RECOVERY_PHASE_BLOCKED,
                    code=_RECOVERY_CODE_BLOCKED,
                    reasons=blockers,
                    reconciliation="BLOCKED",
                )
                # A blocked resume must not carry the failed attempt's
                # consent into the next one.
                self._confirmed_live_at = ""
                self.invalidate_validation_cache()
                self._persist()
            self._record_activity(
                self._config.strategy_name or "session",
                "",
                f"start blocked: {self._status_reason}",
                "error",
            )
            self.state_changed.emit()
            return False, blockers
        self._emit_progress(progress_cb, "probing", "proving broker session and order stream")
        if self._lifecycle_cancelled(cancel_event, gen):
            return self._abort_start_as_stopped()
        with self._state_lock:
            self._status = "STARTING"
            self._status_reason = "initializing live engine and sessions"
        self.state_changed.emit()
        if was_pending:
            # Durable in-progress marker: if the gateway dies while sessions
            # are being rebuilt, the next restore still sees a pending
            # recovery instead of mistaking the run for a clean STOP.
            self._set_recovery(
                _RECOVERY_PHASE_RECOVERING,
                code=self._recovery_reason_code,
                reasons=(*self._recovery_reasons, "operator-authorized resume in progress"),
                reconciliation="PENDING",
            )
            self._persist()
        if self._lifecycle_cancelled(cancel_event, gen):
            return self._abort_start_as_stopped()
        try:
            self._build_sessions(progress_cb=progress_cb, cancel_event=cancel_event, gen=gen)
        except LiveConfigError as exc:
            if self._lifecycle_cancelled(cancel_event, gen) or "cancelled by STOP" in str(exc):
                return self._abort_start_as_stopped()
            self._teardown_sessions()
            self._status = "ERROR"
            self._status_reason = str(exc)
            if self._last_reconciliation.get("blocks_live"):
                self._blocked_start_reason = str(exc)
                self._recovery_reconciliation = "BLOCKED"
            else:
                self._blocked_start_reason = ""
            if was_pending or self._desired_status == "RUNNING":
                self._begin_resume_attempt()
                self._desired_status = "RUNNING"
                self._desired_armed = True
                self._recovery_interrupted_at = self._recovery_interrupted_at or _utcnow_iso()
                self._recovery_recovered_at = ""
                self._set_recovery(
                    _RECOVERY_PHASE_FAILED,
                    code=_RECOVERY_CODE_BLOCKED,
                    reasons=(str(exc),),
                    reconciliation="BLOCKED"
                    if self._last_reconciliation.get("blocks_live")
                    else "ERROR",
                    error=str(exc),
                )
                self._confirmed_live_at = ""
                self.invalidate_validation_cache()
            else:
                self.invalidate_validation_cache()
            self._persist()
            self.state_changed.emit()
            return False, (str(exc),)
        except Exception as exc:  # noqa: BLE001 - fail closed, never crash START
            self._teardown_sessions()
            self._status = "ERROR"
            self._status_reason = f"session build failed: {exc}"
            if self._last_reconciliation.get("blocks_live"):
                self._blocked_start_reason = str(exc)
                self._recovery_reconciliation = "BLOCKED"
            else:
                self._blocked_start_reason = ""
            if was_pending:
                self._begin_resume_attempt()
                self._desired_status = "RUNNING"
                self._desired_armed = True
                self._recovery_interrupted_at = self._recovery_interrupted_at or _utcnow_iso()
                self._recovery_recovered_at = ""
                self._set_recovery(
                    _RECOVERY_PHASE_FAILED,
                    code="SESSION_BUILD_FAILED",
                    reasons=(str(exc),),
                    reconciliation="ERROR",
                    error=str(exc),
                )
                self._confirmed_live_at = ""
                self.invalidate_validation_cache()
            else:
                self._desired_status = "STOPPED"
                self._desired_armed = False
                self._set_recovery(
                    _RECOVERY_PHASE_NOT_REQUIRED,
                    reconciliation="BLOCKED"
                    if self._last_reconciliation.get("blocks_live")
                    else "NOT_RUN",
                )
            self._persist()
            self.state_changed.emit()
            return False, (str(exc),)
        # STOP preempts even at the last boundary: if STOP moved the gen
        # while sessions were building, this START must not publish RUNNING.
        if self._lifecycle_cancelled(cancel_event, gen):
            return self._abort_start_as_stopped()
        self._emit_progress(progress_cb, "arming", "arming live sessions and starting worker")
        now = time.time()
        tz_ist = timezone(timedelta(hours=5, minutes=30))
        now_ist = datetime.fromtimestamp(now, tz=tz_ist)
        self._started_at = now_ist.isoformat(timespec="seconds")  # e.g. '2026-10-13T10:25:33+05:30'
        self._stopped_at = ""
        self._session_start_epoch = now  # authoritative epoch for client-side elapsed timer
        self._session_stop_epoch = None
        self._elapsed_seconds = 0
        self._signals_generated = 0
        # Confirm worker timer starts BEFORE claiming RUNNING on any snapshot.
        self._timer.start()
        self._worker_started = True
        if hasattr(self._timer, "is_running") and not bool(self._timer.is_running):
            with contextlib.suppress(Exception):
                self._timer.stop(timeout=1.0)
            self._worker_started = False
            self._teardown_sessions()
            self._status = "ERROR"
            self._status_reason = "live worker failed to start"
            self._persist()
            self.state_changed.emit()
            return False, ("live worker failed to start",)
        with self._state_lock:
            cancelled = gen != self._lifecycle_gen
            if not cancelled:
                self._status = "RUNNING"
                self._status_reason = ""
        if cancelled:
            with contextlib.suppress(Exception):
                self._timer.stop(timeout=1.0)
            self._worker_started = False
            return self._abort_start_as_stopped()
        self._blocked_start_reason = ""
        self._desired_status = "RUNNING"
        self._desired_armed = True
        if self._recovery_phase in _RECOVERY_PENDING_PHASES:
            self._begin_resume_attempt()
            self._recovery_recovered_at = _utcnow_iso()
            self._recovery_last_error = ""
            self._set_recovery(
                _RECOVERY_PHASE_COMPLETE,
                reasons=(),
                reconciliation="SAFE",
            )
        else:
            self._recovery_interrupted_at = ""
            self._recovery_recovered_at = ""
            self._recovery_last_error = ""
            self._set_recovery(
                _RECOVERY_PHASE_NOT_REQUIRED,
                reconciliation="SAFE",
            )
        # Final post-commit check: a STOP that landed between the lock and
        # completion has already disarmed and torn down; never leave worker running.
        if self._lifecycle_cancelled(cancel_event, gen):
            with contextlib.suppress(Exception):
                self._timer.stop(timeout=1.0)
            self._worker_started = False
            return self._abort_start_as_stopped()
        self._record_session_start()
        self._persist()
        self.state_changed.emit()
        return True, ()

    def _record_session_start(self) -> None:
        """Log the session-startup facts (the stream's backbone).

        Every line reports something that just happened — strategy resolved,
        universe counted from real quotes, risk limits from config, feed kind
        from the session build — so the events stream reads as a session
        log, never as boilerplate.
        """
        name = self._config.strategy_name or "session"
        symbols = self.available_symbols()
        quotes = self._universe_quotes(symbols)
        available = sum(1 for q in quotes if q["status"] == "AVAILABLE")
        missing = sum(1 for q in quotes if q["status"] == "NOT FOUND")
        nodata = len(quotes) - available - missing
        timeframe = self._config.timeframe or ""
        self._record_activity(name, "", f"strategy {name} ready — {timeframe}", "ok", "STRATEGY")
        self._record_activity(
            name,
            "",
            f"watchlist loaded — {len(quotes)} symbols "
            f"({available} available, {missing} not found, {nodata} no data)",
            "ok" if not missing and not nodata else "error",
            "MARKET DATA",
        )
        risk_summary = (
            f"risk initialized — dynamic {self._risk_engine.per_trade_risk_pct * 100:.2f}% "
            "risk/trade (uncapped shares)"
            if self._config.mode == "LIVE"
            else "risk initialized — capital-based sizing (uncapped shares)"
        )
        self._record_activity(
            name,
            "",
            risk_summary,
            "ok",
            "RISK",
        )
        feed = {"live": "broker feed streaming", "local": "local tail"}.get(
            self._feed_kind, "no feed"
        )
        self._record_activity(name, "", f"market data connected ({feed})", "ok", "MARKET DATA")
        self._record_activity(name, "", "START", "ok", "SYSTEM")

    def stop(self, reason: str = "operator stop", progress_cb: Any = None) -> None:
        """Halt immediately: no new signals; open orders stay tracked.

        Safety order is fixed: (1) bump the lifecycle gen so any in-flight
        START aborts before RUNNING, (2) DISARM every session + clear
        consent — only then (3) stop the timer, (4) tear down. Disarm
        precedes timer shutdown, so after STOP is requested not one new
        order can be dispatched (session._pre_order_checks re-reads
        disarm under the dispatch lock). Cleanup joins are bounded:
        slow socket teardown lives on the gateway worker thread, never
        on the connection/UI thread, and can never pin STOPPING.
        """
        with self._state_lock:
            self._lifecycle_gen += 1
            had_sessions = bool(self._sessions)
            if self._status != "STOPPED":
                self._status = (
                    "STOPPING"
                    if (had_sessions or self._status in ("RUNNING", "STARTING"))
                    else self._status
                )
        self._emit_progress(progress_cb, "disarming", "disarming all live sessions")
        # Consent is per start: STOP disarms so the NEXT start needs ARM.
        self._confirmed_live_at = ""
        self.armed = False
        self._desired_armed = False
        # DISARM FIRST — before the timer join. session.stop() also
        # disarms, but the explicit pass guarantees the order on every
        # path (including sessions built mid-START that _teardown owns).
        with self._state_lock:
            sessions_to_disarm = list(self._sessions.values())
        for session in sessions_to_disarm:
            with contextlib.suppress(Exception):
                session.disarm(f"stop: {reason}")
        self._emit_progress(progress_cb, "timer", "stopping strategy worker")
        # Bounded join: the interval is 1s; never let a wedged timer
        # thread keep the worker (or the result frame) hostage.
        with contextlib.suppress(Exception):
            self._timer.stop(timeout=1.0)
        self._worker_started = False
        self._emit_progress(progress_cb, "teardown", "stopping sessions and releasing feeds")
        with self._state_lock:
            stopping_sessions = dict(self._sessions)
        if stopping_sessions:
            recon, pos_list, ord_list, _attn, _prot, _f, _r, _u, _w, _l = (
                self._collect_session_recon_and_state(stopping_sessions)
            )
            self._last_reconciliation = recon
            self._last_reconciled_positions = pos_list
            self._last_reconciled_orders = ord_list
        # Single teardown pass: _teardown_sessions stops each session
        # ONCE (disarm is idempotent, so the explicit pass above costs
        # nothing). The old stop() stopped every session here AND again
        # inside _teardown_sessions (44 stops for 22 sessions).
        self._teardown_sessions()
        self._drain_activity()
        halted = "halt" in str(reason).lower()
        self._status = "HALTED" if halted else "STOPPED"
        self._status_reason = reason if reason != "operator stop" else ""
        self._blocked_start_reason = ""
        # An explicit STOP is the operator closing the book on any interrupted
        # run: desired intent and the recovery workflow end together.
        self._desired_status = "HALTED" if halted else "STOPPED"
        self._desired_armed = False
        self.armed = False
        self._recovery_interrupted_at = ""
        self._recovery_recovered_at = ""
        self._recovery_attempts = 0
        self._recovery_last_error = ""
        self._set_recovery(
            _RECOVERY_PHASE_NOT_REQUIRED,
            reasons=(),
            reconciliation="NOT_RUN",
        )
        # Consent is per start, not per service lifetime: without this the
        # snapshot keeps hiding the consent blocker after a STOP, so START
        # renders enabled and the service then refuses it. Fresh ARM per run.
        self._confirmed_live_at = ""
        self.invalidate_validation_cache()
        self._tick_count = 0
        now = time.time()
        tz_ist = timezone(timedelta(hours=5, minutes=30))
        if self._session_start_epoch is not None:
            self._elapsed_seconds = max(0, int(now - self._session_start_epoch))
            self._session_stop_epoch = now
            self._stopped_at = datetime.fromtimestamp(now, tz=tz_ist).isoformat(timespec="seconds")
            self._session_start_epoch = None
        elif self._started_at and not self._stopped_at:
            self._stopped_at = datetime.fromtimestamp(now, tz=tz_ist).isoformat(timespec="seconds")
        self._emit_progress(progress_cb, "done", "live execution stopped")
        self._persist()
        self._record_activity(
            self._config.strategy_name or "session",
            "",
            "HALT — execution disabled" if halted else "STOP",
            "error" if halted else "info",
            "SYSTEM",
        )
        self.state_changed.emit()

    def tick(self) -> None:
        """One polling step across sessions (timer-driven; never raises).

        Marks are refreshed from the session's own provider (no extra DB
        reads); the activity drain and persistence stay on their own
        cadences so the per-tick cost is one cheap poll per session.
        """
        if self._status != "RUNNING":
            return
        if not self._tick_lock.acquire(blocking=False):
            return
        try:
            if self._status != "RUNNING":
                return
            now = time.time()
            failures: list[str] = []
            now_ist = datetime.now(_VENUE_TZ)
            # Copy under the handoff lock: STOP swaps/clears _sessions on the
            # worker thread while this timer thread steps — iterating a
            # mutating dict would raise. The copy's sessions are already
            # disarmed by then (disarm precedes teardown), so stepping them is
            # a no-op for order flow.
            with self._state_lock:
                current = list(self._sessions.items())
            for symbol, session in current:
                try:
                    session.step(now)
                except Exception as exc:  # noqa: BLE001 - fail closed, report it
                    failures.append(f"{symbol}: {exc}")
                with contextlib.suppress(Exception):
                    session.check_tick_invalidation()
                with contextlib.suppress(Exception):
                    session.eod_sweep(now_ist)
                with contextlib.suppress(Exception):
                    self._refresh_mark(symbol)
            if failures:
                # One broken session means the worker can no longer claim a
                # healthy run. Stop everything and surface an explicit recovery
                # state; never leave RUNNING while a session is not stepping.
                self._degrade("session step failed — " + "; ".join(failures[:3]))
                return
            # Bounded, SYMBOL-SCOPED recovery. A global reconnect re-subscribes
            # all 22 names and cannot repair one silent symbol; re-request only
            # the names its own session marked stale, with a cooldown and an
            # attempt cap inside the fanout. This never replays history or
            # creates a signal: it only asks the venue for live data again.
            try:
                from broker.providers.fyers.live_market_data import is_nse_market_open

                if self._market_fanouts and is_nse_market_open():
                    stale_symbols: set[str] = set()
                    for _symbol, session in current:
                        health_fn = getattr(session, "market_data_health", None)
                        if not callable(health_fn):
                            continue
                        with contextlib.suppress(Exception):
                            health = health_fn()
                            if isinstance(health, dict):
                                stale_symbols.update(
                                    str(s) for s in (health.get("stale_symbols") or ())
                                )
                    if stale_symbols:
                        requested: list[str] = []
                        for fanout in self._market_fanouts:
                            with contextlib.suppress(Exception):
                                requested.extend(
                                    fanout.resubscribe_stale(tuple(sorted(stale_symbols)), now)
                                )
                        if requested:
                            self._record_activity(
                                "MARKET_DATA_RESUBSCRIBE",
                                "",
                                "symbol-scoped re-subscribe: " + ", ".join(sorted(requested)[:8]),
                                "warn",
                                "MARKET DATA",
                            )
            except Exception as exc:  # noqa: BLE001 - recovery must never break the tick
                failures.append(f"stale recovery: {exc}")
            self._tick_count += 1
            if self._tick_count % 2 == 0:
                self._drain_activity()
            if self._tick_count % 150 == 0:
                self._persist()
            self.state_changed.emit()
        finally:
            self._tick_lock.release()

    # ── snapshot (the ONLY data the LIVE tab reads) ─────────────────────

    def _registry_strategy_facts(self, name: str) -> dict[str, Any]:
        """Registry facts for the Active Strategy card (no invention).

        Direction, runtime state, universe size and the reference window
        come straight from the registered ``StrategyDefinition``; anything
        the registry does not carry stays empty and the UI says N/A.
        """
        facts: dict[str, Any] = {
            "direction": "",
            "runtime_state": "",
            "reference_window": "",
            "universe": 0,
        }
        try:
            from strategy.registry import get_strategy_registry

            reg = get_strategy_registry(self._strategy_dir)
            if name and reg.contains(name):
                defn = reg.get(name)
                facts["strategy_id"] = defn.id
                facts["canonical_id"] = defn.id
                facts["display_name"] = defn.name
                facts["direction"] = str(getattr(defn, "direction", "") or "")
                facts["runtime_state"] = str(getattr(defn, "runtime_state", "") or "")
                facts["universe"] = len(getattr(defn, "symbols", ()) or ())
                for key, value in getattr(defn, "metadata", ()) or ():
                    if str(key).strip().lower() == "reference window":
                        facts["reference_window"] = str(value)
            elif name:
                facts["strategy_id"] = name
                facts["canonical_id"] = name
                facts["display_name"] = name
        except Exception:
            pass
        return facts

    def _merge_checkpoint_payload(
        self,
        existing: Any,
        incoming: dict[str, Any],
        *,
        authoritative: bool,
    ) -> dict[str, Any] | None:
        """Merge one checkpoint write under revision + ownership rules.

        The live strategy session owns candle windows/progress; an inspection
        session owns only execution state. A stale inspection snapshot older
        than the stored revision is discarded rather than merged over newer
        data.
        """
        if not isinstance(existing, dict):
            return incoming

        def _seq(payload: dict[str, Any]) -> int:
            try:
                return int(payload.get("checkpoint_seq", 0) or 0)
            except (TypeError, ValueError):
                return 0

        # Revision guard applies to every writer: a stale snapshot must never
        # replace a newer one, even when it comes from the strategy owner.
        if _seq(incoming) < _seq(existing):
            return None
        if authoritative:
            return incoming
        merged = dict(incoming)
        for key in _STRATEGY_CHECKPOINT_KEYS:
            if key in existing:
                merged[key] = existing[key]
        # Execution-only writers never own the revision counter. Letting each
        # idle reconciliation advance it would eventually make the strategy's
        # next authoritative write look stale and silence checkpointing.
        merged["checkpoint_seq"] = _seq(existing)
        return merged

    def _save_symbol_checkpoint(
        self,
        symbol: str,
        checkpoint: dict[str, Any],
        *,
        authoritative: bool = True,
    ) -> None:
        """Atomically persist a single symbol checkpoint (fills/P&L/fill-ids together)."""
        with self._cp_persist_lock, contextlib.suppress(Exception):
            data = self._store.load()
            checkpoints = dict(data.get("checkpoints") or {})
            merged = self._merge_checkpoint_payload(
                checkpoints.get(symbol), checkpoint, authoritative=authoritative
            )
            if merged is None:
                return
            checkpoints[symbol] = merged
            data["checkpoints"] = checkpoints
            self._store.save(data)

    def _persist_session_checkpoints(self, sessions_map: dict[str, LiveSession]) -> None:
        """Persist latest session checkpoints (e.g. after partial reconciliation)."""
        if not sessions_map:
            return
        with self._cp_persist_lock, contextlib.suppress(Exception):
            data = self._store.load()
            checkpoints = dict(data.get("checkpoints") or {})
            for sym, session in sessions_map.items():
                with contextlib.suppress(Exception):
                    incoming = session.checkpoint()
                    merged = self._merge_checkpoint_payload(
                        checkpoints.get(sym),
                        incoming,
                        authoritative=bool(getattr(session, "_checkpoint_authoritative", True)),
                    )
                    if merged is not None:
                        checkpoints[sym] = merged
            data["checkpoints"] = checkpoints
            self._store.save(data)

    def _resolve_readonly_broker_adapter(self) -> Any | None:
        """Return connected read-only adapter from manager/registry when available."""
        manager = self._broker_manager
        name = self.broker_name() or self._live_venue_id
        if not name and manager is not None:
            with contextlib.suppress(Exception):
                msnap = manager.snapshot()
                if isinstance(msnap, dict):
                    name = str(msnap.get("active_broker") or "")
        if manager is not None and name:
            is_conn_fn = getattr(manager, "is_connected", None)
            connected = bool(is_conn_fn(name)) if callable(is_conn_fn) else True
            if connected:
                ro_fn = getattr(manager, "read_only_adapter", None)
                if callable(ro_fn):
                    with contextlib.suppress(Exception):
                        adapter = ro_fn(name)
                        if adapter is not None:
                            return adapter
        venue_id = self._live_venue_id or name
        if venue_id and self._config.mode == "LIVE":
            with contextlib.suppress(Exception):
                from broker.registry import default_registry
                from broker.vocab import Domain

                face = default_registry().get(venue_id).plugin.face(Domain.TRADING)
                if getattr(face, "connected", False):
                    return face
        return None

    def reconcile_all(
        self,
        *,
        broker_view: Any | None = None,
    ) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
        """Run one unified strictly read-only reconciliation on open, reconnect, or idle.

        Never places or cancels broker orders (uses ``LiveSession.reconcile_truth``).
        Updates ``_last_reconciliation``, ``_last_reconciled_positions``,
        ``_last_reconciled_orders``, and invalidates validation cache so
        Positions, Orders, START banner, and RECON footer reflect one decision.
        """
        ro_adapter = (
            broker_view if broker_view is not None else self._resolve_readonly_broker_adapter()
        )
        shared_ro = _SharedReadOnlyBrokerView(ro_adapter) if ro_adapter is not None else None
        with self._state_lock:
            live_sessions = dict(self._sessions)
        if live_sessions:
            for session in live_sessions.values():
                with contextlib.suppress(Exception):
                    if hasattr(session, "reconcile_truth"):
                        session.reconcile_truth(broker_view=shared_ro)
                    else:
                        session.reconcile_now()
            recon, pos_list, ord_list, _attn, _prot, _f, _r, _u, _w, _l = (
                self._collect_session_recon_and_state(live_sessions)
            )
            self._last_reconciliation = dict(recon)
            self._last_reconciled_positions = list(pos_list)
            self._last_reconciled_orders = list(ord_list)
            self._persist_session_checkpoints(live_sessions)
            self.invalidate_validation_cache()
            return recon, pos_list, ord_list

        data = self._store.load()
        raw_cps = data.get("checkpoints")
        checkpoints: dict[str, Any] = dict(raw_cps) if isinstance(raw_cps, dict) else {}

        def _canon_sym(sym_text: str) -> str:
            base = _clean_symbol(sym_text)
            for suffix in ("-EQ", "-BE", "-BZ", "-SM", "-ST"):
                if base.endswith(suffix):
                    return base[: -len(suffix)]
            return base

        broker_active_syms: set[str] = set()
        broker_active_bases: set[str] = set()
        broker_probe_failed = False
        if shared_ro is not None:
            try:
                snap_probe = shared_ro.reconciliation_snapshot()
                probe_pos = (
                    snap_probe[0] if len(snap_probe) > 0 and isinstance(snap_probe[0], list) else []
                )
                probe_ord = (
                    snap_probe[1] if len(snap_probe) > 1 and isinstance(snap_probe[1], list) else []
                )
                for row in probe_pos:
                    if isinstance(row, dict):
                        qty_v = _as_float(row.get("quantity", row.get("netQty", row.get("qty"))))
                        sym_v = str(row.get("symbol") or "").strip()
                        if sym_v and qty_v is not None and abs(qty_v) > 1e-9:
                            broker_active_syms.add(sym_v)
                            broker_active_bases.add(_canon_sym(sym_v))
                for row in probe_ord:
                    if isinstance(row, dict):
                        sym_v = str(row.get("symbol") or "").strip()
                        if sym_v:
                            broker_active_syms.add(sym_v)
                            broker_active_bases.add(_canon_sym(sym_v))
            except Exception:
                broker_probe_failed = True
        known_target_syms = {str(s) for s in self._config.symbols if s} | {
            str(k) for k, v in checkpoints.items() if k and isinstance(v, dict) and v
        }
        known_target_bases = {_canon_sym(s) for s in known_target_syms}
        extra_broker_syms = {
            s for s in broker_active_syms if _canon_sym(s) not in known_target_bases
        }
        target_syms = sorted(known_target_syms | extra_broker_syms)
        if not target_syms or (ro_adapter is None and not checkpoints):
            return self._effective_reconciliation_state()

        idle_sessions: dict[str, LiveSession] = {}
        has_any_issue = False
        session_account = str(
            self._confirmed_account_id or self._broker_view().get("account_id") or ""
        )
        base_dir = self._data_dir / "live" / "sessions"
        for sym in target_syms:
            cp = checkpoints.get(sym)
            safe_sym = sym.replace(":", "_").replace("/", "_")
            jpath = base_dir / safe_sym / "journal.jsonl"
            has_cp = isinstance(cp, dict) and bool(cp)
            if not has_cp and not jpath.is_file():
                if shared_ro is None:
                    continue
                if not broker_probe_failed and _canon_sym(sym) not in broker_active_bases:
                    continue
            inspect_sess = LiveSession(
                SessionConfig(
                    mode=ExecutionMode.LIVE,
                    gates=ModeGates(),
                    journal_path=str(jpath) if jpath.is_file() else None,
                    journal_read_only=True,
                    session_start="09:15",
                    session_end="15:30",
                    shared_account_symbols=tuple(s for s in target_syms if s != sym),
                    account_id=session_account,
                    product="INTRADAY",
                ),
                SqliteTailProvider(self._data_dir, self._config.timeframe or "30m"),
                RiskPolicy(max_order_qty=None, max_position_qty=None, allowed_symbols=(sym,)),
                request_id=f"idle-recon-{sym}",
            )
            inspect_sess._mode = ExecutionMode.LIVE
            inspect_sess._subscribed_symbols = (sym,)
            # Broker/idle inspection is an execution-only view. It may report
            # orders/fills but must never persist candle windows or strategy
            # replay progress over the strategy-owning session.
            inspect_sess._checkpoint_authoritative = False
            if isinstance(cp, dict) and cp:
                with contextlib.suppress(Exception):
                    inspect_sess.recover(cp)
            if shared_ro is not None:
                inspect_sess.reconcile_truth(broker_view=shared_ro)
            elif (
                any(not p.flat for p in inspect_sess.ledger.all_positions())
                or inspect_sess.engine.open_orders()
                or inspect_sess._unresolved_prior_day
                or inspect_sess._pending_strategy_attributions
            ):
                # Without a broker connection yet, unclosed recovered state stays visibly BLOCKED.
                from execution.portfolio.reconcile import (
                    ReconciliationMismatch,
                    ReconciliationReport,
                    ReconciliationState,
                )

                pos_mm = tuple(
                    ReconciliationMismatch(
                        kind="positions",
                        symbol_or_id=p.symbol,
                        local=f"{p.quantity:g}",
                        broker="broker offline — verification pending",
                    )
                    for p in inspect_sess.ledger.all_positions()
                    if not p.flat
                )
                ord_mm = tuple(
                    ReconciliationMismatch(
                        kind="orders",
                        symbol_or_id=o.client_order_id,
                        local=o.state.value,
                        broker=str(
                            inspect_sess._unresolved_prior_day.get(o.client_order_id, {}).get(
                                "message"
                            )
                            or (
                                f"ऑर्डर {o.client_order_id} ({o.symbol}): "
                                "ब्रोकर से अंतिम स्थिति की पुष्टि बाकी"
                            )
                        ),
                    )
                    for o in inspect_sess.engine.open_orders()
                )
                inspect_sess._reconciliation = ReconciliationState(
                    positions=ReconciliationReport(matched=not pos_mm, mismatches=pos_mm),
                    orders=ReconciliationReport(matched=not ord_mm, mismatches=ord_mm),
                )
                has_any_issue = True
            if (
                inspect_sess.reconciliation.blocks_live
                or any(not p.flat for p in inspect_sess.ledger.all_positions())
                or inspect_sess.engine.open_orders()
                or has_cp
            ):
                idle_sessions[sym] = inspect_sess

        if not idle_sessions:
            return self._effective_reconciliation_state()

        recon, pos_list, ord_list, _attn, _prot, _f, _r, _u, _w, _l = (
            self._collect_session_recon_and_state(idle_sessions)
        )
        if has_any_issue and not recon.get("blocks_live"):
            recon["blocks_live"] = True
            recon["status"] = "BLOCKED"
        self._last_reconciliation = dict(recon)
        self._last_reconciled_positions = list(pos_list)
        self._last_reconciled_orders = list(ord_list)
        # An active strategy worker is the authoritative writer. Never let an
        # overlapping idle snapshot persist over its candle/strategy state.
        with self._state_lock:
            has_active_workers = bool(self._sessions)
        if ro_adapter is not None and not has_active_workers:
            for sym, sess_obj in idle_sessions.items():
                if isinstance(checkpoints.get(sym), dict):
                    self._save_symbol_checkpoint(sym, sess_obj.checkpoint(), authoritative=False)
        self.invalidate_validation_cache()
        return recon, pos_list, ord_list

    def _collect_session_recon_and_state(
        self,
        sessions_map: dict[str, LiveSession],
        *,
        error: str = "",
    ) -> tuple[
        dict[str, Any],
        list[dict[str, Any]],
        list[dict[str, Any]],
        list[str],
        dict[str, Any],
        list[dict[str, Any]],
        float,
        float,
        int,
        int,
    ]:
        """Collect ONE unified reconciliation + position + order view from sessions."""
        broker_name = self.broker_name()
        positions: list[dict[str, Any]] = []
        orders: list[dict[str, Any]] = []
        fills: list[dict[str, Any]] = []
        sl_attention: list[str] = []
        sl_protection: dict[str, Any] = {}
        recon_mismatches: list[str] = []
        uncertain_orders: list[dict[str, str]] = []
        recon_status = "NOT CONFIGURED"
        recon_blocks = False
        open_count = 0
        realized = 0.0
        unrealized = 0.0
        wins = 0
        losses = 0

        for symbol, session in sessions_map.items():
            mark = self._marks.get(symbol, 0.0)
            with contextlib.suppress(Exception):
                for pos in session.ledger.all_positions():
                    px = mark or pos.avg_price
                    pnl = pos.unrealized(px) if mark else 0.0
                    unrealized += pnl
                    realized += pos.realized_pnl
                    if pnl > 0:
                        wins += 1
                    elif pnl < 0:
                        losses += 1
                    entry = pos.avg_price or 0.0
                    basis = abs(pos.quantity) * abs(entry)
                    row_pnl = pnl + pos.realized_pnl
                    pnl_pct = (100.0 * row_pnl / basis) if basis > 0 else None
                    positions.append(
                        {
                            "symbol": pos.symbol,
                            "side": "LONG" if pos.quantity > 0 else "SHORT",
                            "quantity": abs(pos.quantity),
                            "entry_price": pos.avg_price,
                            "current_price": px,
                            "pnl": row_pnl,
                            "pnl_pct": round(pnl_pct, 2) if pnl_pct is not None else None,
                            "status": "OPEN",
                            "entry_time": self._open_since.get(symbol, ""),
                        }
                    )
            with contextlib.suppress(Exception):
                snap = session.engine.snapshot()
                for item in snap.get("orders", ()):
                    broker_oid = str(
                        item.get("broker_order_id", "") or item.get("broker_id", "") or ""
                    )
                    state_str = str(item.get("state", ""))
                    reason_str = str(item.get("reason", "") or "")
                    if state_str == "UNKNOWN" and "ऑर्डर की पुष्टि बाकी" not in reason_str:
                        reason_str = (
                            f"ऑर्डर की पुष्टि बाकी — {reason_str}"
                            if reason_str
                            else "ऑर्डर की पुष्टि बाकी"
                        )
                    order_row = {
                        "order_id": str(item.get("client_order_id", "")),
                        "broker_order_id": broker_oid,
                        "strategy": self._config.strategy_name,
                        "symbol": str(item.get("symbol", "")),
                        "side": str(item.get("side", "")),
                        "quantity": float(item.get("quantity", 0.0) or 0.0),
                        "type": str(item.get("order_type", "")),
                        "price": float(item.get("avg_fill_price") or 0.0),
                        "limit_price": float(item.get("limit_price") or 0.0),
                        "stop_price": (
                            None
                            if item.get("stop_price") is None
                            else float(item.get("stop_price") or 0.0)
                        ),
                        "trigger_price": (
                            None
                            if item.get("stop_price") is None
                            else float(item.get("stop_price") or 0.0)
                        ),
                        "intent_id": str(item.get("intent_id", "") or ""),
                        "status": state_str,
                        "broker": broker_name,
                        "reason": reason_str,
                        "filled_qty": float(item.get("filled_qty", 0.0) or 0.0),
                    }
                    audit_rec = None
                    audit_obj = getattr(session, "order_audit", None)
                    if audit_obj is not None and callable(getattr(audit_obj, "get", None)):
                        audit_rec = audit_obj.get(order_row["order_id"])
                    if audit_rec is not None:
                        order_row["verification_state"] = audit_rec.verification_state.value
                        latest_c = audit_rec.latest_confirmation
                        if latest_c is not None:
                            order_row["accepted_trigger_price"] = latest_c.accepted_trigger_price
                            order_row["confirmation_source"] = latest_c.confirmation_source
                    order_row["remaining_qty"] = max(
                        0.0, float(order_row["quantity"]) - float(order_row["filled_qty"])
                    )
                    facts = self._order_facts(item)
                    order_row.update(facts)
                    history = item.get("history")
                    if isinstance(history, (list, tuple)):
                        order_row["history"] = [str(stage) for stage, _ts in history if str(stage)]
                    orders.append(order_row)
                open_count += len(session.engine.open_orders())
            with contextlib.suppress(Exception):
                broker = getattr(session, "_broker", None)
                for fill in tuple(getattr(broker, "fills", ()) or ()):
                    fills.append(
                        {
                            "time": str(getattr(fill, "timestamp", "")),
                            "symbol": str(getattr(fill, "symbol", "")),
                            "side": str(getattr(fill, "side", "")),
                            "quantity": float(getattr(fill, "fill_qty", 0.0) or 0.0),
                            "price": float(getattr(fill, "fill_price", 0.0) or 0.0),
                            "order_id": str(getattr(fill, "client_order_id", "")),
                            "strategy": self._config.strategy_name,
                            "slippage": 0.0,
                        }
                    )
            with contextlib.suppress(Exception):
                verdict = session.reconciliation.verdict()
                verdict_status = verdict.status.value
                verdict_blocks = bool(session.reconciliation.blocks_live)
                if (
                    recon_status == "NOT CONFIGURED"
                    or verdict_blocks
                    or (not recon_blocks and verdict_status != "SYNCED")
                ):
                    recon_status = verdict_status
                recon_blocks = recon_blocks or verdict_blocks
                for reason in getattr(verdict, "reasons", ()) or ():
                    line = f"{symbol}: {reason}"
                    if line not in recon_mismatches:
                        recon_mismatches.append(line)
                for mismatch in getattr(verdict, "mismatches", ()) or ():
                    line = f"{symbol}: {mismatch}"
                    if line not in recon_mismatches:
                        recon_mismatches.append(line)
            with contextlib.suppress(Exception):
                unc_map = getattr(session, "uncertain_orders", None)
                if isinstance(unc_map, dict):
                    for info in unc_map.values():
                        if isinstance(info, dict):
                            uncertain_orders.append({str(k): str(v) for k, v in info.items()})
                            msg = str(info.get("message") or info.get("reason") or "")
                            if msg and msg not in recon_mismatches:
                                recon_mismatches.append(msg)
            with contextlib.suppress(Exception):
                pending_attr = getattr(session, "_pending_strategy_attributions", None)
                if isinstance(pending_attr, dict) and pending_attr:
                    recon_blocks = True
                    recon_status = "BLOCKED"
                    for pinfo in pending_attr.values():
                        if isinstance(pinfo, dict):
                            pmsg = str(pinfo.get("message") or "")
                            if pmsg and pmsg not in recon_mismatches:
                                recon_mismatches.append(pmsg)
            with contextlib.suppress(Exception):
                inc_map = getattr(session, "_incomplete_confirmations", None)
                if isinstance(inc_map, dict) and inc_map:
                    recon_blocks = True
                    recon_status = "BLOCKED"
                    for imsg in inc_map.values():
                        if isinstance(imsg, str) and imsg and imsg not in recon_mismatches:
                            recon_mismatches.append(imsg)
            with contextlib.suppress(Exception):
                # Strategy recovery is a readiness gate, not a broker
                # mismatch: surface its exact reason instead of hiding an
                # entry block behind a SYNCED reconciliation footer.
                block_reason = str(getattr(session, "_entry_block_reason", "") or "")
                if block_reason:
                    recon_blocks = True
                    if recon_status in ("NOT CONFIGURED", "SYNCED"):
                        recon_status = "BLOCKED"
                    line = f"{symbol}: {block_reason}"
                    if line not in recon_mismatches:
                        recon_mismatches.append(line)
            with contextlib.suppress(Exception):
                prior_map = getattr(session, "_unresolved_prior_day", None)
                if isinstance(prior_map, dict) and prior_map:
                    recon_blocks = True
                    recon_status = "BLOCKED"
                    for uinfo in prior_map.values():
                        if isinstance(uinfo, dict):
                            umsg = str(uinfo.get("message") or "")
                            if umsg and umsg not in recon_mismatches:
                                recon_mismatches.append(umsg)
            with contextlib.suppress(Exception):
                for attn_sym in getattr(session, "_sl_attention", ()) or ():
                    attn_text = str(attn_sym)
                    if attn_text and attn_text not in sl_attention:
                        sl_attention.append(attn_text)
                prot_map = getattr(session, "_stop_protection", None)
                if isinstance(prot_map, dict):
                    for prot_sym, prot_info in prot_map.items():
                        if isinstance(prot_info, dict):
                            sl_protection[str(prot_sym)] = dict(prot_info)

        if uncertain_orders:
            recon_blocks = True
            if recon_status in ("NOT CONFIGURED", "SAFE", "CLEAN", "SYNCED"):
                recon_status = "BLOCKED"
        if error:
            err_low = error.lower()
            if (
                recon_blocks
                or "reconcil" in err_low
                or "mismatch" in err_low
                or "unknown order" in err_low
                or "not_live_ready" in err_low
            ):
                recon_blocks = True
                recon_status = "BLOCKED"
                if error not in recon_mismatches:
                    recon_mismatches.append(error)
        if not recon_blocks and recon_status in ("SAFE", "CLEAN", "SYNCED"):
            recon_status = "SYNCED"

        recon_summary = {
            "status": recon_status,
            "positions": len(positions),
            "orders": open_count,
            "last_check": _utcnow_iso(),
            "mismatches": recon_mismatches[:20],
            "blocks_live": bool(recon_blocks),
            "uncertain_orders": uncertain_orders[:20],
        }
        return (
            recon_summary,
            positions,
            orders,
            sl_attention,
            sl_protection,
            fills,
            realized,
            unrealized,
            wins,
            losses,
        )

    def _checkpoint_reconciliation_fallback(
        self,
    ) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]] | None:
        """Inspect checkpoints when sessions are idle so open/prior-day state stays visible."""
        today_str = datetime.now(_VENUE_TZ).strftime("%Y-%m-%d")
        stat_sig: tuple[int, int] | None = None
        with contextlib.suppress(OSError):
            st = self._store.path.stat()
            stat_sig = (st.st_mtime_ns, st.st_size)
        cache_key = (today_str, stat_sig)
        if self._cp_fallback_cache is not None and self._cp_fallback_cache[0] == cache_key:
            return self._cp_fallback_cache[1]
        with contextlib.suppress(Exception):
            data = self._store.load()
            checkpoints = data.get("checkpoints", {})
            if not isinstance(checkpoints, dict) or not checkpoints:
                self._cp_fallback_cache = (cache_key, None)
                return None
            positions: list[dict[str, Any]] = []
            orders: list[dict[str, Any]] = []
            mismatches: list[str] = []
            uncertain_orders: list[dict[str, str]] = []
            has_open_orders = False
            for sym, cp in checkpoints.items():
                if not isinstance(cp, dict):
                    continue
                cp_date = str(cp.get("session_date") or "")
                is_same_day = cp_date == today_str
                for raw_p in cp.get("positions", ()) or ():
                    if not isinstance(raw_p, dict):
                        continue
                    qty = float(raw_p.get("quantity", 0.0) or 0.0)
                    if abs(qty) <= 1e-9:
                        continue
                    psym = str(raw_p.get("symbol") or sym)
                    avg = float(raw_p.get("avg_price", 0.0) or 0.0)
                    real_pnl = float(raw_p.get("realized_pnl", 0.0) or 0.0)
                    mark = self._marks.get(psym, 0.0) or avg
                    unreal = (mark - avg) * qty if avg > 0 else 0.0
                    row_pnl = unreal + real_pnl
                    basis = abs(qty) * abs(avg)
                    positions.append(
                        {
                            "symbol": psym,
                            "side": "LONG" if qty > 0 else "SHORT",
                            "quantity": abs(qty),
                            "entry_price": avg,
                            "current_price": mark,
                            "pnl": row_pnl,
                            "pnl_pct": round(100.0 * row_pnl / basis, 2) if basis > 0 else None,
                            "status": "OPEN",
                            "entry_time": self._open_since.get(psym, ""),
                        }
                    )
                    if is_same_day:
                        mismatches.append(
                            f"{psym}: local checkpoint holds {qty:g} open qty "
                            "— reconciliation required"
                        )
                    else:
                        mismatches.append(
                            f"{psym}: पिछले दिन ({cp_date or '?'}) की पोज़िशन ({qty:g}) की पुष्टि बाकी"
                        )
                eng = cp.get("engine") or {}
                for item in eng.get("orders", ()) or ():
                    if not isinstance(item, dict):
                        continue
                    state_str = str(item.get("state", ""))
                    cid = str(item.get("client_order_id", ""))
                    if state_str in (
                        "UNKNOWN",
                        "CREATED",
                        "VALIDATED",
                        "SUBMITTED",
                        "ACKNOWLEDGED",
                        "PARTIALLY_FILLED",
                        "CANCEL_PENDING",
                        "MODIFY_PENDING",
                    ):
                        has_open_orders = True
                        reason_str = str(item.get("reason", "") or "")
                        detail_msg = reason_str or "broker confirmation pending"
                        if state_str == "UNKNOWN" or not is_same_day:
                            msg = f"ऑर्डर की पुष्टि बाकी — {cid}: {detail_msg}"
                            uncertain_orders.append(
                                {
                                    "client_order_id": cid,
                                    "symbol": str(item.get("symbol") or sym),
                                    "side": str(item.get("side") or ""),
                                    "quantity": str(item.get("quantity") or ""),
                                    "reason": reason_str,
                                    "message": msg,
                                }
                            )
                            mismatches.append(msg)
                        else:
                            mismatches.append(
                                f"ऑर्डर {cid} ({item.get('symbol') or sym}, "
                                f"{state_str}) की पुष्टि बाकी"
                            )
                        orders.append(
                            {
                                "order_id": cid,
                                "broker_order_id": str(item.get("broker_order_id") or ""),
                                "strategy": self._config.strategy_name,
                                "symbol": str(item.get("symbol") or sym),
                                "side": str(item.get("side") or ""),
                                "quantity": float(item.get("quantity", 0.0) or 0.0),
                                "type": str(item.get("order_type", "")),
                                "price": float(item.get("avg_fill_price") or 0.0),
                                "limit_price": float(item.get("limit_price") or 0.0),
                                "intent_id": str(item.get("intent_id") or ""),
                                "status": state_str,
                                "broker": self.broker_name(),
                                "reason": reason_str,
                                "filled_qty": float(item.get("filled_qty", 0.0) or 0.0),
                            }
                        )
            if positions or uncertain_orders or has_open_orders:
                recon = {
                    "status": "BLOCKED",
                    "positions": len(positions),
                    "orders": len(orders),
                    "last_check": "",
                    "mismatches": mismatches[:20],
                    "blocks_live": True,
                    "uncertain_orders": uncertain_orders[:20],
                }
                self._cp_fallback_cache = (cache_key, (recon, positions, orders))
                return recon, positions, orders
        self._cp_fallback_cache = (cache_key, None)
        return None

    def _effective_reconciliation_state(
        self,
    ) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
        """Authoritative reconciliation state across live sessions, errors, and checkpoints."""
        with self._state_lock:
            sessions_map = dict(self._sessions)
        if sessions_map:
            recon, pos_list, ord_list, _attn, _prot, _f, _r, _u, _w, _l = (
                self._collect_session_recon_and_state(sessions_map)
            )
            self._last_reconciliation = dict(recon)
            self._last_reconciled_positions = list(pos_list)
            self._last_reconciled_orders = list(ord_list)
            return recon, pos_list, ord_list
        if self._last_reconciliation:
            return (
                dict(self._last_reconciliation),
                list(self._last_reconciled_positions),
                list(self._last_reconciled_orders),
            )
        cp_fallback = self._checkpoint_reconciliation_fallback()
        if cp_fallback is not None:
            return cp_fallback
        if self._recovery_reconciliation in ("BLOCKED", "ERROR") or (
            "reconcil" in f"{self._blocked_start_reason} {self._status_reason}".lower()
        ):
            reason = self._blocked_start_reason or self._status_reason or "reconciliation blocked"
            return (
                {
                    "status": "BLOCKED",
                    "positions": 0,
                    "orders": 0,
                    "last_check": "",
                    "mismatches": [reason],
                    "blocks_live": True,
                    "uncertain_orders": [],
                },
                [],
                [],
            )
        return (
            {
                "status": "SYNCED",
                "positions": 0,
                "orders": 0,
                "last_check": "",
                "mismatches": [],
                "blocks_live": False,
                "uncertain_orders": [],
            },
            [],
            [],
        )

    def snapshot(self) -> dict[str, Any]:
        # Snapshots must stay strictly read-only and non-blocking: never drain
        # queued timer ticks inline on gateway/UI reader threads (the main runner
        # event loop pumps ticks at its own cadence).
        if self._status == "RUNNING" and self._worker_started and not self._timer.is_running:
            self._degrade("worker timer is not running")
        blockers = self.validate() if self._status != "RUNNING" else ()
        if self._status != "RUNNING":
            # A previous failed START must not keep describing a state that
            # no longer exists (see _reconcile_blocked_start_reason).
            self._reconcile_blocked_start_reason(blockers)
        broker_name = self.broker_name()
        connected = False
        broker_reason = "not started"
        positions: list[dict[str, Any]] = []
        orders: list[dict[str, Any]] = []
        fills: list[dict[str, Any]] = []
        realized = 0.0
        unrealized = 0.0
        wins = 0
        losses = 0
        open_count = 0
        fill_count = 0
        recon_status = "NOT CONFIGURED"
        recon_blocks = False
        recon_mismatches: list[str] = []
        sl_attention: list[str] = []
        sl_protection: dict[str, Any] = {}
        kill_halted = bool(self.is_halted())
        lifecycle = "STOPPED"
        strategy_state: dict[str, Any] | None = None
        # Copy under the handoff lock: STOP swaps _sessions on the worker
        # thread while the poll thread snapshots — iterating a mutating
        # dict would raise RuntimeError mid-read.
        with self._state_lock:
            sessions_map = dict(self._sessions)
            sessions_first = sessions_map[next(iter(sessions_map))] if sessions_map else None
        if sessions_first is not None:
            first = sessions_first
            with contextlib.suppress(Exception):
                broker = getattr(first, "_broker", None)
                if broker is not None:
                    cached_fn = getattr(broker, "cached_health", None)
                    if callable(cached_fn):
                        connected, broker_reason = cast(tuple[bool, str], cached_fn())
                    else:
                        connected, broker_reason = broker.health()
            with contextlib.suppress(Exception):
                kill_halted = bool(first._risk.kill_switch.is_halted())
            with contextlib.suppress(Exception):
                lifecycle = first._lifecycle.state.value
            (
                recon_summary,
                positions,
                orders,
                sl_attention,
                sl_protection,
                fills,
                realized,
                unrealized,
                wins,
                losses,
            ) = self._collect_session_recon_and_state(sessions_map)
            self._last_reconciliation = dict(recon_summary)
            self._last_reconciled_positions = list(positions)
            self._last_reconciled_orders = list(orders)
            recon_status = str(recon_summary["status"])
            recon_blocks = bool(recon_summary["blocks_live"])
            recon_mismatches = list(recon_summary["mismatches"])
            open_count = int(recon_summary["orders"])
            fill_count = len(fills)
            strategy_state = {
                "id": self._config.strategy_name,
                "version": self._strategy_version,
                "status": self._status,
                "mode": self._config.mode,
                "instrument": ", ".join(self._config.symbols),
                "timeframe": self._config.timeframe,
                "live_supported": True,
                "warmup": _WARMUP_BARS,
                "state": "; ".join(
                    f"{s}: {self._last_signal.get(s, 'no signal yet')}"
                    for s in self._config.symbols
                ),
                **self._registry_strategy_facts(self._config.strategy_name),
            }
            self._track_open_since()
        else:
            recon_summary, positions, orders = self._effective_reconciliation_state()
            recon_status = str(recon_summary["status"])
            recon_blocks = bool(recon_summary["blocks_live"])
            recon_mismatches = list(recon_summary["mismatches"])
            open_count = int(recon_summary["orders"])
            realized = sum(float(p.get("pnl", 0.0) or 0.0) for p in positions)
        if strategy_state is None:
            # No hidden/default strategy (Phase 1): an unselected strategy
            # renders empty — id "", no symbols, NOT READY downstream — never
            # as OBR C1C4 or any other global fallback.
            strat_name = self._config.strategy_name or ""
            strat_tf = self._config.timeframe or ""
            strat_syms = self._config.symbols
            strat_status = "NOT READY" if not strat_name else "ACTIVE"
            try:
                from strategy.registry import get_strategy_registry

                reg = get_strategy_registry()
                if strat_name and reg.contains(strat_name):
                    defn = reg.get(strat_name)
                    strat_tf = strat_tf or defn.timeframe
                    strat_status = defn.status or "ACTIVE"
            except Exception:
                pass
            strategy_state = {
                "id": strat_name,
                "version": self._strategy_version or "1.0.0",
                "status": strat_status,
                "mode": self._config.mode,
                "instrument": ", ".join(strat_syms),
                "timeframe": strat_tf,
                "live_supported": True,
                "warmup": _WARMUP_BARS,
                "state": "IDLE" if self._status == "STOPPED" else self._status,
                **self._registry_strategy_facts(strat_name),
            }
        total = realized + unrealized
        exposure = sum(abs(p["quantity"]) * (p["current_price"] or 0.0) for p in positions)
        running = self._status == "RUNNING"
        account = (
            dict(self._account_state)
            if running
            else {"ready": False, "reason": "session not running"}
        )
        execution_ready = running and not recon_blocks and not kill_halted
        execution_reason = ""
        if not running:
            if blockers:
                # Fresh live validation is the current truth; a stale
                # failed-START string must never outrank it.
                execution_reason = "; ".join(blockers)
            else:
                execution_reason = self._status_reason or "session not running"
        elif recon_blocks:
            execution_reason = "reconciliation blocks live"
        elif kill_halted:
            execution_reason = "kill switch halted"
        feed = self._feed_kind if running else "none"
        # SYSTEM broker view: the manager owns auth, LIVE only consumes it.
        # Transitions (connect/disconnect) are recorded once per edge so the
        # stream tells the venue story without per-poll spam.
        manager_snap: dict[str, Any] = {}
        if self._broker_manager is not None:
            with contextlib.suppress(Exception):
                manager_snap = self._broker_manager.snapshot() or {}
        view = self._broker_view(manager_snap=manager_snap if manager_snap else None)
        self._note_broker_transitions(view)
        # Session health wins while running; otherwise the SYSTEM manager
        # is the venue truth (idle sessions report "not started").
        if broker_reason == "not started":
            connected = view["connected"]
            broker_reason = view["reason"] or (
                f"{view['display']} connected" if view["connected"] else "not started"
            )
        else:
            connected = connected or view["connected"]
        # Phase-3: resolve sizing capital BEFORE quotes/risk blocks render,
        # so every number below derives from the same venue truth.
        self._refresh_risk_capital(view)
        universe = self.available_symbols() or tuple(self._config.symbols)
        if self._config.strategy_name and not self._config.symbols and universe:
            self._config.symbols = universe
        quotes = self._universe_quotes(universe)
        # Policy configuration is a separate fact from sizing: broker capital
        # can be READY while the active policy is invalid (or the native kernel
        # is stale). Keep both so the UI can never paint a green risk badge on
        # a policy that cannot pass the LIVE gate.
        risk_policy = RiskPolicy()
        try:
            from execution.broker.gates import risk_configuration_valid

            risk_config_ok, risk_config_reasons = risk_configuration_valid(risk_policy)
        except Exception as exc:  # noqa: BLE001 - a status probe must not crash a snapshot
            risk_config_ok, risk_config_reasons = (
                False,
                (f"risk policy check unavailable: {exc}",),
            )
        risk_status = (
            "HALTED"
            if kill_halted
            else ("BLOCKED" if (recon_blocks or not risk_config_ok) else "READY")
        )
        risk_policy_facts: dict[str, Any] = {
            "max_position_qty": risk_policy.max_position_qty,
            "max_order_qty": risk_policy.max_order_qty,
            "max_notional": risk_policy.max_notional,
            "max_exposure_pct": risk_policy.max_exposure_pct,
            "daily_loss_limit": risk_policy.daily_loss_limit,
            "strategy_loss_limit": risk_policy.strategy_loss_limit,
            "cooldown_seconds": risk_policy.cooldown_seconds,
            "max_orders_per_day": risk_policy.max_orders_per_day,
            "require_fresh_data_seconds": risk_policy.require_fresh_data_seconds,
        }
        now_iso = _utcnow_iso()
        now_time = now_iso.split("T")[1][:8] if "T" in now_iso else ""

        if running and self._session_start_epoch is not None:
            elapsed_sec = max(0, int(time.time() - self._session_start_epoch))
            duration_str = f"Running for: {format_duration(elapsed_sec)}"
            started_str = self._started_at or "—"
            stopped_str = "—"
        elif self._started_at and self._stopped_at:
            elapsed_sec = self._elapsed_seconds
            duration_str = f"Total runtime: {format_duration(elapsed_sec)}"
            started_str = self._started_at
            stopped_str = self._stopped_at
        elif self._started_at:
            elapsed_sec = self._elapsed_seconds
            duration_str = f"Total runtime: {format_duration(elapsed_sec)}"
            started_str = self._started_at
            stopped_str = "—"
        else:
            elapsed_sec = 0
            duration_str = "—"
            started_str = "—"
            stopped_str = "—"

        orders_submitted = len(orders)
        orders_pending = sum(
            1
            for o in orders
            if str(o.get("status", "")).upper()
            in ("OPEN", "PENDING", "WORKING", "SUBMITTED", "ACCEPTED")
        )
        today_str = _ist_session_date()
        orders_filled = sum(
            1 for o in orders if str(o.get("status", "")).upper() in ("FILLED", "COMPLETE")
        )
        orders_rejected = sum(
            1 for o in orders if str(o.get("status", "")).upper() in ("REJECTED", "DENIED")
        )
        orders_cancelled = sum(
            1 for o in orders if str(o.get("status", "")).upper() in ("CANCELLED", "EXPIRED")
        )
        orders_today_count = sum(
            1 for o in orders if str(o.get("session_date") or "").strip() == today_str
        )
        fills_today_count = sum(
            1
            for o in orders
            if str(o.get("session_date") or "").strip() == today_str
            and str(o.get("status", "")).upper() in ("FILLED", "COMPLETE")
        )
        orders_session_scope = (
            "All sessions (cumulative)" if len(orders) > orders_today_count else "Today"
        )

        from broker.providers.fyers.live_market_data import (
            get_nse_market_session,
            is_nse_market_open,
        )

        market_open = is_nse_market_open()
        market_session = get_nse_market_session()
        if market_open and not market_session.get("is_open", False):
            market_session = {
                "session": "OPEN",
                "is_open": True,
                "description": "Market Open (Regular Trading Session)",
                "current_time_ist": market_session.get("current_time_ist", ""),
                "next_session": "15:30 IST (Market Close)",
            }
        elif not market_open and market_session.get("is_open", False):
            market_session = {
                "session": "CLOSED",
                "is_open": False,
                "description": "Market Closed",
                "current_time_ist": market_session.get("current_time_ist", ""),
                "next_session": "09:15 IST (Market Open)",
            }

        if isinstance(strategy_state, dict):
            strat_name_str = str(strategy_state.get("id") or "")
            strategy_state["started_at"] = started_str
            strategy_state["stopped_at"] = stopped_str
            strategy_state["duration"] = duration_str
            strategy_state["today_signals"] = self._signals_generated
            strategy_state["signals_executed"] = orders_filled
            strategy_state["signals_rejected"] = max(orders_rejected, self._signals_blocked)
            strategy_state["positions_long_count"] = sum(
                1 for p in positions if p.get("side") in ("LONG", "BUY")
            )
            strategy_state["positions_short_count"] = sum(
                1 for p in positions if p.get("side") in ("SHORT", "SELL")
            )
            strategy_state["orders_filled_count"] = orders_filled
            strategy_state["orders_working_count"] = orders_pending
            strategy_state["orders_rejected_count"] = max(orders_rejected, self._signals_blocked)
            strategy_state["logic"] = f"{strat_name_str} (unchanged)"
            if running:
                if not market_open:
                    strategy_state["runtime_status"] = "WAITING_FOR_MARKET"
                    strategy_state["runtime_label"] = "WAITING FOR MARKET"
                    strategy_state["status_message"] = (
                        "Engine running; awaiting market open (09:15 IST)"
                    )
                else:
                    strategy_state["runtime_status"] = "RUNNING"
                    strategy_state["runtime_label"] = "RUNNING"
                    strategy_state["status_message"] = "Strategy evaluating live market ticks"
            else:
                strategy_state["runtime_status"] = "LOADED"
                strategy_state["runtime_label"] = "STOPPED"
                strategy_state["status_message"] = "Strategy loaded and ready"
        is_conn = bool((running and feed == "live") or view.get("connected"))
        fresh_live_quotes = sum(
            1 for q in quotes if isinstance(q, dict) and q.get("price_source") == "live_feed"
        )
        if is_conn:
            if not market_open:
                sess_key = str(market_session.get("session", "CLOSED")).upper()
                if sess_key == "HOLIDAY":
                    ws_status = "HOLIDAY"
                    md_status = "HOLIDAY"
                elif sess_key in ("PRE_OPEN", "PRE_MARKET"):
                    ws_status = "PRE-MARKET"
                    md_status = "PRE-MARKET"
                elif sess_key == "UNKNOWN":
                    ws_status = "UNKNOWN"
                    md_status = "UNKNOWN"
                else:
                    ws_status = "MARKET CLOSED"
                    md_status = "MARKET CLOSED"
            elif view.get("status") == "DEGRADED":
                ws_status = "DEGRADED"
                md_status = "DEGRADED" if running else "STOPPED"
            elif not running:
                # Broker auth is not a feed: a stopped engine streaming
                # nothing must never inherit STREAMING from stored candles.
                ws_status = "CONNECTED"
                md_status = "STOPPED"
            elif feed != "live":
                ws_status = "CONNECTED"
                md_status = "STALE"
            elif fresh_live_quotes:
                ws_status = "LIVE"
                md_status = "STREAMING"
            else:
                # Socket/subscriptions are up but no venue tick has landed
                # yet. Amber WAITING, never green STREAMING.
                ws_status = "CONNECTED"
                md_status = "WAITING"
        else:
            ws_status = "NOT CONFIGURED" if not view.get("configured") else "DISCONNECTED"
            md_status = "STOPPED" if not running else "NO DATA"
        # Real venue-tick facts from feed observations
        md_last_tick = ""
        if self._mark_times:
            for t in self._mark_times.values():
                if t and (not md_last_tick or t > md_last_tick):
                    md_last_tick = t
        if not md_last_tick:
            md_last_tick = str(view.get("last_tick_time") or "")
        md_freshness_s: float | None = None
        if md_last_tick:
            with contextlib.suppress(Exception):
                t_clean = md_last_tick.replace("Z", "+00:00")
                dt = datetime.fromisoformat(t_clean)
                if dt.tzinfo is None:
                    # Venue stamps are IST wall-clock; interpreting them as
                    # the host clock makes freshness wrong on a UTC server.
                    dt = dt.replace(tzinfo=timezone(timedelta(hours=5, minutes=30)))
                md_freshness_s = max(0.0, round(time.time() - dt.timestamp(), 2))

        any_live_quote = any(
            isinstance(q, dict) and q.get("price_source") == "live_feed" for q in quotes
        )
        # Provenance, not presence: a local-tail mark is stored data even while
        # the engine runs, so only a quote the resolver labelled live counts.
        market_price_source = "live_feed" if any_live_quote else "candle_store"
        md_session_health: dict[str, Any] = {}
        for symbol, session in self._sessions.items():
            health_fn = getattr(session, "market_data_health", None)
            if callable(health_fn):
                with contextlib.suppress(Exception):
                    md_session_health[symbol] = health_fn()
        md_delivery: list[dict[str, Any]] = []
        md_upstream_diag: dict[str, Any] = {}
        md_per_symbol: dict[str, Any] = {}
        for fanout in self._market_fanouts:
            stats = fanout.stats()
            healthy, reason = fanout.health()
            stats["transport"] = {"healthy": bool(healthy), "reason": str(reason)}
            md_delivery.append(stats)
            with contextlib.suppress(Exception):
                md_upstream_diag.update(fanout.upstream_diagnostics())
            with contextlib.suppress(Exception):
                md_per_symbol.update(fanout.per_symbol_stats())

        avail_strategies = self.available_strategies()
        snap = {
            "mode": self._config.mode,
            "session_status": self._status,
            "desired_status": self._desired_status,
            "worker_started": bool(self._worker_started),
            "worker_alive": bool(self._worker_started and self._timer.is_running),
            "recovery": self.recovery_status(),
            "status_reason": self._status_reason,
            "last_error_reason": self._last_error_reason,
            "last_error_at": self._last_error_at,
            "as_of": now_iso,
            "websocket": {
                "status": ws_status,
                "latency_ms": (
                    view.get("latency_ms")
                    if view.get("latency_ms") is not None
                    else (None if not market_open else (25.0 if running else None))
                ),
                "channel": "NSE Live",
                "timeframe": self._config.timeframe or "15s",
                # Empty universe subscribes to nothing (never a fake count).
                "subscribed_symbols": len(universe),
                "last_tick_time": md_last_tick or str(view.get("last_tick_time") or ""),
                "reconnect_count": 0,
                "last_error": "",
                "market_session": str(market_session.get("session", "CLOSED")),
                "session_desc": str(market_session.get("description", "")),
            },
            "market_data": {
                "status": md_status,
                "exchange": "NSE Cash",
                "timeframe": self._config.timeframe or "15s",
                "subscribed_symbols": len(universe),
                # Real venue-tick facts only
                "last_tick_time": md_last_tick,
                "freshness_age_s": md_freshness_s,
                "price_source": market_price_source,
                "health": md_session_health,
                "delivery": md_delivery,
                # Per-symbol provenance: persisted in the remote snapshot so a
                # silent symbol is distinguishable from a silent socket.
                "diagnostics": {
                    "upstream": md_upstream_diag,
                    "fanout": md_per_symbol,
                },
                "market_session": str(market_session.get("session", "CLOSED")),
                "session_desc": str(market_session.get("description", "")),
            },
            "risk_engine": {
                "raw_capital": self._risk_engine.raw_capital,
                "leverage": self._risk_engine.leverage,
                "per_trade_risk_pct": self._risk_engine.per_trade_risk_pct,
                "effective_capital": self._risk_engine.effective_capital,
                "max_allowed_risk": self._risk_engine.max_allowed_risk,
                "status": risk_status,
                # Phase-3 sizing truth (additive; existing keys untouched):
                # broker available capital feeding the engine, its source,
                # and whether sizing is READY or blocked (with reason).
                "broker_capital": (self._risk_capital.available if self._risk_capital else None),
                "capital_source": (self._risk_capital.source if self._risk_capital else "none"),
                "sizing_status": self._risk_status,
                "sizing_reason": self._risk_reason,
                # Configuration truth is independent of sizing: the LIVE gate
                # reads this, and the UI renders the exact failed limits.
                "configuration_valid": risk_config_ok,
                "configuration_reasons": list(risk_config_reasons),
                "policy": dict(risk_policy_facts),
            },
            "selected_symbol": self._selected_symbol,
            "broker": {
                "name": view["display"] or broker_name,
                "environment": self._config.mode,
                "connected": connected,
                "reason": broker_reason,
                "account_id": view["account_id"],
                "status": "CONNECTED" if connected else view["status"],
            },
            "strategy": strategy_state,
            "positions": positions,
            "position": positions[0] if len(positions) == 1 else None,
            "orders": orders[-50:],
            # Authoritative IST trading date for the UI's Today/History split.
            "today_session_date": _ist_session_date(),
            "fills": fills[-50:],
            "pnl": {
                "realized": realized,
                "unrealized": unrealized,
                "total": total,
                "exposure": exposure,
                "orders": len(orders),
                "fills": fill_count,
                "wins": wins,
                "losses": losses,
            },
            "risk": {
                "status": risk_status,
                "limits": [
                    (
                        "per_trade_risk",
                        f"{self._risk_engine.per_trade_risk_pct * 100:.2f}% "
                        f"({self._risk_engine.leverage:g}x)",
                        "ok",
                    ),
                    (
                        "max_order_qty",
                        _risk_limit_text(risk_policy.max_order_qty),
                        "ok" if risk_config_ok else "invalid",
                    ),
                    (
                        "max_position_qty",
                        _risk_limit_text(risk_policy.max_position_qty),
                        "ok" if risk_config_ok else "invalid",
                    ),
                    *[
                        (name, _risk_limit_text(value), "ok")
                        for name, value in (
                            ("max_notional", risk_policy.max_notional),
                            ("max_exposure_pct", risk_policy.max_exposure_pct),
                            ("daily_loss_limit", risk_policy.daily_loss_limit),
                            ("strategy_loss_limit", risk_policy.strategy_loss_limit),
                            ("max_orders_per_day", risk_policy.max_orders_per_day),
                            (
                                "require_fresh_data_seconds",
                                risk_policy.require_fresh_data_seconds,
                            ),
                        )
                        if value is not None
                    ],
                ],
                "configuration_valid": risk_config_ok,
                "configuration_reasons": list(risk_config_reasons),
                "policy": dict(risk_policy_facts),
                "decisions": [],
            },
            "reconciliation": {
                "status": recon_status,
                "positions": len(positions),
                "orders": open_count,
                "last_check": str(recon_summary.get("last_check", "")),
                "mismatches": recon_mismatches[:20],
                "blocks_live": bool(recon_blocks),
                "uncertain_orders": list(recon_summary.get("uncertain_orders", ()))[:20],
            },
            "kill": {"halted": kill_halted, "level": ""},
            "account": account,
            "execution": {
                "ready": execution_ready,
                "reason": execution_reason,
                "sl_attention": sl_attention,
                "unprotected_positions": len(sl_attention),
                "sl_protection": sl_protection,
            },
            "feed": feed,
            "lifecycle": lifecycle,
            "events": list(self._activity)[-100:],
            "quotes": quotes,
            "capital": self._capital_block(view, now_time),
            "market_symbol": self._config.symbols[0] if self._config.symbols else "",
            "market_timeframe": self._config.timeframe,
            "market_bars": self._chart_bars(),
            "available_strategies": avail_strategies,
            "available_symbols": universe,
            "selected_symbols": self._config.symbols,
            "available_timeframes": self._setup_timeframes(),
            "selected_timeframe": self._config.timeframe,
            "quantity": self._config.quantity,
            "start_blockers": blockers,
            "active_positions": len(positions),
            "open_orders": open_count,
            "session_timing": {
                "status": self._status,
                "started_at": started_str,
                "stopped_at": stopped_str,
                "duration": duration_str,
                "elapsed_seconds": elapsed_sec,
                "start_epoch": self._session_start_epoch,  # float Unix epoch or None
            },
            "signals_generated": self._signals_generated,
            "brokers": (
                [dict(b) for b in manager_snap.get("brokers", []) if isinstance(b, dict)]
                if manager_snap
                else []
            ),
            "orders_submitted": orders_submitted,
            "orders_pending": orders_pending,
            "orders_filled": orders_filled,
            "orders_rejected": orders_rejected,
            "orders_cancelled": orders_cancelled,
            "orders_today_count": orders_today_count,
            "fills_today_count": fills_today_count,
            "orders_session_scope": orders_session_scope,
        }
        # 7 Authoritative State Dimensions
        eng_dim = (
            "RUNNING"
            if self._status == "RUNNING"
            else (
                "STARTING"
                if self._status == "STARTING"
                else (
                    "STOPPING"
                    if self._status == "STOPPING"
                    else ("FAILED" if self._status in ("ERROR", "FAILED") else "STOPPED")
                )
            )
        )
        mkt_dim = str(market_session.get("session", "CLOSED"))
        if running and not market_open:
            md_dim = "IDLE"
        elif running and fresh_live_quotes:
            md_dim = "LIVE"
        elif running and view.get("connected"):
            md_dim = "CONNECTING"
        elif view.get("status") == "DEGRADED":
            md_dim = "STALE"
        elif view.get("connected"):
            md_dim = "IDLE"
        else:
            md_dim = "DISCONNECTED"

        brk_dim = (
            "CONNECTED"
            if view.get("connected")
            else ("ERROR" if view.get("status") in ("ERROR", "FAILED") else "DISCONNECTED")
        )
        if running and not market_open:
            strat_dim = "WAITING_FOR_MARKET"
        elif running and market_open:
            strat_dim = "RUNNING"
        elif self._status == "STARTING":
            strat_dim = "INITIALIZING"
        elif self._status in ("ERROR", "FAILED"):
            strat_dim = "ERROR"
        else:
            strat_dim = "LOADED"

        # Overall risk dimension: a config-invalid policy or a recon/kill block
        # outranks a READY sizing verdict. Sizing alone is never a green light.
        risk_val = (
            risk_status
            if risk_status in ("HALTED", "BLOCKED")
            else str(self._risk_status or risk_status).upper()
        )
        if "BLOCKED" in risk_val or "FAIL" in risk_val or "NOT READY" in risk_val:
            rsk_dim = "BLOCKED"
        elif risk_val in ("READY", "OK", "PASS"):
            rsk_dim = "READY"
        else:
            rsk_dim = "NOT_VALIDATED"

        if kill_halted:
            exec_dim = "HALTED"
        elif self._config.mode == "LIVE" and self.is_live_confirmed():
            exec_dim = "ARMED"
        else:
            exec_dim = "DISARMED"

        snap["engine_state"] = eng_dim
        snap["market_state"] = mkt_dim
        snap["market_data_state"] = md_dim
        snap["broker_state"] = brk_dim
        snap["strategy_state_dim"] = strat_dim
        snap["risk_state"] = rsk_dim
        snap["execution_state"] = exec_dim
        snap["authoritative_state"] = {
            "engine": eng_dim,
            "market": mkt_dim,
            "market_data": md_dim,
            "broker": brk_dim,
            "strategy": strat_dim,
            "risk": rsk_dim,
            "execution": exec_dim,
        }
        snap["market_session"] = market_session

        # Readiness rows always exist (idle included): the checklist renders
        # backend verdicts, never an empty panel.
        snap["gates"] = self._readiness_gates(snap, view, quotes)
        # Phase-7 unified eligibility diagnostics (read-only, bounded):
        # system + strategy summaries plus per-symbol verdicts, reusing the
        # snapshot's own quotes and reconciliation facts (no double reads,
        # no recursion — the engine never calls snapshot() from here).
        snap["eligibility"] = self.eligibility_snapshot(
            quotes=quotes,
            recon_blocks=recon_blocks,
            recon_reason=recon_status,
            precomputed_validate=blockers if self._status != "RUNNING" else None,
            precomputed_strategies=avail_strategies,
        )
        # Lifecycle progress mirror: the same stage/detail the async worker
        # streams as command_progress frames, so a reconnected or late-
        # joining client still sees where START/STOP stands.
        snap["lifecycle_progress"] = dict(self._lifecycle_progress)
        return snap

    # ── session construction (same record, same engine, per-symbol) ─────

    def _compiled(self, record: Any) -> Any:
        key = f"{record.id}:{record.version}"
        code = record.code
        cached = self._compiled_cache.get(key)
        if cached is not None and cached[0] == code:
            return cached[1]
        compiled = compile_strategy(code)
        self._compiled_cache[key] = (code, compiled)
        return compiled

    def _build_sessions(
        self,
        progress_cb: Any = None,
        cancel_event: Any = None,
        gen: int | None = None,
    ) -> None:
        assert self._config.strategy_name and self._config.symbols and self._config.timeframe
        # Tear down the previous run *before* probing the venue. The probe
        # reuses the shared plugin face; tearing down afterwards would close
        # the face the new sessions just connected to.
        self._teardown_sessions()
        self._emit_progress(progress_cb, "resolving", "resolving strategy")
        if gen is not None and self._lifecycle_cancelled(cancel_event, gen):
            raise LiveConfigError("cancelled by STOP")
        record = self._resolve_strategy_record(self._config.strategy_name)
        if record is None:
            available = list(self.available_strategies())
            avail_str = (
                f" (available: {', '.join(available)})" if available else " (none registered)"
            )
            raise LiveConfigError(f"strategy not found: {self._config.strategy_name}{avail_str}")
        try:
            compiled = self._compiled(record)
        except Exception as exc:
            raise LiveConfigError(f"strategy does not compile: {exc}") from exc
        from execution.modes import ExecutionModeError, parse_mode

        try:
            mode = parse_mode(self._config.mode)
        except ExecutionModeError as exc:
            raise LiveConfigError(str(exc)) from exc
        if mode is not ExecutionMode.LIVE:
            raise LiveConfigError(
                "live service requires mode LIVE (BACKTEST runs in the backtest "
                "engine, not the live session)"
            )
        self._ensure_live_venues()
        md_faces: dict[str, Any] = {}
        self._feed_kind = "local"
        self._live_venue_id = ""
        self._account_state = {"ready": False, "reason": "session not running"}
        self._live_venue_id = self._resolve_live_venue_id(self.broker_name()) or ""
        if not self._live_venue_id:
            raise LiveConfigError(f"no live trading venue for broker {self.broker_name()!r}")
        self._emit_progress(progress_cb, "probing", "connecting to live broker venue")
        md_faces = self._probe_live_venue(self._live_venue_id)
        if md_faces:
            self._feed_kind = "live"
        # Original v5.3.0 FNOUniverseEngine: venue-native F&O classification,
        # proven once per run. None = unproven (every symbol keeps the
        # standard 15:15 EOD exit — never silently treat everyone as non-F&O).
        fno_symbols: set[str] | None = None
        if mode is ExecutionMode.LIVE and md_faces:
            trading_face = next(iter(md_faces.values()), None)
            classify = getattr(trading_face, "fno_underlyings", None)
            if callable(classify):
                try:
                    fno_symbols = cast("set[str] | None", classify(tuple(self._config.symbols)))
                except Exception as exc:  # noqa: BLE001 - fail safe
                    fno_symbols = None
                    with contextlib.suppress(Exception):
                        self._record_activity(
                            self._config.strategy_name or "session",
                            "",
                            f"FNO_CLASSIFICATION_FAILED: {exc} — "
                            "all symbols exit at 15:15; 15:08 requires the venue option chain",
                            "error",
                            "SYSTEM",
                        )
        base_dir = self._data_dir / "live" / "sessions"
        try:
            from data.candle_policy import EXCLUDED_SESSIONS
            from data.settings import NSE_HOLIDAYS, NSE_SPECIAL_SESSIONS

            market_holidays = tuple(sorted(NSE_HOLIDAYS))
            market_special_sessions = dict(NSE_SPECIAL_SESSIONS)
            market_excluded_dates = tuple(sorted(EXCLUDED_SESSIONS.keys()))
        except Exception:
            market_holidays = ()
            market_special_sessions = {}
            market_excluded_dates = ()
        sessions: dict[str, LiveSession] = {}
        attempted_sessions: dict[str, LiveSession] = {}
        attempted_lock = threading.Lock()
        try:
            has_local_store = bool(self._repository.list_symbols())
            trading_face: Any = None
            if self._live_venue_id:
                with contextlib.suppress(Exception):
                    from broker.registry import default_registry
                    from broker.vocab import Domain

                    venue_rec = default_registry().get(self._live_venue_id)
                    trading_face = venue_rec.plugin.face(Domain.TRADING)
            session_bars_by_symbol: dict[str, tuple[Bar, ...]] = {}
            if mode == ExecutionMode.LIVE and trading_face is not None:
                from concurrent.futures import ThreadPoolExecutor

                from app.services.session_recovery import (
                    HistoricalRecoveryError,
                    fetch_and_validate_session_candles,
                )

                def _fetch_sym(sym: str) -> tuple[str, tuple[Bar, ...], str]:
                    try:
                        # BUG-03: OBR C1C4 LIVE never falls back to Local PC CandleDB
                        # or EC2 candle_buffer.db as authoritative strategy candle truth.
                        strat_label = str(
                            getattr(record, "name", None)
                            or getattr(record, "id", None)
                            or self._config.strategy_name
                            or ""
                        )
                        is_obr_strat = "obr" in strat_label.lower()
                        bars, rep = fetch_and_validate_session_candles(
                            trading_face,
                            sym,
                            self._config.timeframe,
                            data_dir=self._data_dir,
                            fail_fast=False,
                            allow_local_cache=(not is_obr_strat),
                        )
                        if rep.status == "FAILED":
                            return sym, (), str(rep.detail or f"{sym} missing session candles")
                        return sym, bars, ""
                    except HistoricalRecoveryError as exc:
                        return sym, (), str(exc)
                    except Exception as exc:  # noqa: BLE001
                        return sym, (), str(exc)

                syms_list = list(self._config.symbols)
                # Bounded concurrency (max 2) avoids 8-way REST bursts on FYERS rate limits.
                max_w = min(2, len(syms_list)) if syms_list else 1
                self._emit_progress(
                    progress_cb, "history", "fetching session history", 0, len(syms_list)
                )
                recovery_failures: dict[str, str] = {}
                with ThreadPoolExecutor(max_workers=max_w) as pool:
                    for history_done, (sym, bars, err_msg) in enumerate(
                        pool.map(_fetch_sym, syms_list), start=1
                    ):
                        if err_msg:
                            recovery_failures[sym] = err_msg
                        else:
                            session_bars_by_symbol[sym] = bars
                        self._emit_progress(
                            progress_cb,
                            "history",
                            f"history {sym}",
                            history_done,
                            len(syms_list),
                        )
                if recovery_failures:
                    failed_syms = list(recovery_failures.keys())
                    first_sym = failed_syms[0]
                    first_reason = recovery_failures[first_sym]
                    preview = ", ".join(failed_syms[:5])
                    if len(failed_syms) > 5:
                        preview += f", +{len(failed_syms) - 5} more"
                    raise LiveConfigError(
                        f"Session recovery blocked for {len(failed_syms)}/{len(syms_list)} "
                        f"symbols ({preview}): {first_reason}"
                    )
                if gen is not None and self._lifecycle_cancelled(cancel_event, gen):
                    raise LiveConfigError("cancelled by STOP")

            total = len(self._config.symbols)
            max_workers = min(8, total) if total else 1

            def _build_one(symbol: str) -> tuple[str, LiveSession, Path, int]:
                session_bars: tuple[Bar, ...] = session_bars_by_symbol.get(symbol, ())
                history = self._load_history(symbol, self._config.timeframe)
                if not history and has_local_store and not session_bars:
                    raise LiveConfigError(f"no market data for {symbol}")
                params = StrategyParameters(compiled.param_defaults)

                def _factory(compiled=compiled, params=params, record=record) -> Any:
                    logic = compiled.create_logic(params, owner_id=record.name)
                    # Composition-layer live declaration: library strategies
                    # (e.g. Pine-parity OBR) predate the SUPPORTS_LIVE
                    # convention; the operator/service asserts live-capability
                    # here. Metadata ONLY — entry/exit math untouched, same
                    # object the backtest drives through logic.on_bar.
                    with contextlib.suppress(Exception):
                        logic.SUPPORTS_LIVE = True
                    return logic

                definition = StrategyDefinition(
                    id=record.id,
                    name=record.name,
                    version=record.version,
                    kind="live",
                    params=params,
                )
                safe_sym = symbol.replace(":", "_").replace("/", "_")
                session_dir = base_dir / safe_sym
                if symbol in md_faces:
                    # DEBT: retained unwired import (see 90_brain/ai_memory.md).
                    from execution import (
                        BrokerFeedProvider,  # pyright: ignore[reportAttributeAccessIssue]
                    )

                    provider = BrokerFeedProvider(
                        md_faces[symbol],
                        self._config.timeframe,
                        session_start="09:15",
                        session_end="15:30",
                        history_face=trading_face,
                        holidays=market_holidays,
                        special_sessions=market_special_sessions,
                        excluded_dates=market_excluded_dates,
                        session_date_fn=lambda: datetime.now(_VENUE_TZ).strftime("%Y-%m-%d"),
                    )
                else:
                    provider = SqliteTailProvider(self._data_dir, self._config.timeframe)
                policy = RiskPolicy(
                    max_order_qty=None,
                    max_position_qty=None,
                    allowed_symbols=(symbol,),
                )
                is_live_venue = mode is ExecutionMode.LIVE
                adapter = self._live_venue_id if is_live_venue else ""
                gates = ModeGates()
                if mode == ExecutionMode.LIVE:
                    from execution.modes import gates_from_env

                    env_gates = gates_from_env()
                    confirmed = bool(self._confirmed_live_at) or env_gates.account_confirmed
                    from execution.broker.gates import risk_configuration_valid

                    policy_valid, _ = risk_configuration_valid(policy)
                    risk_valid = policy_valid or env_gates.risk_limits_valid
                    kill_off = (not self.is_halted()) or env_gates.kill_switch_off
                    gates = ModeGates(
                        live_trading_enabled=True,
                        broker_live_enabled=True,
                        account_confirmed=confirmed,
                        risk_limits_valid=risk_valid,
                        kill_switch_off=kill_off,
                    )
                session_account = str(
                    self._confirmed_account_id or self._broker_view().get("account_id") or ""
                )
                strat_label_live = str(
                    getattr(record, "name", None)
                    or getattr(record, "id", None)
                    or self._config.strategy_name
                    or ""
                )
                obr_candle_svc: Any = None
                if (
                    mode == ExecutionMode.LIVE
                    and "obr" in strat_label_live.lower()
                    and trading_face is not None
                    and callable(getattr(trading_face, "history", None))
                ):
                    with contextlib.suppress(Exception):
                        from data.nse_calendar import get_smart_nse_calendar
                        from execution.market_data.obr_broker_candles import (
                            ObrBrokerCandleService,
                            VerifiedPrevCloseManager,
                        )

                        smart_cal = get_smart_nse_calendar()
                        obr_candle_svc = ObrBrokerCandleService(
                            broker_name=str(self._live_venue_id or "fyers"),
                            calendar=smart_cal,
                            prev_close_manager=VerifiedPrevCloseManager(
                                broker_name=str(self._live_venue_id or "fyers"),
                                calendar=smart_cal,
                                cache_path=self._data_dir / "live" / "prev_close_cache.json",
                            ),
                        )
                session = LiveSession(
                    SessionConfig(
                        mode=mode,
                        gates=gates,
                        journal_path=str(session_dir / "journal.jsonl"),
                        memory_path=str(session_dir / "memory.json"),
                        kill_switch_path=str(session_dir / "kill.json"),
                        adapter_name=adapter,
                        session_start="09:15",
                        session_end="15:30",
                        market_holidays=market_holidays,
                        market_special_sessions=market_special_sessions,
                        shared_account_symbols=tuple(
                            s for s in self._config.symbols if s != symbol
                        ),
                        account_id=session_account,
                        product="INTRADAY",
                    ),
                    provider,
                    policy,
                    request_id=f"live-{symbol}",
                    order_gate=self._session_order_gate(),
                    checkpoint_saver=lambda cp, sym=symbol: self._save_symbol_checkpoint(sym, cp),
                    tick_size_for=self._tick_registry.tick_size,
                    tick_metadata_version=lambda: int(
                        str(self._tick_registry.status().get("version") or 0)
                    ),
                    obr_candle_service=obr_candle_svc,
                )
                with attempted_lock:
                    attempted_sessions[symbol] = session
                with contextlib.suppress(Exception):
                    session.set_fno_classification(fno_symbols)
                contract = session.register_strategy(
                    record.id, record.version, _factory, params, definition
                )
                if contract.missing:
                    raise LiveConfigError(
                        f"strategy requirements missing: {', '.join(contract.missing)}"
                    )
                stored = self._stored_checkpoint(symbol)
                recovering = False
                if stored and mode == ExecutionMode.LIVE:
                    with contextlib.suppress(Exception):
                        session.recover(stored)
                        recovering = True
                today_stamps = {b.timestamp for b in session_bars}
                today_date_str = datetime.now(_VENUE_TZ).strftime("%Y-%m-%d")
                warmup_history = tuple(
                    b
                    for b in history
                    if b.timestamp not in today_stamps
                    and not str(b.timestamp).startswith(today_date_str)
                )
                restored_window = any(
                    bool(getattr(ctx, "bars", ())) for ctx in session._contexts.values()
                )
                # A recovered window is re-warmed from the checkpoint. When
                # recovery rejected it (inconsistent/empty), prior-day warmup
                # is still required so the rebuilt engine keeps its day state.
                warmup = (
                    tuple(warmup_history[-_WARMUP_BARS:])
                    if (not recovering or not restored_window)
                    else ()
                )
                report = session.start((symbol,), self._config.timeframe, {record.id: warmup})
                if not report.ready:
                    raise LiveConfigError("; ".join(report.reasons))
                if session_bars:
                    session.catchup_session_candles(session_bars)
                    setter = getattr(provider, "set_last_emitted", None)
                    if callable(setter):
                        setter(symbol, session_bars[-1].timestamp)
                    self._record_activity(
                        self._config.strategy_name or "session",
                        symbol,
                        f"recovered {len(session_bars)} session candles from 09:15",
                        "info",
                    )
                if mode == ExecutionMode.LIVE:
                    if self.is_live_confirmed():
                        session.arm(f"operator confirmed at {self._confirmed_live_at}")
                    else:
                        session.disarm("consent revoked during session build")
                return symbol, session, session_dir, len(session.journal.entries)

            from concurrent.futures import ThreadPoolExecutor, as_completed

            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                futures = {pool.submit(_build_one, sym): sym for sym in self._config.symbols}
                first_exc: BaseException | None = None
                for done_count, future in enumerate(as_completed(futures), start=1):
                    if gen is not None and self._lifecycle_cancelled(cancel_event, gen):
                        if first_exc is None:
                            first_exc = LiveConfigError("cancelled by STOP")
                        continue
                    try:
                        sym, session, session_dir, cursor = future.result()
                    except BaseException as exc:  # noqa: BLE001 - drain every symbol before failing
                        if first_exc is None:
                            first_exc = exc
                        continue
                    sessions[sym] = session
                    self._session_dirs[sym] = session_dir
                    self._journal_cursors[sym] = cursor
                    self._last_signal[sym] = "no signal yet"
                    self._strategy_version = record.version
                    self._emit_progress(
                        progress_cb, "sessions", f"building session {sym}", done_count, total
                    )
                if first_exc is not None:
                    raise first_exc
        except Exception as exc:
            with attempted_lock:
                capture_map = dict(attempted_sessions)
                capture_map.update(sessions)
            if capture_map:
                recon, pos_list, ord_list, _attn, _prot, _f, _r, _u, _w, _l = (
                    self._collect_session_recon_and_state(capture_map, error=str(exc))
                )
                self._last_reconciliation = recon
                self._last_reconciled_positions = pos_list
                self._last_reconciled_orders = ord_list
                self._persist_session_checkpoints(capture_map)
            for session in capture_map.values():
                with contextlib.suppress(Exception):
                    session.stop()
            raise
        with self._state_lock:
            self._sessions = sessions
        recon, pos_list, ord_list, _attn, _prot, _f, _r, _u, _w, _l = (
            self._collect_session_recon_and_state(sessions)
        )
        self._last_reconciliation = recon
        self._last_reconciled_positions = pos_list
        self._last_reconciled_orders = ord_list
        self._blocked_start_reason = ""
        # Fast-drain: the market-data fanout now pumps the upstream face
        # continuously while sessions also poll on their own cadence. This
        # is the MARKET_QUEUE_OVERFLOW fix — bursts during long per-tick
        # stalls (22 reconciles, session build) can no longer drop ticks
        # from the venue-side deques.
        for fanout in self._market_fanouts:
            with contextlib.suppress(Exception):
                self._attach_market_ring(fanout)
                fanout.set_activity_callback(self._timer.wake)
                fanout.start_background_pump(interval_s=0.1)

    def _probe_live_venue(self, venue_id: str) -> dict[str, Any]:
        """START-time venue truth: connect + health + account, read-only.

        Raises LiveConfigError with the exact reason on any failure. One
        per-symbol subscription over the venue's shared market-data face is
        returned when the venue serves MARKET_DATA, else {} (local SQLite
        tail applies). The probe
        opens a read-only venue connection (login/session validation) but
        places no orders and changes no trading state.
        """
        from broker.registry import default_registry
        from broker.vocab import Domain

        try:
            record = default_registry().get(venue_id)
        except Exception:
            raise LiveConfigError(f"live venue {venue_id!r} not registered") from None
        try:
            face = record.plugin.face(Domain.TRADING)
        except Exception:
            raise LiveConfigError(f"venue {venue_id!r} has no trading face") from None
        try:
            from execution import BrokerAdapter  # pyright: ignore[reportAttributeAccessIssue]

            if not isinstance(face, BrokerAdapter):
                raise LiveConfigError(f"venue {venue_id!r} does not satisfy the order interface")
        except LiveConfigError:
            raise
        except ImportError:
            pass
        try:
            connect_fn = getattr(face, "connect", None)
            health_fn = getattr(face, "health", None)
            if not callable(connect_fn) or not callable(health_fn):
                raise LiveConfigError(f"venue {venue_id!r} face is not connectable")
            connect_fn()
            status = health_fn()
        except LiveConfigError:
            raise
        except Exception as exc:
            raise LiveConfigError(
                f"broker connection failed: {redact(str(exc)) or type(exc).__name__}"
            ) from None
        if isinstance(status, (tuple, list)) and len(status) >= 2:
            healthy, reason = bool(status[0]), str(status[1])
        else:
            raise LiveConfigError("broker health unreadable")
        if not healthy:
            raise LiveConfigError(f"broker not connected: {redact(reason)}")
        # A REST-healthy broker is not enough for LIVE: the order socket must
        # be proven usable NOW. The adapter performs one bounded wait and owns
        # its SDK reconnect; this layer never retries or cold-starts twice.
        ws_verifier = getattr(face, "verify_order_stream", None)
        if inspect.ismethod(ws_verifier):
            try:
                ws_status = ws_verifier(timeout_s=_LIVE_ORDER_STREAM_VERIFY_TIMEOUT_S)
            except Exception as exc:  # noqa: BLE001 - converted to an exact blocker
                raise LiveConfigError(
                    f"order stream not verified: {redact(str(exc)) or type(exc).__name__}"
                ) from None
            if not isinstance(ws_status, (tuple, list)) or len(ws_status) < 2:
                raise LiveConfigError("order stream not verified: health unreadable")
            if not bool(ws_status[0]):
                raise LiveConfigError(f"order stream not verified: {redact(str(ws_status[1]))}")
        try:
            account_fn = getattr(face, "account", None)
            funds_fn = getattr(face, "funds", None)
            account = account_fn() if callable(account_fn) else {}
            funds = funds_fn() if callable(funds_fn) else {}
        except Exception as exc:
            raise LiveConfigError(
                f"account not ready: {redact(str(exc)) or type(exc).__name__}"
            ) from None
        if not isinstance(account, dict):
            raise LiveConfigError("account not ready: unreadable venue response")
        self._account_state = {
            "ready": True,
            "reason": f"{account.get('account_id', venue_id)} ready",
            "account_id": str(account.get("account_id", "")),
            "funds": dict(funds) if isinstance(funds, dict) else {},
        }
        # Instrument metadata BEFORE the sessions exist: re-read the local
        # verified tick master (atomic snapshot swap, no network). A missing
        # master leaves the registry invalid and every new entry is blocked
        # with an exact reason instead of assuming 0.01.
        with contextlib.suppress(Exception):
            apply_to_registry(self._tick_registry, self._data_dir)
            self._journal_tick_readiness()
        # Event-driven execution: order-WS events wake the single execution
        # owner immediately (fills, rejections, partial fills). The 100ms
        # timer stays only as maintenance/fallback.
        with contextlib.suppress(Exception):
            from broker.providers.fyers.live_activation import _shared_adapter

            setter = getattr(_shared_adapter, "set_order_event_callback", None)
            if callable(setter):
                setter(self._timer.wake)
        md_faces: dict[str, Any] = {}
        faces: dict[str, Any] = {}
        try:
            # Ask once per symbol, then group by object identity. A static
            # venue returns the same face every time (one multiplexed socket);
            # a factory venue returns distinct faces, which must be preserved.
            for symbol in self._config.symbols:
                faces[symbol] = record.plugin.face(Domain.MARKET_DATA)
        except Exception:
            # The face may be venue-owned (StaticPlugin); this layer must
            # never destroy it just because a later lookup failed. A
            # factory-created, never-used object is collectable.
            faces = {}
        # A StaticPlugin-style venue returns one shared market-data face for
        # every symbol. Wrapping that face per symbol gives each candle
        # provider an independent cursor instead of letting the first poll
        # steal every other symbol's quotes. A factory venue that truly
        # returns distinct faces is left untouched.
        groups: dict[int, tuple[Any, list[str]]] = {}
        for symbol, face in faces.items():
            key = id(face)
            existing = groups.get(key)
            if existing is None:
                groups[key] = (face, [symbol])
            else:
                existing[1].append(symbol)
        for face, grouped_symbols in groups.values():
            # Always wrap, even for a single symbol: the face belongs to the
            # venue registration and must survive this run's teardown. A
            # provider closing a direct face would make the next START fail
            # with a permanently closed StaticPlugin adapter.
            tick_source = getattr(face, "set_tick_size_source", None)
            if callable(tick_source):
                # Single-writer market state carries the exchange tick size
                # (metadata only; never a network call here).
                tick_source(self._tick_registry.tick_size)
            fanout = MarketDataFanout(face)
            self._market_fanouts.append(fanout)
            specs = [(symbol, (symbol,)) for symbol in grouped_symbols]
            batch = fanout.subscriptions_batch(specs)
            # Start draining immediately: subscriptions happen during the
            # 22-symbol session build, long before the later backstop pump.
            # Idempotent, so the existing start after build stays harmless.
            self._attach_market_ring(fanout)
            fanout.set_activity_callback(self._timer.wake)
            fanout.start_background_pump(interval_s=0.1)
            md_faces.update(batch)
        return md_faces

    def _teardown_sessions(self) -> None:
        """Stop every session ONCE, disarm-first, then release feeds.

        The dict is swapped out under the state lock so a concurrent
        tick()/snapshot() never iterates a mutating map. Each session's
        stop() disarms first (session.stop guarantees it), then disconnects
        the shared adapter — idempotent after the first, so 22 sessions
        cost one real disconnect, not 22. Fan-out close is local socket
        teardown (bounded, never a network call) and runs outside the
        lock; slow cleanup stays on the worker thread.
        """
        with self._state_lock:
            old, self._sessions = self._sessions, {}
        for session in old.values():
            with contextlib.suppress(Exception):
                session.stop()
        # The fan-out does not own the venue face (StaticPlugin reuses it):
        # teardown releases this run's symbols and disconnects the shared
        # transport. The last session.stop() usually triggers it already;
        # close() is idempotent and also covers probe failures where no
        # session was ever constructed.
        with self._state_lock:
            fanouts = list(self._market_fanouts)
            self._market_fanouts = []
        for fanout in fanouts:
            with contextlib.suppress(Exception):
                fanout.close(disconnect_upstream=False)
        # Feed observations belong to the sessions just stopped: keeping the
        # old marks/kind would let a dead run keep quoting (and a stopped
        # service still report a live provider in eligibility diagnostics).
        self._clear_marks()
        self._feed_kind = "none"

    def _load_history(self, symbol: str, timeframe: str) -> tuple[Bar, ...]:
        try:
            return tuple(self._repository.get_candles_timeframe(symbol, timeframe, None))
        except Exception:
            return ()

    # ── activity / marks / chart (UI derivation, never invented) ────────

    def _drain_activity(self) -> None:
        """Fold new journal entries once (cursor-based, no full scans).

        Journals are append-only, so the ``SIGNAL_GENERATED`` bookkeeping
        rides the same new-entry slice instead of rescanning all entries
        every tick.
        """
        with self._state_lock:
            current = list(self._sessions.items())
        for symbol, session in current:
            entries = session.journal.entries
            cursor = self._journal_cursors.get(symbol, 0)
            new = entries[cursor:]
            for entry in new:
                self._append_activity(symbol, entry)
                if entry.kind == "SIGNAL_GENERATED":
                    self._signals_generated += 1
                    payload = entry.payload or {}
                    self._last_signal[symbol] = (
                        f"{payload.get('signal_id', 'signal')} @ {entry.timestamp}"
                    )
                    side_str = str(payload.get("side") or "").upper()
                    if side_str:
                        self._last_signal_side[symbol] = side_str
                elif entry.kind in (
                    "RISK_DENIED",
                    "ORDER_REJECTED",
                    "ORDER_BLOCKED",
                    "ORDER_BLOCKED_UNARMED",
                    "ORDER_BLOCKED_UNHEALTHY",
                ):
                    self._signals_blocked += 1
            self._journal_cursors[symbol] = len(entries)

    def _append_activity(self, symbol: str, entry: Any) -> None:
        kind = str(getattr(entry, "kind", ""))
        payload = getattr(entry, "payload", {}) or {}
        status = "info"
        if kind in (
            "RISK_DENIED",
            "ORDER_REJECTED",
            "STRATEGY_ERROR",
            "NOT_LIVE_READY",
            "SL_FAILED",
            "SL_SKIPPED",
            "SL_UNKNOWN",
            "SL_CANCEL_UNCONFIRMED",
            "UNPROTECTED_LIVE_POSITION",
            "RECONCILE_ERROR",
        ) or (kind == "RECONCILED" and payload.get("matched") is False):
            status = "error"
        elif kind in ("ORDER_FILL", "LIVE_READY", "RECONCILED", "SL_SAFE", "SL_WORKING"):
            status = "ok"
        self._activity.append(
            {
                "timestamp": str(getattr(entry, "timestamp", "")),
                "strategy": str(payload.get("strategy_id", self._config.strategy_name)),
                "symbol": str(payload.get("symbol", symbol)),
                "event": self._describe_entry(kind, payload),
                "status": status,
                "category": _category_for_kind(kind),
            }
        )

    @staticmethod
    def _describe_entry(kind: str, payload: dict[str, Any]) -> str:
        # Every string here is built from the journal entry's OWN payload, and
        # the wording is an explicit operational verb so the stream reads as a
        # sequence of things that happened rather than lowercase debug prose.
        # No value is ever filled in when the entry did not carry it.
        def _qty(value: Any) -> str:
            try:
                return f"{float(value):g}"
            except (TypeError, ValueError):
                return str(value) if value not in (None, "") else "—"

        if kind == "SIGNAL_GENERATED":
            return f"SELL SIGNAL GENERATED · {payload.get('signal_id', '')}".strip(" ·")
        if kind == "ORDER_SUBMITTED":
            return f"ORDER SUBMITTED · {payload.get('client_order_id', '')}".strip(" ·")
        if kind == "ORDER_ACKNOWLEDGED":
            return f"ORDER ACKNOWLEDGED BY BROKER · {payload.get('client_order_id', '')}".strip(
                " ·"
            )
        if kind == "ORDER_FILL":
            return f"FILLED · {_qty(payload.get('fill_qty', ''))} @ {payload.get('fill_price', '')}"
        if kind == "ORDER_REJECTED":
            order_id = payload.get("client_order_id", "")
            reason = payload.get("reason", "")
            return f"REJECTED · {order_id}: {reason}".strip(" ·:")
        if kind == "RISK_DENIED":
            return f"RISK BLOCKED · {payload.get('reasons', '')}".strip(" ·")
        if kind == "RISK_VALIDATED":
            planned = payload.get("planned_risk")
            return f"RISK VALIDATED · Qty {_qty(payload.get('quantity', ''))}" + (
                f" · Planned Risk ₹{planned}" if planned not in (None, "") else ""
            )
        if kind == "ORDER_BLOCKED_UNARMED":
            return "ORDER NOT SENT · live not armed"
        if kind == "STALE_DATA":
            return f"STALE DATA · seq {payload.get('seq', '')}"
        if kind == "STRATEGY_ERROR":
            return f"STRATEGY ERROR · {payload.get('reason', '')}".strip(" ·")
        if kind == "LIVE_READY":
            return "LIVE READY"
        if kind == "SL_WORKING":
            stop_px = payload.get("stop_price", "")
            sl_id = payload.get("sl_order_id", "")
            return f"STOP LOSS ACTIVE @ {stop_px} · {sl_id}".strip(" ·")
        if kind == "SL_ARMING":
            stop_px = payload.get("stop_price", "")
            sl_qty = _qty(payload.get("qty", ""))
            return f"STOP LOSS SUBMITTING @ {stop_px} · qty {sl_qty}".strip(" ·")
        if kind == "SL_FAILED":
            return f"STOP LOSS FAILED · {payload.get('reason', '')}".strip(" ·")
        if kind == "SL_SKIPPED":
            return f"STOP LOSS SKIPPED · {payload.get('reason', '')}".strip(" ·")
        if kind == "SL_UNKNOWN":
            return f"STOP LOSS UNCONFIRMED · {payload.get('reason', '')}".strip(" ·")
        if kind == "SL_CANCEL_UNCONFIRMED":
            return f"STOP LOSS CANCEL UNCONFIRMED · {payload.get('reason', '')}".strip(" ·")
        if kind == "UNPROTECTED_LIVE_POSITION":
            return (
                f"UNPROTECTED LIVE POSITION · {payload.get('symbol', '')}"
                f" qty {_qty(payload.get('quantity', ''))} · {payload.get('reason', '')}"
            ).strip(" ·")
        if kind == "SL_SAFE":
            return "STOP LOSS CLOSED CLEANLY"
        if kind == "RECONCILE_ERROR":
            return f"RECONCILE ERROR · {payload.get('reason', '')}".strip(" ·")
        if kind == "RECONCILED":
            if payload.get("matched") is False:
                return f"RECONCILIATION MISMATCH · {payload.get('mismatches', '')}".strip(" ·")
            return "RECONCILED"
        return kind.replace("_", " ")

    def _record_activity(
        self, strategy: str, symbol: str, event: str, status: str, category: str = ""
    ) -> None:
        self._activity.append(
            {
                "timestamp": _utcnow_iso(),
                "strategy": strategy,
                "symbol": symbol,
                "event": event,
                "status": status,
                "category": category or _category_for_event(event),
            }
        )

    @staticmethod
    def _mark_keys(symbol: str) -> tuple[str, ...]:
        """Every alias a mark is stored under (bare, NSE:, -EQ forms)."""
        clean = _clean_symbol(symbol)
        clean_bare = clean[:-3] if clean.endswith("-EQ") else clean
        return (
            symbol,
            clean,
            clean_bare,
            f"NSE:{clean}",
            f"NSE:{clean_bare}",
            f"NSE:{clean_bare}-EQ",
            f"{clean_bare}-EQ",
        )

    def _clear_marks(self) -> None:
        """Forget every price mark: a mark dies with the feed that produced it.

        Marks are per-run observations, never durable state. Keeping them past
        a STOP made the last tick of a previous session render as a live price
        with ``stale=False`` — a stopped engine quoting a market it no longer
        listens to.
        """
        self._marks.clear()
        self._mark_times.clear()
        self._mark_sources.clear()
        self._mark_epochs.clear()
        self._mark_seen_ticks.clear()
        self._prev_closes.clear()

    def _resolve_mark(
        self, symbol: str, clean: str, clean_bare: str
    ) -> tuple[float | None, str, float | None, str]:
        """Latest mark for one symbol: (price, tick stamp, receipt age, source).

        ``source`` is ``"live"`` only for venue-backed observations or an
        explicit :meth:`set_live_price` push; a price copied from a local
        candle tail is ``"local"`` and can never be labelled live.
        """
        keys = (
            symbol,
            clean,
            clean_bare,
            f"NSE:{clean}",
            f"NSE:{clean_bare}",
            f"NSE:{clean_bare}-EQ",
        )
        price = next((self._marks.get(k) for k in keys if self._marks.get(k)), None)
        if price is None:
            return None, "", None, ""
        stamp = next((self._mark_times.get(k) for k in keys if self._mark_times.get(k)), "")
        source = next((self._mark_sources.get(k) for k in keys if self._mark_sources.get(k)), "")
        epoch = next((self._mark_epochs.get(k) for k in keys if self._mark_epochs.get(k)), None)
        age = max(0.0, time.monotonic() - epoch) if epoch else None
        return float(price), str(stamp or ""), age, str(source or "")

    def _resolve_prev_close(self, symbol: str, clean: str, clean_bare: str) -> float | None:
        """Authoritative previous trading day close for one symbol."""
        keys = (
            symbol,
            clean,
            clean_bare,
            f"NSE:{clean}",
            f"NSE:{clean_bare}",
            f"NSE:{clean_bare}-EQ",
        )
        return next((self._prev_closes.get(k) for k in keys if self._prev_closes.get(k)), None)

    def set_live_price(
        self,
        symbol: str,
        price: float,
        timestamp: str | None = None,
        prev_close: float | None = None,
    ) -> None:
        """Record an explicit live market price push (never a stored candle)."""
        try:
            px = float(price)
            if px > 0 and math.isfinite(px):
                ts = str(timestamp or _utcnow_iso())
                epoch = time.monotonic()
                for key in self._mark_keys(symbol):
                    self._marks[key] = px
                    self._mark_times[key] = ts
                    self._mark_sources[key] = "live"
                    self._mark_epochs[key] = epoch
            if prev_close is not None:
                pc = float(prev_close)
                if pc > 0 and math.isfinite(pc):
                    for key in self._mark_keys(symbol):
                        self._prev_closes[key] = pc
        except (TypeError, ValueError):
            pass

    def _refresh_mark(self, symbol: str) -> None:
        """Update the mark from the session's own provider (zero extra reads).

        Providers track the latest close they produced; a DB read here
        would duplicate that work every tick on the UI thread. Only a
        provider that also reports VENUE tick stamps (the broker-backed feed)
        produces a live mark, and its receipt epoch advances only when a new
        tick stamp appears — polling the same last price again is not
        freshness.
        """
        session = self._sessions.get(symbol)
        if session is None:
            return
        provider = getattr(session, "_provider", None)
        clean = _clean_symbol(symbol)
        clean_bare = clean[:-3] if clean.endswith("-EQ") else clean

        last_time = getattr(provider, "last_tick_time", None)
        tick_stamp = ""
        if isinstance(last_time, dict):
            raw_stamp = (
                last_time.get(symbol)
                or last_time.get(clean)
                or last_time.get(clean_bare)
                or last_time.get(f"NSE:{clean}")
                or last_time.get(f"NSE:{clean_bare}")
                or last_time.get(f"NSE:{clean_bare}-EQ")
            )
            if raw_stamp:
                tick_stamp = str(raw_stamp)

        source = "live" if tick_stamp else "local"
        epoch = 0.0
        if source == "live":
            seen = self._mark_seen_ticks.get(symbol)
            if seen != tick_stamp:
                self._mark_seen_ticks[symbol] = tick_stamp
                epoch = time.monotonic()
            else:
                epoch = self._mark_epochs.get(symbol) or time.monotonic()

        last_close = getattr(provider, "last_close", None)
        if isinstance(last_close, dict):
            price = (
                last_close.get(symbol)
                or last_close.get(clean)
                or last_close.get(clean_bare)
                or last_close.get(f"NSE:{clean}")
                or last_close.get(f"NSE:{clean_bare}")
                or last_close.get(f"NSE:{clean_bare}-EQ")
            )
            try:
                price_value = float(price) if price is not None else 0.0
            except (TypeError, ValueError):
                price_value = 0.0
            if price_value > 0:
                for key in self._mark_keys(symbol):
                    self._marks[key] = price_value
                    self._mark_sources[key] = source
                    self._mark_epochs[key] = epoch

        prev_closes = getattr(provider, "prev_close", None)
        if isinstance(prev_closes, dict):
            pc = (
                prev_closes.get(symbol)
                or prev_closes.get(clean)
                or prev_closes.get(clean_bare)
                or prev_closes.get(f"NSE:{clean}")
                or prev_closes.get(f"NSE:{clean_bare}")
                or prev_closes.get(f"NSE:{clean_bare}-EQ")
            )
            try:
                pc_val = float(pc) if pc is not None else 0.0
            except (TypeError, ValueError):
                pc_val = 0.0
            if pc_val > 0 and math.isfinite(pc_val):
                for key in self._mark_keys(symbol):
                    self._prev_closes[key] = pc_val

        if tick_stamp:
            for key in self._mark_keys(symbol):
                self._mark_times[key] = tick_stamp
        elif source == "local":
            # A local tail has no venue tick stamp; any previously copied
            # stamp must not survive as if this close were a venue tick.
            for key in self._mark_keys(symbol):
                self._mark_times.pop(key, None)

    def _track_open_since(self) -> None:
        for symbol, session in self._sessions.items():
            try:
                flat = session.ledger.position(symbol).flat
            except Exception:
                continue
            if flat:
                self._open_since.pop(symbol, None)
            elif symbol not in self._open_since:
                self._open_since[symbol] = _utcnow_iso()

    def _chart_bars(self) -> tuple[Bar, ...] | None:
        """Chart backdrop for the LIVE tab, cached on (symbol, timeframe).

        The UI calls snapshot() every second; the backdrop only changes
        when the setup changes or a new candle lands — both bump the cache
        key (setup) or refresh marks separately. Chart history itself is
        not the strategy input (sessions consume provider events), so a
        per-second reload here was pure waste.
        """
        if not self._config.symbols or not self._config.timeframe:
            return None
        try:
            _, last_stamp = self._repository.date_range(self._config.symbols[0])
        except Exception:
            last_stamp = ""
        key = (self._config.symbols[0], self._config.timeframe, last_stamp)
        if key == self._chart_cache_key and self._chart_cache is not None:
            return self._chart_cache
        try:
            self._chart_cache = tuple(
                self._repository.get_candles_timeframe(
                    self._config.symbols[0], self._config.timeframe, 500
                )
            )
            self._chart_cache_key = key
        except Exception:
            return None
        return self._chart_cache

    def _universe_quotes(self, symbols: tuple[str, ...]) -> list[dict[str, Any]]:
        """Per-symbol LTP facts for the strategy universe (watchlist source).

        One entry per listed symbol, in listed order: ``ltp``/``change_pct``
        from the market store tail (``None`` = no quote, never 0.0) and a
        ``status`` the UI renders verbatim — AVAILABLE (quote present),
        NO MARKET DATA (store file exists but no readable quote) or NOT
        FOUND (no store file at all). A dead reader degrades to NOT FOUND
        rows, never to invented prices.
        """
        listed = [str(s) for s in symbols]
        if not listed:
            return []
        reader = self._quotes_reader
        if reader is None:
            try:
                from app.services.market_data_service import MarketDataService

                reader = MarketDataService(self._data_dir)
            except Exception:
                reader = None
            self._quotes_reader = reader
        try:
            store = {str(s).upper() for s in self._repository.list_symbols()}
        except Exception:
            store = set()
        quotes: dict[str, Any] = {}
        if reader is not None:
            try:
                bare = [_clean_symbol(s) for s in listed]
                rows = reader.get_quotes(bare)
                quotes = dict(zip(bare, rows, strict=False))
            except Exception:
                quotes = {}
                with contextlib.suppress(Exception):
                    reader.refresh()
        from broker.providers.fyers.live_market_data import is_nse_market_open

        running = self._status == "RUNNING"
        broker_name = self.broker_name()
        is_conn = False
        if self._broker_manager is not None and hasattr(self._broker_manager, "is_connected"):
            with contextlib.suppress(Exception):
                is_conn = bool(self._broker_manager.is_connected(broker_name))
        market_open = is_nse_market_open()

        out: list[dict[str, Any]] = []
        for symbol in listed:
            clean = _clean_symbol(symbol)
            clean_bare = clean[:-3] if clean.endswith("-EQ") else clean
            row = quotes.get(clean) or quotes.get(clean_bare)
            price = getattr(row, "price", None) if row is not None else None
            change = getattr(row, "change_pct", None) if row is not None else None
            prev_close = getattr(row, "prev_close", None) if row is not None else None

            # Resolve the latest mark from the active session provider. A mark
            # is a live quote ONLY when a venue tick produced it AND that tick
            # is recent; a stored candle close (or a mark left over from an
            # older run) is never promoted to a live price.
            if symbol in self._sessions:
                with contextlib.suppress(Exception):
                    self._refresh_mark(symbol)

            mark_price, mark_stamp, mark_age_s, mark_source = self._resolve_mark(
                symbol, clean, clean_bare
            )
            is_live = bool(
                mark_price is not None
                and mark_price > 0
                and mark_source == "live"
                and mark_age_s is not None
                and mark_age_s <= _LIVE_MARK_MAX_AGE_S
            )

            # Prioritize live feed prev_close, then quote cache/store prev_close, then reader lookup
            live_pc = self._resolve_prev_close(symbol, clean, clean_bare)
            if live_pc is not None and live_pc > 0:
                prev_close = live_pc
            elif prev_close is None and reader is not None:
                with contextlib.suppress(Exception):
                    prev_close = reader.get_previous_close(clean)

            if mark_price is not None and mark_price > 0:
                price = round(float(mark_price), 2)

            if price is not None and price > 0 and prev_close is not None and prev_close > 0:
                change = round(100.0 * (price - prev_close) / prev_close, 2)
            elif prev_close is None or prev_close <= 0:
                change = None

            # Position facts
            pos_side = "FLAT"
            pos_qty = 0
            session = self._sessions.get(symbol)
            if session is not None:
                try:
                    pos = session.ledger.position(symbol)
                    if not pos.flat:
                        pos_qty = abs(pos.quantity)
                        side = "LONG" if pos.quantity > 0 else "SHORT"
                        pos_side = f"{side} ({pos_qty})"
                except Exception:
                    pass

            ref_high = None
            ref_low = None
            break_low = None
            entry_price = None
            stop_price = None
            risk_per_share = None
            qty = None
            planned_risk = None
            risk_util = None
            signal = "--"
            meta_gate = "NOT_READY"
            entry_block_reason = ""

            if session is not None:
                contexts = getattr(session, "_contexts", {})
                for ctx in contexts.values():
                    logic = getattr(ctx, "logic", None)
                    eng = getattr(logic, "engine", None)
                    if eng is not None:
                        now_ist = datetime.now(_VENUE_TZ)
                        today_ist = now_ist.date()

                        # READ-ONLY SNAPSHOT INVARIANT: never mutate strategy
                        # state here. The previous `reset_for_new_day(today)`
                        # call pre-seeded `prev_date_key` before the day's
                        # first candle, so `process_bar` treated that candle
                        # as "not a new day", skipped C1 capture, and forced
                        # `metaLabelPass=False` for the whole session. Day
                        # rollover belongs exclusively to `process_bar`.
                        ref_high, ref_low = _visible_reference_levels(eng, today_ist)
                        if ref_high is not None and ref_low is not None:
                            if getattr(eng, "ccSellSet", False):
                                break_low = getattr(eng, "ccSellLow", None)
                            if getattr(eng, "entryPrice", None):
                                entry_price = getattr(eng, "entryPrice", None)
                            if getattr(eng, "slPrice", None):
                                stop_price = getattr(eng, "slPrice", None)
                            # Armed but not filled: show the planned levels the
                            # SLM will use (same entry formula, stop = REF high)
                            # so risk appears on the break-candle close. A live
                            # position is never mixed with planned prices.
                            if entry_price is None and stop_price is None and pos_qty == 0:
                                entry_price, stop_price = _planned_short_levels(eng, ref_high)
                            # MetaGate readiness (v5.3.0): NOT_READY until the
                            # C4 bar is computed with a real prevDayClose;
                            # then PASS/FAIL is sticky for the day.
                            if (
                                getattr(eng, "prevDayClose", None) is None
                                or int(getattr(eng, "candleCount", 0) or 0) < 3
                            ):
                                meta_gate = "NOT_READY"
                            elif getattr(eng, "metaLabelPass", False):
                                meta_gate = "READY_PASS"
                            else:
                                meta_gate = "READY_FAIL"

            source_stamp = str(getattr(row, "as_of", "") or "") if row is not None else ""
            price_age_s: float | None = None
            if mark_price is not None and mark_price > 0:
                raw_time = mark_stamp or source_stamp
                if ("T" in raw_time or " " in raw_time) and len(raw_time) >= 19:
                    last_update = raw_time[11:19]
                else:
                    last_update = raw_time
                # Round to whole seconds so an idle snapshot taken moments later
                # does not churn its hash on sub-second age drift.
                price_age_s = round(mark_age_s) if mark_age_s is not None else None
                if is_live:
                    price_source = "live_feed"
                    stale = False
                else:
                    price_source = "live_feed_stale" if mark_source == "live" else "candle_store"
                    stale = True
            elif price is not None:
                raw_time = source_stamp
                if ("T" in raw_time or " " in raw_time) and len(raw_time) >= 19:
                    last_update = raw_time[11:19]
                else:
                    last_update = raw_time
                price_age_s = None
                price_source = "candle_store"
                stale = True
            else:
                last_update = ""
                price_source = "none"
                stale = True

            signal_present = self._last_signal.get(symbol, "") not in ("", "no signal yet")

            if price is not None:
                status = "AVAILABLE"
                if pos_qty > 0 and session is not None:
                    try:
                        entry_price = round(float(session.ledger.position(symbol).avg_price), 2)
                    except Exception:
                        entry_price = None
                if signal_present:
                    watchlist_status = "SIGNAL"
                    signal = self._last_signal_side.get(symbol) or "SELL"
                elif pos_qty > 0:
                    watchlist_status = "IN POSITION"
                elif running and is_conn and market_open:
                    if stale:
                        status = "STALE" if price_source == "live_feed_stale" else "NO TICKS"
                        watchlist_status = status
                    else:
                        watchlist_status = "WAITING"
                else:
                    watchlist_status = "WAITING"
            elif clean and clean in store:
                status = "NO MARKET DATA"
                watchlist_status = "NO DATA"
            else:
                status = "NOT FOUND"
                watchlist_status = "NO DATA"

            # Size ONLY from real levels, through the one existing engine. With
            # a known entry and a known stop the same CapitalRiskEngine that
            # gates real orders produces the numbers; without them it is not
            # called at all, so no figure is ever invented here.
            if (
                entry_price is not None
                and stop_price is not None
                and entry_price > 0
                and self._risk_capital is not None
            ):
                qty, risk_per_share, planned_risk, risk_util = self._risk_engine.compute_qty(
                    entry_price, stop_price
                )

            sym_pnl = None
            sym_order = None
            if session is not None:
                try:
                    pos = session.ledger.position(symbol)
                    if not pos.flat:
                        px = price or pos.avg_price
                        sym_pnl = round(float(pos.unrealized(px) + pos.realized_pnl), 2)
                except Exception:
                    pass
                try:
                    # Watchlist status belongs to the CURRENT IST session only.
                    # Prior-session terminal orders stay in Order History but
                    # must not label today's watchlist row as REJECTED.
                    latest_ord = _current_session_order(session.engine, symbol, _ist_session_date())
                    if latest_ord is not None:
                        st = str(getattr(latest_ord, "state", "")).upper()
                        if "REJECT" in st or "DENIED" in st:
                            sym_order = "REJECTED"
                            watchlist_status = "REJECTED"
                        elif "FILL" in st or "COMPLETE" in st:
                            sym_order = "FILLED"
                        elif "CANCEL" in st or "EXPIRED" in st:
                            sym_order = "CANCELLED"
                        elif st in ("OPEN", "PENDING", "WORKING", "SUBMITTED", "ACCEPTED"):
                            sym_order = "WORKING"
                            if watchlist_status not in ("IN POSITION", "SIGNAL"):
                                watchlist_status = "WORKING"
                        else:
                            sym_order = st
                    else:
                        snap_orders = session.engine.open_orders()
                        session_today = _ist_session_date()
                        for o in snap_orders:
                            if (
                                getattr(o, "symbol", "") == symbol
                                and str(getattr(o, "session_date", "") or "") == session_today
                            ):
                                sym_order = str(getattr(o, "state", "WORKING"))
                                break
                except Exception:
                    pass
                # v5.3.0 entry-state projection (display only; execution
                # truth stays in the session): pending broker SL-M, filled,
                # cancelled, blocked-with-reason, or conditions passed.
                try:
                    _today = _ist_session_date()
                    _slm_pending = any(
                        getattr(o, "symbol", "") == symbol
                        and str(getattr(o, "order_type", "")).upper() == "STOP_MARKET"
                        and str(getattr(o, "side", "")).upper() == "SELL"
                        and (getattr(o, "session_date", "") or _today) == _today
                        for o in session.engine.open_orders()
                    )
                except Exception:
                    _slm_pending = False
                _prot = getattr(session, "_stop_protection", {}).get(symbol) or {}
                if pos_qty > 0:
                    if str(_prot.get("state") or "").upper() in (
                        "SENT",
                        "ACKNOWLEDGED",
                        "WORKING",
                        "UNKNOWN",
                    ):
                        sym_order = "SL ACTIVE"
                elif _slm_pending:
                    watchlist_status = "SELL SL-M PENDING"
                    sym_order = "WORKING"
                else:
                    _block = (getattr(session, "_last_entry_block", {}) or {}).get(symbol, "")
                    if not _block and getattr(session, "_rebuild_pending", False):
                        _block = str(getattr(session, "_entry_block_reason", "") or "")
                    if _block:
                        watchlist_status = "ENTRY BLOCKED"
                        entry_block_reason = str(_block)
                    elif sym_order == "CANCELLED":
                        watchlist_status = "ORDER CANCELLED"
                    elif sym_order == "FILLED":
                        watchlist_status = "ORDER FILLED"
                    elif meta_gate == "READY_PASS" and break_low is not None:
                        watchlist_status = "CONDITIONS PASSED"
                stop_levels = getattr(session, "_stop_levels", {})
                if symbol in stop_levels:
                    stop_price = round(float(stop_levels[symbol]), 2)

            out.append(
                {
                    "symbol": symbol,
                    "clean_symbol": clean,
                    "ltp": price,
                    "prev_close": prev_close,
                    "change_pct": change,
                    "status": status,
                    "watchlist_status": watchlist_status,
                    "price_source": price_source,
                    "stale": stale,
                    "price_age_s": price_age_s,
                    "ref_high": ref_high,
                    "ref_low": ref_low,
                    "break_low": break_low,
                    "entry_price": entry_price,
                    "stop_price": stop_price,
                    "risk_per_share": risk_per_share,
                    "qty": qty,
                    "planned_risk": planned_risk,
                    "risk_util": risk_util,
                    "position": pos_side,
                    "signal": signal,
                    "order": sym_order,
                    "meta_gate": meta_gate,
                    "entry_block_reason": entry_block_reason,
                    "pnl": sym_pnl,
                    "last_update": last_update,
                }
            )
        return out

    def _live_available_funds(self, view: dict[str, Any] | None) -> float | None:
        """REAL broker available capital for LIVE sizing (never a default).

        Priority: a RUNNING session's reported funds, else the connected
        SYSTEM broker's funds. Returns ``None`` when no usable reading
        exists — callers block instead of substituting capital.
        """
        account = self._account_state if isinstance(self._account_state, dict) else {}
        running = self._status == "RUNNING" and bool(account.get("ready"))
        if running:
            raw = account.get("funds")
            if isinstance(raw, dict):
                for key in (
                    "available",
                    "available_margin",
                    "available_balance",
                    "equityAmount",
                    "net",
                ):
                    val = _as_float(raw.get(key))
                    if val is not None and val >= 0.0:
                        return val
        if view is not None and view.get("connected"):
            venue_funds = view.get("funds")
            if isinstance(venue_funds, dict):
                for key in (
                    "available",
                    "available_margin",
                    "available_balance",
                    "equityAmount",
                    "net",
                ):
                    val = _as_float(venue_funds.get(key))
                    if val is not None and val >= 0.0:
                        return val
        return None

    def _refresh_risk_capital(self, view: dict[str, Any] | None) -> None:
        """Resolve the sizing capital for the current mode (every snapshot).

        LIVE feeds broker available capital into the risk engine; PAPER
        feeds the simulated basis. Anything else leaves the engine at zero
        with status NOT READY, so no quantity is ever sized from a stale
        or hardcoded number.
        """
        now = time.time()
        capital: BrokerCapital | None = None
        if self._config.mode == "LIVE":
            available = self._live_available_funds(view)
            if available is not None:
                capital = BrokerCapital(available=available, fetched_epoch=now, source="broker")
        elif self._config.mode == "BACKTEST":
            paper = _as_float(self._config.capital)
            if paper is not None and paper > 0:
                capital = BrokerCapital(available=paper, fetched_epoch=now, source="paper")
        self._risk_capital = capital
        if capital is not None:
            self._risk_engine.raw_capital = capital.available or 0.0
            self._risk_engine.leverage = LEVERAGE_MULTIPLIER
            self._risk_engine.per_trade_risk_pct = PER_TRADE_RISK_PCT
            if capital.available and capital.available > 0.0:
                self._risk_status = READY
                self._risk_reason = READY
            else:
                self._risk_status = "NOT READY"
                self._risk_reason = "insufficient broker capital (zero funds reported)"
        else:
            self._risk_engine.raw_capital = 0.0
            self._risk_status = "NOT READY"
            self._risk_reason = (
                BROKER_CAPITAL_UNAVAILABLE if self._config.mode == "LIVE" else "CAPITAL_UNAVAILABLE"
            )

    def _capital_block(
        self, view: dict[str, Any] | None = None, now_time: str = ""
    ) -> dict[str, Any]:
        """Capital facts for the Broker Capital panel and Account & Risk card (venue truth only).

        Priority: a RUNNING session's reported funds, else the connected
        SYSTEM broker's funds (works idle — the reference card shows money
        while STOPPED), else the configured paper basis, always
        source-labelled. Leverage and per-trade risk have no canonical
        in-repo source on this path, so they are NOT invented here — the
        UI says NOT REPORTED.
        """
        funds: dict[str, Any] = {}
        account = self._account_state if isinstance(self._account_state, dict) else {}
        raw_funds = account.get("funds")
        if isinstance(raw_funds, dict):
            funds = raw_funds
        running = self._status == "RUNNING" and bool(account.get("ready"))
        is_live_conn = bool(
            view is not None
            and (
                view.get("connected")
                or view.get("status") in ("CONNECTED", "DEGRADED", "LIVE_READY")
            )
        )
        if not running and is_live_conn and view is not None:
            venue_funds = view.get("funds")
            if isinstance(venue_funds, dict) and any(
                venue_funds.get(k) is not None
                for k in ("available", "available_margin", "used", "used_margin", "total", "equity")
            ):
                avail_val = venue_funds.get("available")
                if avail_val is None:
                    avail_val = venue_funds.get("available_margin")
                used_val = venue_funds.get("used")
                if used_val is None:
                    used_val = venue_funds.get("used_margin")
                eq_val = venue_funds.get("total")
                if eq_val is None:
                    eq_val = venue_funds.get("equity")
                funds = {
                    "available": avail_val,
                    "used": used_val,
                    "equity": eq_val,
                }
        has_venue_numbers = running or (is_live_conn and bool(funds))

        # Venue capital metadata for the dedicated Broker Capital panel
        broker_name = ""
        last_updated = ""
        if view is not None and view.get("id"):
            broker_name = str(view.get("display") or view.get("id")).upper()
            last_updated = str(view.get("last_sync") or "")

        if "T" in last_updated:
            time_part = last_updated.split("T")[1][:8]
            last_updated = time_part
        if not last_updated and has_venue_numbers and now_time:
            last_updated = now_time

        label = "Available margin"
        if view is None or not view.get("id") or not view.get("configured"):
            capital_status = "NOT CONFIGURED"
        elif view.get("status") in ("LOGIN_REQUIRED", "SESSION_EXPIRED"):
            capital_status = "LOGIN REQUIRED"
        elif view.get("status") in ("CONNECTED", "LIVE_READY", "DEGRADED") or view.get("connected"):
            if _as_float(funds.get("available")) is not None:
                capital_status = "CONNECTED"
            else:
                capital_status = "UNAVAILABLE"
        elif view.get("status") == "ERROR":
            capital_status = "ERROR"
        else:
            capital_status = "DISCONNECTED"

        return {
            "source": "broker" if has_venue_numbers and funds else "configured",
            "broker_name": broker_name,
            "broker_capital": (
                _as_float(
                    funds.get("equity")
                    if funds.get("equity") is not None
                    else (
                        funds.get("available")
                        if funds.get("available") is not None
                        else funds.get("total")
                    )
                )
                if has_venue_numbers
                else None
            ),
            "available_margin": (
                _as_float(
                    funds.get("available")
                    if funds.get("available") is not None
                    else (
                        funds.get("equity")
                        if funds.get("equity") is not None
                        else funds.get("total")
                    )
                )
                if has_venue_numbers
                else None
            ),
            "used_margin": _as_float(funds.get("used")) if has_venue_numbers else None,
            "configured_capital": _as_float(self._config.capital),
            "currency": "INR",
            "status": capital_status,
            "label": label,
            "last_updated": last_updated,
        }

    def _readiness_gates(
        self, snap: dict[str, Any], view: dict[str, Any], quotes: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Nine static readiness rows, idle included (never an empty panel).

        Every row reuses the same checks as START validation — the checklist
        and the blockers can never disagree. A row is READY only on a
        positive fact; anything else names its reason.
        """
        gates: list[dict[str, Any]] = []
        display = str(view.get("display") or view.get("id") or "")
        if view.get("connected"):
            account = f" (ACC: {view['account_id']})" if view.get("account_id") else ""
            gates.append(
                {
                    "name": "Broker Connected",
                    "status": "READY",
                    "reason": f"{display} connected{account}",
                }
            )
        elif view.get("id"):
            gates.append(
                {
                    "name": "Broker Connected",
                    "status": "NOT READY",
                    "reason": view.get("reason")
                    or f"{display} not authenticated — open SYSTEM → BROKERS",
                }
            )
        else:
            gates.append(
                {
                    "name": "Broker Connected",
                    "status": "NOT READY",
                    "reason": "no live broker selected (configure in SYSTEM → BROKERS)",
                }
            )
        if view.get("configured"):
            gates.append(
                {
                    "name": "Credentials Valid",
                    "status": "READY",
                    "reason": "credentials stored",
                }
            )
        else:
            gates.append(
                {
                    "name": "Credentials Valid",
                    "status": "NOT READY",
                    "reason": "broker not configured",
                }
            )
        if self.is_account_confirmed():
            acc = view.get("account_id") or self._confirmed_account_id or "verified"
            gates.append(
                {
                    "name": "Account Confirmed",
                    "status": "READY",
                    "reason": f"account {acc} confirmed",
                }
            )
        elif view.get("account_id"):
            gates.append(
                {
                    "name": "Account Confirmed",
                    "status": "NOT READY",
                    "reason": (
                        f"account {view['account_id']} unconfirmed "
                        "(broker disconnected or health check failed)"
                    ),
                }
            )
        else:
            gates.append(
                {
                    "name": "Account Confirmed",
                    "status": "NOT READY",
                    "reason": "no account reported by the venue",
                }
            )
        if not quotes:
            gates.append(
                {
                    "name": "Market Data Streaming",
                    "status": "NOT READY",
                    "reason": "no symbols in universe",
                }
            )
        else:
            available = sum(1 for q in quotes if q.get("status") == "AVAILABLE")
            missing = sum(1 for q in quotes if q.get("status") == "NOT FOUND")
            nodata = len(quotes) - available - missing
            # These counts are LOCAL CANDLE-STORE coverage (a `<SYMBOL>.db`
            # tail read), NOT venue WebSocket delivery. Say so, and report the
            # live feed separately, so "1 available" can never be mistaken for
            # one streaming symbol.
            store_reason = (
                f"candle store {available}/{len(quotes)}"
                + (f", {missing} not found" if missing else "")
                + (f", {nodata} without data" if nodata else "")
            )
            live_feed = str(snap.get("feed", "none") or "none")
            live_available = sum(1 for q in quotes if q.get("price_source") == "live_feed")
            if live_feed == "live":
                feed_label = (
                    f"venue feed connected, live ticks {live_available}/{len(quotes)}"
                    if live_available
                    else "venue feed connected (no tick stamp observed)"
                )
            else:
                feed_label = {"local": "local tail only"}.get(live_feed, "no live feed")
            session_word = str(snap.get("session_status") or self._status or "STOPPED")
            if session_word != "RUNNING":
                # The commonest honest reason for "no live feed": nothing is
                # running, so nothing is subscribed. Say it in the row instead
                # of leaving the operator to infer it from another card.
                feed_label = f"{feed_label} (session {session_word})"
            reason = f"{store_reason}; {feed_label}"
            if self._config.mode == "LIVE":
                from broker.providers.fyers.live_market_data import is_nse_market_open

                market_open = is_nse_market_open()
                is_running = session_word == "RUNNING"
                unhealthy_transport = any(
                    not d.get("transport", {}).get("healthy", True)
                    for d in (snap.get("market_data") or {}).get("delivery", [])
                )
                md_check = str((view.get("checks") or {}).get("market_data", ""))
                if unhealthy_transport or md_check.startswith("FAILED"):
                    # An explicit transport failure is the most actionable
                    # reason; it outranks coverage counts.
                    fail_reason = (
                        md_check
                        if md_check.startswith("FAILED")
                        else next(
                            (
                                d.get("transport", {}).get("reason", "")
                                for d in (snap.get("market_data") or {}).get("delivery", [])
                                if not d.get("transport", {}).get("healthy", True)
                            ),
                            "feed degraded",
                        )
                    )
                    gates.append(
                        {
                            "name": "Market Data Streaming",
                            "status": "NOT READY",
                            "reason": f"{store_reason}; {fail_reason}",
                        }
                    )
                elif live_feed == "live" and not missing and not nodata and live_available > 0:
                    # Active verified live feed streaming fresh ticks
                    gates.append(
                        {
                            "name": "Market Data Streaming",
                            "status": "READY",
                            "reason": reason,
                        }
                    )
                elif live_feed == "live" and market_open:
                    # Socket connected, market open, but symbol marks are missing or not
                    # live ticks. Closed-market + live socket falls through to
                    # the pipeline-ready branch below: with no session there
                    # can be no fresh tick stamp, and the engine must stay
                    # startable into WAITING_FOR_MARKET.
                    gates.append(
                        {
                            "name": "Market Data Streaming",
                            "status": "NOT READY",
                            "reason": reason,
                        }
                    )
                elif not market_open:
                    # Outside market hours: pipeline is READY if store and broker are ready
                    if not missing and not nodata and view.get("connected"):
                        pipe_status = "active" if is_running else "ready"
                        gates.append(
                            {
                                "name": "Market Data Streaming",
                                "status": "READY",
                                "reason": (
                                    f"{reason}; pipeline {pipe_status} "
                                    "(market closed, awaiting 09:15 IST open)"
                                ),
                            }
                        )
                    elif missing or nodata:
                        gates.append(
                            {
                                "name": "Market Data Streaming",
                                "status": "NOT READY",
                                "reason": f"{store_reason}; symbols missing historical store data",
                            }
                        )
                    else:
                        gates.append(
                            {
                                "name": "Market Data Streaming",
                                "status": "NOT READY",
                                "reason": (
                                    f"{store_reason}; no live feed "
                                    f"(market closed, session {session_word})"
                                ),
                            }
                        )
                elif not is_running:
                    # Pre-start readiness during regular market hours
                    if missing or nodata:
                        gates.append(
                            {
                                "name": "Market Data Streaming",
                                "status": "NOT READY",
                                "reason": f"{store_reason}; symbols missing historical store data",
                            }
                        )
                    elif not view.get("connected"):
                        gates.append(
                            {
                                "name": "Market Data Streaming",
                                "status": "NOT READY",
                                "reason": (
                                    f"{store_reason}; no live feed "
                                    "(broker not connected for streaming)"
                                ),
                            }
                        )
                    else:
                        gates.append(
                            {
                                "name": "Market Data Streaming",
                                "status": "READY",
                                "reason": (
                                    f"{store_reason}; feed ready to stream "
                                    f"(market open, session {session_word})"
                                ),
                            }
                        )
                else:
                    gates.append(
                        {
                            "name": "Market Data Streaming",
                            "status": "NOT READY",
                            "reason": reason,
                        }
                    )
            elif not missing and not nodata:
                gates.append(
                    {
                        "name": "Market Data Streaming",
                        "status": "READY",
                        "reason": reason,
                    }
                )
            else:
                gates.append(
                    {
                        "name": "Market Data Streaming",
                        "status": "NOT READY",
                        "reason": reason,
                    }
                )
        strategy_state = snap.get("strategy") or {}
        strat_name = str(strategy_state.get("id", "") or "")
        strat_ok, strat_reason = self._strategy_gate_check(strat_name)
        gates.append(
            {
                "name": "Strategy Ready",
                "status": "READY" if strat_ok else "NOT READY",
                "reason": strat_reason,
            }
        )
        risk_section = snap.get("risk") or {}
        risk_status = str(risk_section.get("status", ""))
        risk_policy = risk_section.get("policy") or {}
        risk_config_valid = risk_section.get("configuration_valid")
        risk_config_reasons = tuple(
            str(reason) for reason in (risk_section.get("configuration_reasons") or ())
        )
        if risk_config_valid is False:
            if "max_position_qty" in risk_policy and "max_order_qty" in risk_policy:
                facts = (
                    f"max_position_qty={_risk_limit_text(risk_policy.get('max_position_qty'))}, "
                    f"max_order_qty={_risk_limit_text(risk_policy.get('max_order_qty'))}"
                )
            else:
                facts = "policy limits unavailable"
            detail = "; ".join(risk_config_reasons) or "risk policy configuration invalid"
            gates.append(
                {
                    "name": "Risk Engine Ready",
                    "status": "BLOCKED",
                    "reason": f"risk policy invalid — {facts}: {detail}",
                }
            )
        elif risk_status == "READY":
            if risk_policy:
                caps = (
                    f"max_order_qty {_risk_limit_text(risk_policy.get('max_order_qty'))}, "
                    f"max_position_qty {_risk_limit_text(risk_policy.get('max_position_qty'))}"
                )
            else:
                caps = "uncapped shares"
            gates.append(
                {
                    "name": "Risk Engine Ready",
                    "status": "READY",
                    "reason": (
                        f"dynamic {self._risk_engine.per_trade_risk_pct * 100:.2f}% "
                        f"risk/trade ({caps})"
                    ),
                }
            )
        else:
            gates.append(
                {
                    "name": "Risk Engine Ready",
                    "status": "BLOCKED" if risk_status == "HALTED" else "NOT READY",
                    "reason": f"risk engine {risk_status or 'unknown'}",
                }
            )
        recon = snap.get("reconciliation") or {}
        recon_status = str(recon.get("status", "") or "")
        if recon_status in ("CLEAN", "SYNCED"):
            gates.append(
                {
                    "name": "Reconciliation Synced",
                    "status": "READY",
                    "reason": (
                        f"positions: {recon.get('positions', 0)} | orders: {recon.get('orders', 0)}"
                    ),
                }
            )
        elif recon_status in ("MISMATCH", "BLOCKED"):
            gates.append(
                {
                    "name": "Reconciliation Synced",
                    "status": "BLOCKED",
                    "reason": f"venue mismatch: {recon.get('mismatches', '')}",
                }
            )
        else:
            gates.append(
                {
                    "name": "Reconciliation Synced",
                    "status": "NOT CONFIGURED",
                    "reason": "no session to reconcile",
                }
            )
        gates.append(
            {
                "name": f"Environment ({self._config.mode})",
                "status": "READY",
                "reason": f"{self._config.mode} mode selected",
            }
        )
        if self._config.mode != "LIVE":
            gates.append(
                {
                    "name": "Arming",
                    "status": "NOT READY",
                    "reason": "arming applies to LIVE only",
                }
            )
        elif self._status == "RUNNING":
            gates.append(
                {
                    "name": "Arming",
                    "status": "READY",
                    "reason": "sessions armed and running",
                }
            )
        elif self.is_live_confirmed():
            gates.append(
                {
                    "name": "Arming",
                    "status": "READY",
                    "reason": "operator consent confirmed",
                }
            )
        else:
            gates.append(
                {
                    "name": "Arming",
                    "status": "NOT READY",
                    "reason": "disarmed — confirm in START dialog to authorize",
                }
            )
        return gates

    def _strategy_gate_check(self, name: str) -> tuple[bool, str]:
        """Strategy registry truth for the checklist row (no invention)."""
        if not name:
            return False, "no strategy selected"
        record = self._resolve_strategy_record(name)
        if record is None:
            available = list(self.available_strategies())
            avail_str = (
                f" (available: {', '.join(available)})" if available else " (none registered)"
            )
            return False, f"strategy not found: {name}{avail_str}"
        try:
            self._compiled(record)
        except Exception as exc:
            return False, f"strategy not ready: {exc}"
        timeframe = ""
        try:
            from strategy.registry import get_strategy_registry

            reg = get_strategy_registry(self._strategy_dir)
            if reg.contains(name):
                timeframe = str(getattr(reg.get(name), "timeframe", "") or "")
        except Exception:
            pass
        if not timeframe:
            timeframe = self._config.timeframe or ""
        if timeframe:
            return True, f"{record.name} ready — {timeframe}"
        return True, f"{record.name} ready"

    def _setup_timeframes(self) -> tuple[str, ...]:
        if not self._config.symbols:
            return ()
        return self.available_timeframes(self._config.symbols[0])

    @staticmethod
    def _history_time(item: dict[str, Any]) -> str:
        history = item.get("history", ())
        if history:
            timestamp = str(history[-1][1]) if len(history[-1]) > 1 else ""
            # Orders restored from older checkpoints have the engine's 1970
            # placeholder. Show the persisted session date instead of a fake
            # epoch; current orders carry a real ISO timestamp.
            if timestamp.startswith("1970-01-01"):
                return str(item.get("session_date", "") or "")
            return timestamp
        return str(item.get("session_date", "") or "")

    @staticmethod
    def _ist_stamp(raw: str) -> tuple[str, str] | None:
        """Convert a genuine ISO history timestamp to (IST date, IST time)."""
        text = str(raw or "")
        if not text or text.startswith("1970-01-01"):
            return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)  # noqa: UP017 - pyright targets 3.10 syntax
        ist = parsed.astimezone(_VENUE_TZ)
        return ist.strftime("%Y-%m-%d"), ist.strftime("%H:%M:%S")

    @classmethod
    def _order_facts(cls, item: dict[str, Any]) -> dict[str, Any]:
        """Authoritative, display-ready order times from recorded history.

        The first genuine transition is the recorded order time; the last is
        the latest update. Missing timestamps stay missing so the UI can say
        "Not available" instead of inventing one.
        """
        timeline: list[dict[str, str]] = []
        genuine: list[tuple[str, str, str]] = []  # (IST date, IST time, state)
        history = item.get("history", ())
        if isinstance(history, (list, tuple)):
            for entry in history:
                stage = str(entry[0]) if len(entry) > 0 else ""
                raw = str(entry[1]) if len(entry) > 1 else ""
                if not stage:
                    continue
                stamp = cls._ist_stamp(raw)
                if stamp is not None:
                    genuine.append((stamp[0], stamp[1], stage))
                timeline.append(
                    {
                        "state": stage,
                        "time": stamp[1] if stamp is not None else "Not available",
                    }
                )
        session_date = str(item.get("session_date", "") or "")
        if not session_date and genuine:
            session_date = genuine[0][0]
        return {
            "session_date": session_date,
            "time": genuine[0][1] if genuine else "",
            "updated_at": genuine[-1][1] if genuine else "",
            "timeline": timeline,
        }

    # ── persistence (config always; checkpoints per symbol) ─────────────

    @staticmethod
    def _strict_positive(value: Any, default: float) -> float:
        """Positive finite number or the default (corrupt values never mask)."""
        try:
            number = float(value)
        except (TypeError, ValueError):
            return default
        if number != number or number in (float("inf"), float("-inf")) or number <= 0:
            return default
        return number

    def _restore_config(self) -> None:
        data = self._store.load()
        # Activity history survives restarts (bounded): the stream opens
        # with the real session log instead of an empty page.
        stored = data.get("activity", [])
        if isinstance(stored, list):
            for entry in stored[-100:]:
                if not isinstance(entry, dict) or not entry.get("event"):
                    continue
                self._activity.append(
                    {
                        "timestamp": str(entry.get("timestamp", "")),
                        "strategy": str(entry.get("strategy", "")),
                        "symbol": str(entry.get("symbol", "")),
                        "event": str(entry.get("event", "")),
                        "status": str(entry.get("status", "info")),
                        "category": str(entry.get("category", ""))
                        or _category_for_event(str(entry.get("event", ""))),
                    }
                )
        config = data.get("config", {})
        if isinstance(config, dict) and config:
            try:
                quantity = self._strict_positive(config.get("quantity", 1.0), 1.0)
                capital = self._strict_positive(config.get("capital", 1_000_000.0), 1_000_000.0)
                self._config = LiveTradeConfig(
                    strategy_name=str(config.get("strategy_name", "")),
                    symbols=tuple(config.get("symbols", ())),
                    timeframe=str(config.get("timeframe", "")),
                    mode=str(config.get("mode", "BACKTEST")),
                    quantity=quantity,
                    capital=capital,
                )
            except (TypeError, ValueError):
                self._config = LiveTradeConfig()
        else:
            self._config = LiveTradeConfig()
        if self._config.mode not in ("BACKTEST", "LIVE"):
            self._config.mode = "BACKTEST"
        if isinstance(config, dict):
            self._eligibility_enforcement = bool(config.get("eligibility_enabled", False))
            self._account_confirmed = bool(config.get("account_confirmed", False))
            self._confirmed_account_id = str(config.get("confirmed_account_id", "") or "")

        # Phase 1 strategy-first flow: no pre-selected strategy, ever. The
        # saved per-strategy universe is the only symbol authority — a legacy
        # global symbol list restored from an old session file is dropped
        # (one-time migration to empty state, never to a fallback), and the
        # registry declaration no longer fills symbols in.
        try:
            from strategy.registry import get_strategy_registry

            reg = get_strategy_registry()
            if self._config.strategy_name and reg.contains(self._config.strategy_name):
                defn = reg.get(self._config.strategy_name)
                if not self._config.timeframe and defn.timeframe:
                    self._config.timeframe = defn.timeframe
        except Exception:
            pass
        if self._config.strategy_name:
            saved_symbols = self._universes.symbols_for(self._config.strategy_name)
            if saved_symbols:
                restored_matching = tuple(s for s in self._config.symbols if s in saved_symbols)
                self._config.symbols = restored_matching or saved_symbols
            elif self._config.symbols:
                try:
                    saved = self._universes.save(self._config.strategy_name, self._config.symbols)
                    self._config.symbols = saved.symbols
                except Exception:
                    pass
            else:
                self._config.symbols = ()
        else:
            self._config.symbols = ()

        # Restored config NEVER auto-starts (real-money safety + paper hygiene).
        timing = data.get("session_timing")
        store_dirty = False
        saved_status = ""
        if isinstance(timing, dict):
            self._started_at = str(timing.get("started_at", ""))
            self._stopped_at = str(timing.get("stopped_at", ""))
            self._elapsed_seconds = int(timing.get("elapsed_seconds", 0) or 0)
            self._signals_generated = int(timing.get("signals_generated", 0) or 0)
            saved_status = str(timing.get("status", "")).upper()
            if saved_status == "HALTED":
                self._status = "HALTED"
                self._status_reason = "operator halt"
            else:
                self._status = "STOPPED"
            if saved_status in ("RUNNING", "STARTING"):
                # Observed state is corrected to STOPPED on restore. The
                # operator's desired state is persisted separately below, so
                # this correction never erases the interrupted-run fact.
                timing["status"] = "STOPPED"
                timing["start_epoch"] = None
                if not self._stopped_at:
                    tz_ist = timezone(timedelta(hours=5, minutes=30))
                    self._stopped_at = datetime.fromtimestamp(time.time(), tz=tz_ist).isoformat(
                        timespec="seconds"
                    )
                timing["stopped_at"] = self._stopped_at
                store_dirty = True
        else:
            self._status = "STOPPED"

        # Historical failure memory survives restore even though the live
        # status above is normalized to STOPPED/HALTED: old ERROR (what
        # happened last time) stays distinguishable from current state.
        self._last_error_reason = str(data.get("last_error_reason") or "")
        self._last_error_at = str(data.get("last_error_at") or "")

        # Desired state is the durable operator intent. Legacy files have no
        # desired_state: a persisted RUNNING/STARTING status is read as an
        # interrupted run, never as a clean STOP.
        desired = data.get("desired_state")
        desired_status = ""
        desired_armed = False
        if isinstance(desired, dict):
            desired_status = str(desired.get("status", "")).upper()
            desired_armed = bool(desired.get("armed", False))
        if desired_status not in ("RUNNING", "STOPPED", "HALTED"):
            desired_status = (
                "RUNNING"
                if saved_status in ("RUNNING", "STARTING")
                else ("HALTED" if saved_status == "HALTED" else "STOPPED")
            )
            desired_armed = desired_status == "RUNNING" and (
                saved_status in ("RUNNING", "STARTING")
            )
            store_dirty = True

        stored_recovery = data.get("recovery")
        stored_phase = ""
        stored_reasons: tuple[str, ...] = ()
        stored_code = ""
        stored_interrupted_at = ""
        stored_attempts = 0
        if isinstance(stored_recovery, dict):
            stored_phase = str(stored_recovery.get("phase", "")).upper()
            raw_reasons = stored_recovery.get("reasons", ())
            if isinstance(raw_reasons, (list, tuple)):
                stored_reasons = tuple(str(item) for item in raw_reasons if str(item))
            stored_code = str(stored_recovery.get("reason_code", ""))
            stored_interrupted_at = str(stored_recovery.get("interrupted_at", ""))
            try:
                stored_attempts = max(0, int(stored_recovery.get("attempts", 0) or 0))
            except (TypeError, ValueError):
                stored_attempts = 0
        # Desired RUNNING with an observed process that is not running is the
        # definition of an interrupted run. Do not require a second marker:
        # legacy files and a crash between status writes must not hide it.
        interrupted = desired_status == "RUNNING"

        self._desired_status = desired_status
        self._desired_armed = desired_armed
        if interrupted:
            # This is the core restart guarantee: observed STOPPED, desired
            # RUNNING, explicit operator authorization required. Nothing is
            # started, armed or submitted by this constructor.
            self._status = "STOPPED"
            # A persisted RECOVERING marker is a crash *inside* a resume; the
            # process is not recovering now, so ask the operator again rather
            # than claiming activity that is not happening.
            self._recovery_phase = (
                stored_phase if stored_phase in _RECOVERY_AUTH_PHASES else _RECOVERY_PHASE_AWAITING
            )
            self._recovery_reason_code = stored_code or _RECOVERY_CODE_RESTART
            self._recovery_reasons = stored_reasons or (
                "gateway restarted while the session was marked RUNNING",
                "operator authorization is required to resume LIVE execution",
                "broker reconciliation and session validation run before any order",
            )
            self._recovery_interrupted_at = stored_interrupted_at or _utcnow_iso()
            self._recovery_recovered_at = ""
            self._recovery_attempts = stored_attempts
            self._recovery_reconciliation = "PENDING"
            self._recovery_last_error = ""
            self._desired_armed = True
            self._status_reason = (
                "gateway restart interrupted a RUNNING session — explicit operator "
                "authorization required to resume"
            )
            self._activity.append(
                {
                    "timestamp": _utcnow_iso(),
                    "strategy": self._config.strategy_name,
                    "symbol": "",
                    "event": "RECOVERY REQUIRED — gateway restart while RUNNING",
                    "status": "error",
                    "category": "SYSTEM",
                }
            )
            store_dirty = True
        else:
            self._recovery_phase = _RECOVERY_PHASE_NOT_REQUIRED
            self._recovery_reason_code = ""
            self._recovery_reasons = ()
            self._recovery_interrupted_at = ""
            self._recovery_recovered_at = ""
            self._recovery_attempts = stored_attempts
            self._recovery_last_error = ""
            self._recovery_reconciliation = "NOT_RUN"

        if isinstance(timing, dict):
            timing["desired_status"] = self._desired_status
            timing["armed"] = bool(self._desired_armed)
            if str(timing.get("status", "")).upper() != self._status:
                timing["status"] = self._status
                if self._status != "HALTED":
                    timing["start_epoch"] = None
            store_dirty = True
        stored_recon = data.get("reconciliation")
        if isinstance(stored_recon, dict) and stored_recon:
            self._last_reconciliation = dict(stored_recon)
        raw_rpos = data.get("reconciled_positions")
        if isinstance(raw_rpos, list):
            self._last_reconciled_positions = [dict(p) for p in raw_rpos if isinstance(p, dict)]
        raw_rord = data.get("reconciled_orders")
        if isinstance(raw_rord, list):
            self._last_reconciled_orders = [dict(o) for o in raw_rord if isinstance(o, dict)]
        data["desired_state"] = self._desired_state_dict()
        data["recovery"] = self.recovery_status()
        if self._last_reconciliation:
            data["reconciliation"] = dict(self._last_reconciliation)
            data["reconciled_positions"] = list(self._last_reconciled_positions)
            data["reconciled_orders"] = list(self._last_reconciled_orders)
        # Never rewrite the whole session file through _persist() here: it
        # would replace the checkpoints with the (empty) in-memory sessions.
        if store_dirty:
            with contextlib.suppress(Exception):
                self._store.save(data)
        if data.get("checkpoints"):
            with contextlib.suppress(Exception):
                self.reconcile_all()

    def _persist_config(self) -> None:
        data = self._store.load()
        data["config"] = {
            "strategy_name": self._config.strategy_name,
            "symbols": list(self._config.symbols),
            "timeframe": self._config.timeframe,
            "mode": self._config.mode,
            "quantity": self._config.quantity,
            "capital": self._config.capital,
            "eligibility_enabled": self._eligibility_enforcement,
            "account_confirmed": self._account_confirmed,
            "confirmed_account_id": self._confirmed_account_id,
        }
        if (
            "session_timing" in data
            and isinstance(data["session_timing"], dict)
            and data["session_timing"].get("status") == "RUNNING"
            and self._status != "RUNNING"
        ):
            data["session_timing"]["status"] = self._status
            data["session_timing"]["start_epoch"] = None
        try:
            self._store.save(data)
        except Exception as exc:  # noqa: BLE001
            logging.getLogger(__name__).warning("live config persist failed: %s", exc)

    def _stored_checkpoint(self, symbol: str) -> dict[str, Any]:
        data = self._store.load()
        checkpoints = data.get("checkpoints", {})
        if isinstance(checkpoints, dict):
            stored = checkpoints.get(symbol, {})
            if isinstance(stored, dict):
                return stored
        return {}

    def _persist(self) -> None:
        data = self._store.load()
        data["config"] = {
            "strategy_name": self._config.strategy_name,
            "symbols": list(self._config.symbols),
            "timeframe": self._config.timeframe,
            "mode": self._config.mode,
            "quantity": self._config.quantity,
            "capital": self._config.capital,
            "eligibility_enabled": self._eligibility_enforcement,
            "account_confirmed": self._account_confirmed,
            "confirmed_account_id": self._confirmed_account_id,
        }
        checkpoints: dict[str, Any] = {}
        stored_checkpoints = data.get("checkpoints", {})
        if isinstance(stored_checkpoints, dict):
            # Never silently discard persisted order/engine state before it
            # has been reconciled. A restored-but-not-yet-started run has no
            # sessions yet; replacing the map here would erase the only
            # evidence of open orders.
            checkpoints.update(stored_checkpoints)
        for symbol, session in self._sessions.items():
            with contextlib.suppress(Exception):
                checkpoints[symbol] = session.checkpoint()
        data["checkpoints"] = checkpoints
        data["open_since"] = dict(self._open_since)
        data["activity"] = list(self._activity)[-200:]
        data["session_timing"] = {
            "status": self._status,
            "desired_status": self._desired_status,
            "armed": bool(self._desired_armed),
            "started_at": self._started_at,
            "stopped_at": self._stopped_at,
            "elapsed_seconds": self._elapsed_seconds,
            "signals_generated": self._signals_generated,
            "start_epoch": self._session_start_epoch,  # float Unix epoch or None
        }
        data["desired_state"] = self._desired_state_dict()
        data["recovery"] = self.recovery_status()
        data["status_reason"] = self._status_reason
        if (
            self._status == "ERROR"
            and self._status_reason
            and self._status_reason != self._last_error_reason
        ):
            self._last_error_reason = self._status_reason
            self._last_error_at = _utcnow_iso()
        data["last_error_reason"] = self._last_error_reason
        data["last_error_at"] = self._last_error_at
        if self._last_reconciliation:
            data["reconciliation"] = dict(self._last_reconciliation)
            data["reconciled_positions"] = list(self._last_reconciled_positions)
            data["reconciled_orders"] = list(self._last_reconciled_orders)
        try:
            self._store.save(data)
        except Exception as exc:  # noqa: BLE001
            logging.getLogger(__name__).warning("live session persist failed: %s", exc)


__all__ = [
    "LiveTradeConfig",
    "LiveConfigError",
    "LiveSessionStore",
    "LiveTradingService",
    "DEFAULT_STRATEGY_DIR",
]
