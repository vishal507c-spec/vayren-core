"""MarketStrategyRuntime — strictly read-only MARKET chart strategy execution runtime.

Drives any strategy registered in ``StrategyRegistry`` over canonical MARKET
candles without exposing broker, order, risk, or LIVE execution APIs.
Produces validated ``PlotEvent`` objects, explicit runtime statuses, and
deterministic ``MarketPlotRunRecord`` metadata.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from market import Bar
from market.native_timeframe import seconds_of
from strategy.manifest import ManifestValidationError, StrategyManifest
from strategy.models.parameters import StrategyParameters
from strategy.models.plot_event import PlotEvent, PlotValidationError
from strategy.models.signal import SignalKind
from strategy.models.state import StrategyState
from strategy.plot_bus import CompiledPlotOutput, PlotCompiler, PlotEventBus
from strategy.registry import StrategyRegistry, StrategyRegistryError, get_strategy_registry
from strategy.runtime import BarView

STRATEGY_NOT_SELECTED = "STRATEGY_NOT_SELECTED"
STRATEGY_LOADING = "STRATEGY_LOADING"
DATA_LOADING = "DATA_LOADING"
WARMING_UP = "WARMING_UP"
RUNNING = "RUNNING"
EVENTS_GENERATED = "EVENTS_GENERATED"
PLOTS_RENDERED = "PLOTS_RENDERED"
NO_EVENTS = "NO_EVENTS"
TIMEFRAME_UNSUPPORTED = "TIMEFRAME_UNSUPPORTED"
STRATEGY_ERROR = "STRATEGY_ERROR"
PLOT_ERROR = "PLOT_ERROR"

ALL_MARKET_PLOT_STATUSES: tuple[str, ...] = (
    STRATEGY_NOT_SELECTED,
    STRATEGY_LOADING,
    DATA_LOADING,
    WARMING_UP,
    RUNNING,
    EVENTS_GENERATED,
    PLOTS_RENDERED,
    NO_EVENTS,
    TIMEFRAME_UNSUPPORTED,
    STRATEGY_ERROR,
    PLOT_ERROR,
)

FORBIDDEN_MARKET_ORDER_APIS: tuple[str, ...] = (
    "place_order",
    "submit_order",
    "cancel_order",
    "modify_order",
    "send_order",
    "route_order",
    "broker",
    "execution_router",
    "place_live_order",
)

ZERO_EVENT_MESSAGE = "No plot events generated for the selected symbol/timeframe."


def _parse_bar_dt(stamp: str) -> datetime | None:
    text = str(stamp or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        pass
    try:
        return datetime.strptime(text[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def _hash_config(params: StrategyParameters) -> str:
    payload = json.dumps(dict(params), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _hash_bars(bars: Sequence[Bar], symbol: str, timeframe: str) -> str:
    h = hashlib.sha256()
    h.update(f"{symbol}|{timeframe}|{len(bars)}|".encode())
    for bar in bars:
        h.update(
            f"{bar.timestamp}|{bar.open:.6f}|{bar.high:.6f}|"
            f"{bar.low:.6f}|{bar.close:.6f}|{bar.volume};".encode()
        )
    return h.hexdigest()[:16]


def _compute_run_id(
    strategy_id: str,
    strategy_version: str,
    symbol: str,
    timeframe: str,
    config_hash: str,
    data_snapshot_version: str,
) -> str:
    raw = (
        f"{strategy_id}|{strategy_version}|{symbol}|{timeframe}|"
        f"{config_hash}|{data_snapshot_version}"
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _is_incomplete_bar(bar: Bar) -> bool:
    src = str(getattr(bar, "source", "") or "").strip().lower()
    if src in ("incomplete", "partial", "forming"):
        return True
    complete_flag = getattr(bar, "is_complete", None)
    return complete_flag is False


@dataclass(frozen=True)
class MarketPlotRunRecord:
    """Deterministic run record for a MARKET strategy plot pass (Phase 12)."""

    run_id: str
    strategy_id: str
    strategy_version: str
    symbol: str
    timeframe: str
    configuration_hash: str
    data_snapshot_version: str
    event_count: int
    rendered_event_count: int
    error_count: int
    start_time: str
    end_time: str
    status: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "strategy_id": self.strategy_id,
            "strategy_version": self.strategy_version,
            "symbol": self.symbol,
            "timeframe": self.timeframe,
            "configuration_hash": self.configuration_hash,
            "data_snapshot_version": self.data_snapshot_version,
            "event_count": self.event_count,
            "rendered_event_count": self.rendered_event_count,
            "error_count": self.error_count,
            "start_time": self.start_time,
            "end_time": self.end_time,
            "status": self.status,
        }


@dataclass
class _RuntimeSession:
    """In-memory per-strategy execution session.

    Holds the live logic instance plus the exact closed-bar prefix it has
    already consumed, so an appended candle replays only the new bar instead
    of the whole history. Truncation/reorder/param changes rebuild cleanly.
    """

    logic: Any
    sim_state: StrategyState
    closed_count: int
    prefix_hash: str
    last_bar: tuple[str, float]
    warmup: int
    validated_params: StrategyParameters


def _finite_number(value: Any) -> float | None:
    """Finite float from a real number (bools and non-numbers are absent)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    out = float(value)
    return out if math.isfinite(out) else None


