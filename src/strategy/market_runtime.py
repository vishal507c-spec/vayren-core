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
import struct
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


_BAR_PACK = struct.Struct("<ddddd").pack


def _is_standard_iso19(stamp: str) -> bool:
    return (
        len(stamp) == 19
        and stamp[4] == "-"
        and stamp[7] == "-"
        and (stamp[10] == " " or stamp[10] == "T")
        and stamp[13] == ":"
        and stamp[16] == ":"
        and stamp[0:4].isascii()
        and stamp[0:4].isdigit()
        and stamp[5:7].isdigit()
        and stamp[8:10].isdigit()
        and stamp[11:13].isdigit()
        and stamp[14:16].isdigit()
        and stamp[17:19].isdigit()
    )


def _parse_bar_dt(stamp: str) -> datetime | None:
    if not stamp:
        return None
    text = stamp if (stamp[0] != " " and stamp[-1] != " ") else stamp.strip()
    if not text:
        return None
    if _is_standard_iso19(text):
        try:
            return datetime(
                int(text[0:4]),
                int(text[5:7]),
                int(text[8:10]),
                int(text[11:13]),
                int(text[14:16]),
                int(text[17:19]),
            )
        except ValueError:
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
    h = hashlib.blake2b(digest_size=12)
    h.update(f"{symbol}|{timeframe}|{len(bars)}|".encode())
    pack = _BAR_PACK
    h.update(
        b"".join(
            b.timestamp.encode() + pack(b.open, b.high, b.low, b.close, float(b.volume))
            for b in bars
        )
    )
    return h.hexdigest()