def _trade_pnl(row: Any) -> float | None:
    """Point P&L of one strategy trade record (engine field names, in order)."""
    for key in ("day_points", "pnl", "net_pnl", "profit"):
        value = _finite_number(getattr(row, key, None))
        if value is not None:
            return value
    return None


def _trade_day(row: Any) -> str:
    """ISO day of one trade record (exit first: the day the result belongs to)."""
    for key in ("exit_time", "entry_time", "timestamp"):
        raw = getattr(row, key, None)
        if raw is None:
            continue
        if hasattr(raw, "date"):
            try:
                return str(raw.date().isoformat())
            except Exception:  # noqa: BLE001 - unknown timestamp type: try text
                pass
        text = str(raw).strip()
        if len(text) >= 10 and text[4] == "-" and text[7] == "-":
            return text[:10]
    return ""


def _is_no_trade(row: Any) -> bool:
    """True for a no-trade day record (negative day type / explicit NT)."""
    raw = getattr(row, "day_type", None)
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw < 0
    return str(raw or "").strip().upper() in ("NO_TRADE", "DAYTYPE_NO_TRADE", "NT")


def _trade_direction(row: Any) -> str:
    """BUY/SELL from an engine direction code (1 long, 2 short) or label."""
    raw = getattr(row, "direction", None)
    if isinstance(raw, int) and not isinstance(raw, bool):
        return {1: "BUY", 2: "SELL"}.get(raw, "")
    text = str(raw or "").strip().upper()
    if text in ("LONG", "BUY", "1"):
        return "BUY"
    if text in ("SHORT", "SELL", "2"):
        return "SELL"
    return ""