def _hash_bars_raw(bars: Sequence[Bar]) -> str:
    """Fast exact content hash over bars (shared with MarketStrategyService)."""
    if not bars:
        return "0"
    h = hashlib.blake2b(digest_size=16)
    h.update(f"{len(bars)}|".encode())
    pack = _BAR_PACK
    h.update(
        b"".join(
            b.timestamp.encode() + pack(b.open, b.high, b.low, b.close, float(b.volume))
            for b in bars
        )
    )
    return h.hexdigest()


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
    tested_days: set[str] | None = None
    event_versions: dict[str, int] | None = None
    collected_events: tuple[PlotEvent, ...] = ()
    event_bus: PlotEventBus | None = None
    validated_bar_ts: tuple[str, ...] = ()
    error_count: int = 0
    last_error: str = ""
    closed_bars_ref: tuple[Bar, ...] = ()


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
    tested_days_count: int | None = None,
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
    if tested_days_count is not None:
        total_tested = int(tested_days_count)
    else:
        tested_days: set[str] = set()
        if bars is not None:
            for bar in bars:
                day = _trade_day(bar)
                if day:
                    tested_days.add(day)
        else:
            tested_days = set(days)
        total_tested = len(tested_days)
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
        "total_tested_days": total_tested,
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
        std_bar_fields = frozenset(
            {"open", "high", "low", "close", "volume", "timestamp", "symbol", "bar_size"}
        )
        extra_fields = tuple(f for f in req_fields if f not in std_bar_fields)
        closed: list[Bar] = []
        prev_dt: datetime | None = None
        prev_iso19: str = ""
        expected_tz_aware: bool | None = None
        exp_sym_norm = str(symbol or "").strip().upper()
        exp_tf_norm = str(timeframe or "").strip().lower()
        tf_sec_cache: dict[str, int | None] = {exp_tf_norm: tf_sec}

        for idx, bar in enumerate(bars):
            is_bar = type(bar) is Bar
            if not include_incomplete:
                if is_bar:
                    src = bar.source
                    if src != "zerodha-sqlite" and src in ("incomplete", "partial", "forming"):
                        continue
                    if src != "zerodha-sqlite" and _is_incomplete_bar(bar):
                        continue
                elif _is_incomplete_bar(bar):
                    continue
            if not is_bar:
                for field_name in req_fields:
                    if not hasattr(bar, field_name):
                        return (), f"Bar {idx} missing required field {field_name!r}"
            elif extra_fields:
                for field_name in extra_fields:
                    if not hasattr(bar, field_name):
                        return (), f"Bar {idx} missing required field {field_name!r}"
            raw_sym = bar.symbol if is_bar else getattr(bar, "symbol", "")
            bar_sym = (
                raw_sym
                if (isinstance(raw_sym, str) and raw_sym == exp_sym_norm)
                else str(raw_sym or "").strip().upper()
            )
            if exp_sym_norm and bar_sym and bar_sym != exp_sym_norm:
                return (), f"Bar {idx} symbol {bar.symbol!r} mismatches requested {symbol!r}"
            raw_tf = bar.bar_size if is_bar else getattr(bar, "bar_size", "")
            if raw_tf != exp_tf_norm:
                bar_tf = str(raw_tf or "").strip().lower()
                if bar_tf and bar_tf != "1d" and bar_tf != exp_tf_norm:
                    if bar_tf not in tf_sec_cache:
                        tf_sec_cache[bar_tf] = seconds_of(bar_tf)
                    bar_tf_sec = tf_sec_cache[bar_tf]
                    if bar_tf_sec is not None and bar_tf_sec != tf_sec:
                        return (
                            (),
                            f"Bar timeframe {bar_tf!r} does not match strategy timeframe "
                            f"{exp_tf_norm!r}",
                        )
            ts = bar.timestamp
            if is_bar and bar.source == "zerodha-sqlite" and len(ts) == 19:
                if prev_iso19:
                    if ts < prev_iso19:
                        return (
                            (),
                            f"Out-of-order bar timestamps at index {idx}: "
                            f"{ts!r} < {closed[-1].timestamp!r}",
                        )
                    prev_iso19 = ts
                    closed.append(bar)
                    continue
                if ts[4] == "-" and ts[7] == "-" and ts[13] == ":" and ts[16] == ":":
                    expected_tz_aware = False
                    prev_iso19 = ts
                    closed.append(bar)
                    continue
            if (
                prev_iso19
                and isinstance(ts, str)
                and _is_standard_iso19(ts)
                and expected_tz_aware is False
            ):
                if ts < prev_iso19:
                    return (
                        (),
                        f"Out-of-order bar timestamps at index {idx}: "
                        f"{ts!r} < {closed[-1].timestamp!r}",
                    )
                prev_iso19 = ts
                closed.append(bar)
                continue
            dt = _parse_bar_dt(ts)
            if dt is None:
                return (), f"Bar {idx} has invalid timestamp {ts!r}"
            is_aware = dt.tzinfo is not None and dt.tzinfo.utcoffset(dt) is not None
            if expected_tz_aware is None:
                expected_tz_aware = is_aware
            elif expected_tz_aware != is_aware:
                return (), f"Mixed timezone conventions at bar {idx}: {ts!r}"
            if prev_dt is not None and dt < prev_dt:
                return (
                    (),
                    f"Out-of-order bar timestamps at index {idx}: "
                    f"{ts!r} < {closed[-1].timestamp!r}",
                )
            prev_dt = dt
            if not is_aware and isinstance(ts, str) and _is_standard_iso19(ts):
                prev_iso19 = ts
            else:
                prev_iso19 = ""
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
        compile_output: bool = True,
        precomputed_data_hash: str | None = None,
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

        # Fast incremental prefix check BEFORE validating/hashing all history.
        # When incoming bars strictly extend an already-validated session tuple,
        # validate only the newly appended tail bars instead of all 33k+ bars.
        fast_session_key: tuple[str, str, str, str, str] | None = None
        fast_session: _RuntimeSession | None = None
        fast_prefix_ok = False
        if param_overrides is None or isinstance(param_overrides, (dict, StrategyParameters)):
            try:
                _mv = dict(definition.params)
                if param_overrides is not None:
                    _mv.update({str(k): float(v) for k, v in dict(param_overrides).items()})
                    _vp = StrategyParameters(_mv).validated(reg.param_specs(definition.kind))
                else:
                    _vp = definition.params
                _ch = _hash_config(_vp)
                _sk = (
                    manifest.strategy_id,
                    manifest.strategy_version,
                    clean_sym.upper(),
                    clean_tf.lower(),
                    _ch,
                )
                _sess = self._sessions.get(_sk)
                if (
                    _sess is not None
                    and _sess.closed_count > 0
                    and _sess.closed_count <= len(bars)
                    and not include_incomplete
                    and len(_sess.closed_bars_ref) == _sess.closed_count
                    and tuple(bars[: _sess.closed_count]) == _sess.closed_bars_ref
                ):
                    fast_session_key = _sk
                    fast_session = _sess
                    fast_prefix_ok = True
            except Exception:  # noqa: BLE001 - fall back cleanly to full validation
                fast_prefix_ok = False

        if fast_prefix_ok and fast_session is not None:
            tail_bars, bar_err = self._validate_and_filter_bars(
                bars[fast_session.closed_count :],
                symbol=clean_sym,
                timeframe=clean_tf,
                manifest=manifest,
                include_incomplete=include_incomplete,
            )
            if (
                bar_err is None
                and tail_bars
                and fast_session.validated_bar_ts
                and tail_bars[0].timestamp < fast_session.validated_bar_ts[-1]
            ):
                bar_err = (
                    f"Out-of-order bar timestamps at index {fast_session.closed_count}: "
                    f"{tail_bars[0].timestamp!r} < {fast_session.validated_bar_ts[-1]!r}"
                )
            closed_bars = fast_session.closed_bars_ref + tail_bars if bar_err is None else ()
        else:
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
        # Incremental session: an appended closed candle replays only the new
        # bar. Any truncation, reorder, symbol/timeframe/param/version change
        # falls through to a clean rebuild (never duplicate history).
        # Validate against a prior session first to avoid scanning full history twice.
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
        if fast_prefix_ok and fast_session is not None and fast_session_key == session_key:
            session = fast_session
            reuse = True
            start_index = session.closed_count
        elif session is not None and session.closed_count <= len(closed_bars):
            prefix = closed_bars[: session.closed_count]
            if session.closed_count == 0 or (
                len(prefix) == len(session.closed_bars_ref) and prefix == session.closed_bars_ref
            ):
                prefix_ok = True
            else:
                prefix_ok = session.prefix_hash == _hash_bars(
                    prefix, clean_sym, clean_tf
                ) and session.last_bar == (prefix[-1].timestamp, float(prefix[-1].close))
            if prefix_ok:
                reuse = True
                start_index = session.closed_count

        if precomputed_data_hash is not None and not reuse:
            data_snapshot_ver = precomputed_data_hash
        elif reuse and start_index == len(closed_bars) and session is not None:
            data_snapshot_ver = session.prefix_hash
        elif reuse and session is not None and start_index < len(closed_bars):
            tail_hash = _hash_bars(closed_bars[start_index:], clean_sym, clean_tf)
            data_snapshot_ver = hashlib.blake2b(
                f"{session.prefix_hash}|{tail_hash}".encode(), digest_size=12
            ).hexdigest()
        else:
            data_snapshot_ver = _hash_bars(closed_bars, clean_sym, clean_tf)
        run_id = _compute_run_id(
            manifest.strategy_id,
            manifest.strategy_version,
            clean_sym,
            clean_tf,
            config_hash,
            data_snapshot_ver,
        )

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
        raw_events = tuple(getattr(logic, "get_plot_events", lambda: ())() or ())
        muted_bars = tuple(getattr(logic, "get_muted_signal_bars", lambda: ())() or ())
        raw_series = getattr(logic, "get_chart_series", lambda: None)()

        # Incremental tested-days tracking (reuses full prior set on appended bars).
        if reuse and session is not None and session.tested_days is not None:
            tested_days_set = session.tested_days
            for idx in range(start_index, len(closed_bars)):
                day = _trade_day(closed_bars[idx])
                if day:
                    tested_days_set.add(day)
        else:
            tested_days_set = set()
            for bar in closed_bars:
                day = _trade_day(bar)
                if day:
                    tested_days_set.add(day)

        # Enforce warmup exclusion for strategies with warmup > 0, without altering
        # strategies whose warmup() == 0 (like OBR C1C4).
        if warmup > 0:
            filtered_events = tuple(e for e in raw_events if e.anchor_bar >= warmup)
        else:
            filtered_events = raw_events

        plot_compiler = compiler if compiler is not None else PlotCompiler()
        can_incremental_bus = (
            reuse
            and session is not None
            and bus is None
            and session.event_bus is not None
            and session.event_versions is not None
            and len(session.validated_bar_ts) == start_index
        )
        error_count = 0
        last_error = ""
        event_bus: PlotEventBus
        bar_timestamps: tuple[str, ...]
        event_versions: dict[str, int]
        try:
            if can_incremental_bus and session is not None and session.event_bus is not None:
                prev_versions = session.event_versions or {}
                delta_events = [
                    e for e in filtered_events if prev_versions.get(e.event_id, -1) < e.version
                ]
                new_bar_ts = tuple(
                    closed_bars[i].timestamp for i in range(start_index, len(closed_bars))
                )
                bar_timestamps = session.validated_bar_ts + new_bar_ts
                event_bus = session.event_bus
                error_count = session.error_count
                last_error = session.last_error
                if delta_events:
                    disallowed = [
                        e for e in delta_events if not manifest.supports_event_kind(e.event_kind)
                    ]
                    if disallowed:
                        error_count += len(disallowed)
                        last_error = (
                            f"{manifest.display_name} emitted undeclared event_kind "
                            f"{disallowed[0].event_kind!r}"
                        )
                        delta_events = [
                            e for e in delta_events if manifest.supports_event_kind(e.event_kind)
                        ]
                    for ev in delta_events:
                        try:
                            event_bus.add(
                                ev,
                                expected_symbol=clean_sym,
                                expected_timeframe=clean_tf,
                                bar_timestamps=bar_timestamps,
                            )
                        except PlotValidationError as exc:
                            error_count += 1
                            last_error = str(exc)
                    collected = event_bus.events()
                    event_versions = dict(prev_versions)
                    for ev in delta_events:
                        event_versions[ev.event_id] = ev.version
                else:
                    collected = session.collected_events
                    event_versions = prev_versions
            else:
                bar_timestamps = tuple(b.timestamp for b in closed_bars)
                event_bus = bus if bus is not None else PlotEventBus()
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
                disallowed = [
                    e for e in collected if not manifest.supports_event_kind(e.event_kind)
                ]
                if disallowed:
                    error_count += len(disallowed)
                    last_error = (
                        f"{manifest.display_name} emitted undeclared event_kind "
                        f"{disallowed[0].event_kind!r}"
                    )
                    collected = tuple(
                        e for e in collected if manifest.supports_event_kind(e.event_kind)
                    )
                event_versions = {e.event_id: e.version for e in collected}

            if compile_output:
                compiled = plot_compiler.compile(
                    collected,
                    visible_start=visible_start,
                    visible_end=visible_end,
                    total_bars=len(closed_bars),
                )
            else:
                compiled = empty_compiled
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
            tested_days=tested_days_set,
            event_versions=event_versions,
            collected_events=collected,
            event_bus=event_bus if bus is None else None,
            validated_bar_ts=bar_timestamps,
            error_count=error_count,
            last_error=last_error,
            closed_bars_ref=closed_bars,
        )
        while len(self._sessions) > self._max_sessions:
            self._sessions.pop(next(iter(self._sessions)))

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
                    logic,
                    manifest.display_name,
                    collected,
                    bars=closed_bars,
                    tested_days_count=len(tested_days_set),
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