def _strategy_performance(
    logic: Any,
    name: str,
    events: Sequence[PlotEvent],
    *,
    bars: Sequence[Any] | None = None,
) -> dict[str, Any] | None:
    """Backtest performance of one read-only strategy run.

    Reuses the strategy's own authoritative trade records (never
    recalculates the strategy): point P&L, win/loss counts, profit factor,
    expectancy and losing streaks. ``bars`` are the already-loaded bars the
    strategy evaluated; their distinct trading dates give the truthful
    ``total_tested_days`` (traded, no-trade and invalidated days, including
    days the rolling engine storage has trimmed). ``None`` means no
    authoritative result.
    """
    engine = getattr(logic, "engine", None)
    rows = getattr(engine, "trades", None) if engine is not None else None
    if rows is None:
        rows = getattr(logic, "trades", None)
    if not isinstance(rows, (list, tuple)) or not rows:
        return None
    pnls: list[float] = []
    days: set[str] = set()
    no_trade_days: set[str] = set()
    no_trade_count = 0
    directions: set[str] = set()
    for row in rows:
        day = _trade_day(row)
        if day:
            days.add(day)
        if _is_no_trade(row):
            no_trade_count += 1
            if day:
                no_trade_days.add(day)
            continue
        pnl = _trade_pnl(row)
        if pnl is None:
            continue
        pnls.append(pnl)
        direction = _trade_direction(row)
        if direction:
            directions.add(direction)
    if not pnls and not no_trade_count:
        return None
    tested_days: set[str] = set()
    if bars is not None:
        for bar in bars:
            day = _trade_day(bar)
            if day:
                tested_days.add(day)
    else:
        tested_days = set(days)
    wins = sum(1 for p in pnls if p > 0)
    losses = sum(1 for p in pnls if p < 0)
    closed = wins + losses
    gross_profit = sum(p for p in pnls if p > 0)
    gross_loss = sum(p for p in pnls if p < 0)
    current_ls = 0
    for pnl in reversed(pnls):
        if pnl < 0:
            current_ls += 1
        else:
            break
    max_ls = 0
    streak = 0
    for pnl in pnls:
        streak = streak + 1 if pnl < 0 else 0
        max_ls = max(max_ls, streak)
    if not directions:
        # No closed trades: the signal semantics still name the side.
        for event in events:
            semantic = str(getattr(event, "semantic_style", "") or "").strip().lower()
            if semantic == "entry_buy":
                directions.add("BUY")
            elif semantic == "entry_sell":
                directions.add("SELL")
    direction = "BOTH" if len(directions) > 1 else next(iter(directions), "")
    return {
        "name": str(name or ""),
        "direction": direction,
        "profit": round(gross_profit, 4),
        "loss": round(gross_loss, 4),
        "wins": wins,
        "losses": losses,
        "win_pct": round(100.0 * wins / closed, 4) if closed else 0.0,
        "profit_factor": round(gross_profit / abs(gross_loss), 4) if gross_loss < 0 else None,
        "expectancy": round(sum(pnls) / len(pnls), 4) if pnls else 0.0,
        "current_losing_streak": current_ls,
        "max_losing_streak": max_ls,
        "days": len(days),
        "no_trade_days": len(no_trade_days) if no_trade_days else no_trade_count,
        "total_tested_days": len(tested_days),
        "closed_trades": closed,
        "status": "OK",
    }


@dataclass(frozen=True)
class MarketStrategyRunResult:
    """Complete read-only MARKET strategy visualization outcome."""

    status: str
    strategy_id: str
    display_name: str
    symbol: str
    timeframe: str
    manifest: StrategyManifest | None
    events: tuple[PlotEvent, ...]
    compiled: CompiledPlotOutput
    events_generated: int
    events_rendered: int
    last_event_time: str
    last_error: str
    data_status: str
    message: str
    run_record: MarketPlotRunRecord | None
    muted_signal_bars: tuple[int, ...] = ()
    chart_series: dict[str, dict[int, float]] | None = None
    # Historical backtest performance of this strategy run (the strategy's
    # own trade records over the loaded history). None = no authoritative
    # result available (the UI shows "No Backtest Data").
    performance: dict[str, Any] | None = None


class MarketStrategyRuntime:
    """Executes strategies in strictly read-only MARKET visualization mode."""

    read_only: bool = True

    def __init__(
        self,
        registry: StrategyRegistry | None = None,
        *,
        max_history: int = 128,
    ) -> None:
        self._registry = registry
        self._run_history: deque[MarketPlotRunRecord] = deque(maxlen=max(1, int(max_history)))
        self._last_result: MarketStrategyRunResult | None = None
        # Bounded session cache: key = (strategy_id, version, symbol, timeframe,
        # config_hash). Reused only for a strict appended-candle prefix match.
        self._sessions: dict[tuple[str, str, str, str, str], _RuntimeSession] = {}
        self._max_sessions = 8

    @property
    def registry(self) -> StrategyRegistry:
        if self._registry is not None:
            return self._registry
        return get_strategy_registry()

    def run_records(self) -> tuple[MarketPlotRunRecord, ...]:
        """Deterministic in-memory bounded history of MARKET visualization runs."""
        return tuple(self._run_history)

    def last_result(self) -> MarketStrategyRunResult | None:
        return self._last_result

    @staticmethod
    def _empty_compiled() -> CompiledPlotOutput:
        return CompiledPlotOutput(
            strategy_markers=[],
            strategy_rays=[],
            strategy_lines=[],
            strategy_text=[],
            plot_segments=[],
            markers=[],
            rendered_event_count=0,
            last_event_time="",
        )

    @staticmethod
    def _validate_and_filter_bars(
        bars: Sequence[Bar],
        *,
        symbol: str,
        timeframe: str,
        manifest: StrategyManifest,
        include_incomplete: bool,
    ) -> tuple[tuple[Bar, ...], str | None]:
        if not bars:
            return (), None
        tf_sec = seconds_of(timeframe)
        if tf_sec is None:
            return (), f"Unknown chart timeframe: {timeframe!r}"

        req_fields = manifest.required_data_fields
        closed: list[Bar] = []
        prev_dt: datetime | None = None
        expected_tz_aware: bool | None = None
        exp_sym_norm = str(symbol or "").strip().upper()
        exp_tf_norm = str(timeframe or "").strip().lower()

        for idx, bar in enumerate(bars):
            if not include_incomplete and _is_incomplete_bar(bar):
                continue
            for field_name in req_fields:
                if not hasattr(bar, field_name):
                    return (), f"Bar {idx} missing required field {field_name!r}"
            bar_sym = str(getattr(bar, "symbol", "") or "").strip().upper()
            if exp_sym_norm and bar_sym and bar_sym != exp_sym_norm:
                return (), f"Bar {idx} symbol {bar.symbol!r} mismatches requested {symbol!r}"
            bar_tf = str(getattr(bar, "bar_size", "") or "").strip().lower()
            bar_tf_sec = seconds_of(bar_tf) if bar_tf else None
            # Reject explicit mismatched timeframe payloads (e.g. 15m data fed into 30m strategy).
            if bar_tf and bar_tf != "1d" and bar_tf_sec is not None and bar_tf_sec != tf_sec:
                return (
                    (),
                    f"Bar timeframe {bar_tf!r} does not match strategy timeframe {exp_tf_norm!r}",
                )
            dt = _parse_bar_dt(bar.timestamp)
            if dt is None:
                return (), f"Bar {idx} has invalid timestamp {bar.timestamp!r}"
            is_aware = dt.tzinfo is not None and dt.tzinfo.utcoffset(dt) is not None
            if expected_tz_aware is None:
                expected_tz_aware = is_aware
            elif expected_tz_aware != is_aware:
                return (), f"Mixed timezone conventions at bar {idx}: {bar.timestamp!r}"
            if prev_dt is not None and dt < prev_dt:
                return (
                    (),
                    f"Out-of-order bar timestamps at index {idx}: "
                    f"{bar.timestamp!r} < {closed[-1].timestamp!r}",
                )
            prev_dt = dt
            closed.append(bar)
        return tuple(closed), None

    def _record_and_return(
        self,
        result: MarketStrategyRunResult,
        *,
        record: MarketPlotRunRecord | None = None,
    ) -> MarketStrategyRunResult:
        if record is not None:
            self._run_history.append(record)
        self._last_result = result
        return result

    def run(
        self,
        strategy_id: str | None,
        symbol: str,
        timeframe: str,
        bars: Sequence[Bar],
        *,
        param_overrides: StrategyParameters | dict[str, float] | None = None,
        visible_start: int | None = None,
        visible_end: int | None = None,
        include_incomplete: bool = False,
        bus: PlotEventBus | None = None,
        compiler: PlotCompiler | None = None,
    ) -> MarketStrategyRunResult:
        """Execute `strategy_id` read-only on `bars` and compile PlotEvents."""
        started_iso = datetime.now(UTC).isoformat()
        clean_sym = str(symbol or "").strip()
        clean_tf = str(timeframe or "").strip()
        empty_compiled = self._empty_compiled()

        if not strategy_id or not str(strategy_id).strip():
            return self._record_and_return(
                MarketStrategyRunResult(
                    status=STRATEGY_NOT_SELECTED,
                    strategy_id="",
                    display_name="",
                    symbol=clean_sym,
                    timeframe=clean_tf,
                    manifest=None,
                    events=(),
                    compiled=empty_compiled,
                    events_generated=0,
                    events_rendered=0,
                    last_event_time="",
                    last_error="",
                    data_status="READY" if bars else "EMPTY",
                    message="",
                    run_record=None,
                )
            )

        clean_strat = str(strategy_id).strip()
        reg = self.registry
        try:
            definition = reg.get(clean_strat)
            manifest = reg.get_manifest(definition.id)
        except (StrategyRegistryError, ManifestValidationError, Exception) as exc:
            err = str(exc) or exc.__class__.__name__
            return self._record_and_return(
                MarketStrategyRunResult(
                    status=STRATEGY_ERROR,
                    strategy_id=clean_strat,
                    display_name=clean_strat,
                    symbol=clean_sym,
                    timeframe=clean_tf,
                    manifest=None,
                    events=(),
                    compiled=empty_compiled,
                    events_generated=0,
                    events_rendered=0,
                    last_event_time="",
                    last_error=err,
                    data_status="READY" if bars else "EMPTY",
                    message=err,
                    run_record=None,
                )
            )

        if not manifest.market_visualization_supported or not manifest.plot_capabilities:
            err = (
                "MARKET visualization is disabled or lacks plot capabilities for "
                f"{manifest.display_name}."
            )
            return self._record_and_return(
                MarketStrategyRunResult(
                    status=PLOT_ERROR,
                    strategy_id=manifest.strategy_id,
                    display_name=manifest.display_name,
                    symbol=clean_sym,
                    timeframe=clean_tf,
                    manifest=manifest,
                    events=(),
                    compiled=empty_compiled,
                    events_generated=0,
                    events_rendered=0,
                    last_event_time="",
                    last_error=err,
                    data_status="READY" if bars else "EMPTY",
                    message=err,
                    run_record=None,
                )
            )

        if not manifest.supports_timeframe(clean_tf):
            allowed = ", ".join(manifest.supported_timeframes)
            err = (
                f"Timeframe {clean_tf or '(none)'} is unsupported for {manifest.display_name} "
                f"(supported: {allowed})."
            )
            return self._record_and_return(
                MarketStrategyRunResult(
                    status=TIMEFRAME_UNSUPPORTED,
                    strategy_id=manifest.strategy_id,
                    display_name=manifest.display_name,
                    symbol=clean_sym,
                    timeframe=clean_tf,
                    manifest=manifest,
                    events=(),
                    compiled=empty_compiled,
                    events_generated=0,
                    events_rendered=0,
                    last_event_time="",
                    last_error=err,
                    data_status="READY" if bars else "EMPTY",
                    message=err,
                    run_record=None,
                )
            )

        if not bars:
            return self._record_and_return(
                MarketStrategyRunResult(
                    status=DATA_LOADING,
                    strategy_id=manifest.strategy_id,
                    display_name=manifest.display_name,
                    symbol=clean_sym,
                    timeframe=clean_tf,
                    manifest=manifest,
                    events=(),
                    compiled=empty_compiled,
                    events_generated=0,
                    events_rendered=0,
                    last_event_time="",
                    last_error="",
                    data_status="NO_DATA",
                    message="Waiting for canonical MARKET candles.",
                    run_record=None,
                )
            )

        closed_bars, bar_err = self._validate_and_filter_bars(
            bars,
            symbol=clean_sym,
            timeframe=clean_tf,
            manifest=manifest,
            include_incomplete=include_incomplete,
        )
        if bar_err is not None:
            return self._record_and_return(
                MarketStrategyRunResult(
                    status=PLOT_ERROR,
                    strategy_id=manifest.strategy_id,
                    display_name=manifest.display_name,
                    symbol=clean_sym,
                    timeframe=clean_tf,
                    manifest=manifest,
                    events=(),
                    compiled=empty_compiled,
                    events_generated=0,
                    events_rendered=0,
                    last_event_time="",
                    last_error=bar_err,
                    data_status="INVALID",
                    message=bar_err,
                    run_record=None,
                )
            )
        if not closed_bars:
            return self._record_and_return(
                MarketStrategyRunResult(
                    status=DATA_LOADING,
                    strategy_id=manifest.strategy_id,
                    display_name=manifest.display_name,
                    symbol=clean_sym,
                    timeframe=clean_tf,
                    manifest=manifest,
                    events=(),
                    compiled=empty_compiled,
                    events_generated=0,
                    events_rendered=0,
                    last_event_time="",
                    last_error="",
                    data_status="INCOMPLETE_ONLY",
                    message="Only incomplete candles available; awaiting bar close.",
                    run_record=None,
                )
            )

        merged_values = dict(definition.params)
        if param_overrides is not None:
            try:
                merged_values.update({str(k): float(v) for k, v in dict(param_overrides).items()})
                specs = reg.param_specs(definition.kind)
                validated_params = StrategyParameters(merged_values).validated(specs)
            except Exception as exc:
                err = str(exc) or exc.__class__.__name__
                return self._record_and_return(
                    MarketStrategyRunResult(
                        status=STRATEGY_ERROR,
                        strategy_id=manifest.strategy_id,
                        display_name=manifest.display_name,
                        symbol=clean_sym,
                        timeframe=clean_tf,
                        manifest=manifest,
                        events=(),
                        compiled=empty_compiled,
                        events_generated=0,
                        events_rendered=0,
                        last_event_time="",
                        last_error=err,
                        data_status="READY",
                        message=err,
                        run_record=None,
                    )
                )
        else:
            validated_params = definition.params

        config_hash = _hash_config(validated_params)
        data_snapshot_ver = _hash_bars(closed_bars, clean_sym, clean_tf)
        run_id = _compute_run_id(
            manifest.strategy_id,
            manifest.strategy_version,
            clean_sym,
            clean_tf,
            config_hash,
            data_snapshot_ver,
        )

        # Incremental session: an appended closed candle replays only the new
        # bar. Any truncation, reorder, symbol/timeframe/param/version change
        # falls through to a clean rebuild (never duplicate history).
        session_key = (
            manifest.strategy_id,
            manifest.strategy_version,
            clean_sym.upper(),
            clean_tf.lower(),
            config_hash,
        )
        session = self._sessions.get(session_key)
        reuse = False
        start_index = 0
        if session is not None and session.closed_count <= len(closed_bars):
            prefix = closed_bars[: session.closed_count]
            prefix_ok = session.closed_count == 0 or (
                session.prefix_hash == _hash_bars(prefix, clean_sym, clean_tf)
                and session.last_bar == (prefix[-1].timestamp, float(prefix[-1].close))
            )
            if prefix_ok:
                reuse = True
                start_index = session.closed_count

        # Instantiate read-only strategy logic with explicit plot capability enabled.
        try:
            if reuse:
                assert session is not None
                logic = session.logic
                sim_state = session.sim_state
                warmup = session.warmup
            else:
                logic = reg.create_logic(
                    definition.id,
                    param_overrides=validated_params,
                    plot_enabled=True,
                )
                ctx_setter = getattr(logic, "set_plot_context", None)
                if callable(ctx_setter):
                    ctx_setter(
                        run_id=run_id,
                        strategy_id=manifest.strategy_id,
                        strategy_version=manifest.strategy_version,
                        instance_id=f"{manifest.strategy_id}:{clean_sym}:{clean_tf}",
                        symbol=clean_sym,
                        timeframe=clean_tf,
                        source="market_runtime",
                    )
                warmup = max(manifest.required_warmup_bars, max(0, int(logic.warmup() or 0)))
                sim_state = StrategyState()
                start_index = 0
        except Exception as exc:
            err = str(exc) or exc.__class__.__name__
            ended_iso = datetime.now(UTC).isoformat()
            rec = MarketPlotRunRecord(
                run_id=run_id,
                strategy_id=manifest.strategy_id,
                strategy_version=manifest.strategy_version,
                symbol=clean_sym,
                timeframe=clean_tf,
                configuration_hash=config_hash,
                data_snapshot_version=data_snapshot_ver,
                event_count=0,
                rendered_event_count=0,
                error_count=1,
                start_time=started_iso,
                end_time=ended_iso,
                status=STRATEGY_ERROR,
            )
            return self._record_and_return(
                MarketStrategyRunResult(
                    status=STRATEGY_ERROR,
                    strategy_id=manifest.strategy_id,
                    display_name=manifest.display_name,
                    symbol=clean_sym,
                    timeframe=clean_tf,
                    manifest=manifest,
                    events=(),
                    compiled=empty_compiled,
                    events_generated=0,
                    events_rendered=0,
                    last_event_time="",
                    last_error=err,
                    data_status="READY",
                    message=err,
                    run_record=rec,
                ),
                record=rec,
            )

        # Replay only unconsumed bars in strict read-only order using BarView
        # lookahead protection.
        try:
            for index in range(start_index, len(closed_bars)):
                view = BarView(
                    bars=closed_bars,
                    index=index,
                    params=validated_params,
                    state=sim_state,
                )
                signal = logic.on_bar(view)
                if signal is not None and index >= warmup:
                    if sim_state.flat:
                        side = "LONG" if signal.kind == SignalKind.BUY else "SHORT"
                        sim_state = StrategyState.open(side, float(signal.price), index)
                    elif (sim_state.side == "SHORT" and signal.kind == SignalKind.BUY) or (
                        sim_state.side == "LONG" and signal.kind == SignalKind.SELL
                    ):
                        sim_state = StrategyState()
        except Exception as exc:
            self._sessions.pop(session_key, None)
            err = str(exc) or exc.__class__.__name__
            ended_iso = datetime.now(UTC).isoformat()
            rec = MarketPlotRunRecord(
                run_id=run_id,
                strategy_id=manifest.strategy_id,
                strategy_version=manifest.strategy_version,
                symbol=clean_sym,
                timeframe=clean_tf,
                configuration_hash=config_hash,
                data_snapshot_version=data_snapshot_ver,
                event_count=0,
                rendered_event_count=0,
                error_count=1,
                start_time=started_iso,
                end_time=ended_iso,
                status=STRATEGY_ERROR,
            )
            return self._record_and_return(
                MarketStrategyRunResult(
                    status=STRATEGY_ERROR,
                    strategy_id=manifest.strategy_id,
                    display_name=manifest.display_name,
                    symbol=clean_sym,
                    timeframe=clean_tf,
                    manifest=manifest,
                    events=(),
                    compiled=empty_compiled,
                    events_generated=0,
                    events_rendered=0,
                    last_event_time="",
                    last_error=err,
                    data_status="READY",
                    message=err,
                    run_record=rec,
                ),
                record=rec,
            )

        last_closed = closed_bars[-1]
        # Reinsert so the active session is the most recently used (eviction
        # below drops the oldest key first).
        self._sessions.pop(session_key, None)
        self._sessions[session_key] = _RuntimeSession(
            logic=logic,
            sim_state=sim_state,
            closed_count=len(closed_bars),
            prefix_hash=data_snapshot_ver,
            last_bar=(last_closed.timestamp, float(last_closed.close)),
            warmup=warmup,
            validated_params=validated_params,
        )
        while len(self._sessions) > self._max_sessions:
            self._sessions.pop(next(iter(self._sessions)))

        raw_events = tuple(getattr(logic, "get_plot_events", lambda: ())() or ())
        muted_bars = tuple(getattr(logic, "get_muted_signal_bars", lambda: ())() or ())
        raw_series = getattr(logic, "get_chart_series", lambda: None)()

        # Enforce warmup exclusion for strategies with warmup > 0, without altering
        # strategies whose warmup() == 0 (like OBR C1C4).
        if warmup > 0:
            filtered_events = tuple(e for e in raw_events if e.anchor_bar >= warmup)
        else:
            filtered_events = raw_events

        bar_timestamps = tuple(b.timestamp for b in closed_bars)
        event_bus = bus if bus is not None else PlotEventBus()
        plot_compiler = compiler if compiler is not None else PlotCompiler()

        error_count = 0
        last_error = ""
        try:
            collected = event_bus.collect(
                filtered_events,
                symbol=clean_sym,
                timeframe=clean_tf,
                strategy_id=manifest.strategy_id,
                date_range=(bar_timestamps[0], bar_timestamps[-1]),
                bar_timestamps=bar_timestamps,
                strict=False,
            )
            if event_bus.errors:
                error_count = len(event_bus.errors)
                last_error = event_bus.errors[-1]
            # Validate manifest plot capability declaration on emitted kinds.
            disallowed = [e for e in collected if not manifest.supports_event_kind(e.event_kind)]
            if disallowed:
                error_count += len(disallowed)
                last_error = (
                    f"{manifest.display_name} emitted undeclared event_kind "
                    f"{disallowed[0].event_kind!r}"
                )
                collected = tuple(
                    e for e in collected if manifest.supports_event_kind(e.event_kind)
                )
            compiled = plot_compiler.compile(
                collected,
                visible_start=visible_start,
                visible_end=visible_end,
                total_bars=len(closed_bars),
            )
        except (PlotValidationError, Exception) as exc:
            err = str(exc) or exc.__class__.__name__
            ended_iso = datetime.now(UTC).isoformat()
            rec = MarketPlotRunRecord(
                run_id=run_id,
                strategy_id=manifest.strategy_id,
                strategy_version=manifest.strategy_version,
                symbol=clean_sym,
                timeframe=clean_tf,
                configuration_hash=config_hash,
                data_snapshot_version=data_snapshot_ver,
                event_count=len(filtered_events),
                rendered_event_count=0,
                error_count=1,
                start_time=started_iso,
                end_time=ended_iso,
                status=PLOT_ERROR,
            )
            return self._record_and_return(
                MarketStrategyRunResult(
                    status=PLOT_ERROR,
                    strategy_id=manifest.strategy_id,
                    display_name=manifest.display_name,
                    symbol=clean_sym,
                    timeframe=clean_tf,
                    manifest=manifest,
                    events=(),
                    compiled=empty_compiled,
                    events_generated=len(filtered_events),
                    events_rendered=0,
                    last_event_time="",
                    last_error=err,
                    data_status="READY",
                    message=err,
                    run_record=rec,
                ),
                record=rec,
            )

        ended_iso = datetime.now(UTC).isoformat()
        generated_count = len(collected)
        rendered_count = compiled.rendered_event_count
        if error_count > 0 and generated_count == 0:
            final_status = PLOT_ERROR
            message = last_error
        elif len(closed_bars) <= warmup and generated_count == 0 and warmup > 0:
            final_status = WARMING_UP
            message = f"Warming up ({len(closed_bars)}/{warmup} bars)."
        elif generated_count == 0:
            final_status = NO_EVENTS
            message = ZERO_EVENT_MESSAGE
        elif rendered_count > 0:
            final_status = PLOTS_RENDERED
            message = ""
        else:
            final_status = EVENTS_GENERATED
            message = f"{generated_count} event(s) generated outside visible bar range."

        last_event_time = compiled.last_event_time
        if not last_event_time and collected:
            ts_list = [e.timestamp for e in collected if e.timestamp]
            if ts_list:
                last_event_time = str(max(ts_list))

        data_status = f"READY ({len(closed_bars)} bars)"
        rec = MarketPlotRunRecord(
            run_id=run_id,
            strategy_id=manifest.strategy_id,
            strategy_version=manifest.strategy_version,
            symbol=clean_sym,
            timeframe=clean_tf,
            configuration_hash=config_hash,
            data_snapshot_version=data_snapshot_ver,
            event_count=generated_count,
            rendered_event_count=rendered_count,
            error_count=error_count,
            start_time=started_iso,
            end_time=ended_iso,
            status=final_status,
        )
        return self._record_and_return(
            MarketStrategyRunResult(
                status=final_status,
                strategy_id=manifest.strategy_id,
                display_name=manifest.display_name,
                symbol=clean_sym,
                timeframe=clean_tf,
                manifest=manifest,
                events=collected,
                compiled=compiled,
                events_generated=generated_count,
                events_rendered=rendered_count,
                last_event_time=last_event_time,
                last_error=last_error,
                data_status=data_status,
                message=message,
                run_record=rec,
                muted_signal_bars=muted_bars,
                chart_series=raw_series,
                performance=_strategy_performance(
                    logic, manifest.display_name, collected, bars=closed_bars
                ),
            ),
            record=rec,
        )


__all__ = [
    "ALL_MARKET_PLOT_STATUSES",
    "DATA_LOADING",
    "EVENTS_GENERATED",
    "FORBIDDEN_MARKET_ORDER_APIS",
    "MarketPlotRunRecord",
    "MarketStrategyRunResult",
    "MarketStrategyRuntime",
    "NO_EVENTS",
    "PLOTS_RENDERED",
    "PLOT_ERROR",
    "RUNNING",
    "STRATEGY_ERROR",
    "STRATEGY_LOADING",
    "STRATEGY_NOT_SELECTED",
    "TIMEFRAME_UNSUPPORTED",
    "WARMING_UP",
    "ZERO_EVENT_MESSAGE",
]
