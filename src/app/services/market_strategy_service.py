"""MarketStrategyService — read-only indicator/strategy plot coordinator for MARKET.

Routes ``indicator:*`` commands cleanly through one central dispatcher, drives
``MarketStrategyRuntime`` over canonical ``MarketDataService`` candles, manages
active strategy visibility and parameter overrides in memory, restores the
saved ``market_chart`` configuration authoritatively, and compiles universal
``PlotEvent`` overlays + compact status metadata for MARKET snapshots.

Strictly read-only: never touches broker, order, risk, LIVE, or disk files.
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any

from app.services.market_strategy_cache import BacktestCacheKey, PersistentBacktestCache
from app.services.market_strategy_scheduler import (
    P2_NEIGHBOR,
    BacktestScheduler,
    select_preload_neighbors,
)
from market import Bar
from strategy.manifest import StrategyManifest
from strategy.market_runtime import (
    EVENTS_GENERATED,
    NO_EVENTS,
    PLOT_ERROR,
    PLOTS_RENDERED,
    STRATEGY_ERROR,
    STRATEGY_NOT_SELECTED,
    TIMEFRAME_UNSUPPORTED,
    ZERO_EVENT_MESSAGE,
    MarketPlotRunRecord,
    MarketStrategyRunResult,
    MarketStrategyRuntime,
    _hash_bars_raw,
)
from strategy.models.parameters import ParameterSpec, StrategyParameters
from strategy.models.plot_event import PlotEvent
from strategy.plot_bus import CompiledPlotOutput, PlotCompiler, PlotEventBus
from strategy.registry import StrategyRegistry, StrategyRegistryError, get_strategy_registry

RESTORING = "RESTORING"
READY = "READY"
UNAVAILABLE = "UNAVAILABLE"
RESTORE_ERROR = "RESTORE_ERROR"

_RESTORE_STATUSES: tuple[str, ...] = (RESTORING, READY, UNAVAILABLE, RESTORE_ERROR)

_PLOT_ARRAY_KEYS: tuple[str, ...] = (
    "strategy_markers",
    "strategy_rays",
    "strategy_lines",
    "strategy_text",
    "plot_segments",
    "markers",
)

_BUILTIN_VOLUME_ID = "volume"


@dataclass(frozen=True)
class _BuiltinIndicatorDef:
    """Built-in chart-native indicator handled without strategy code execution."""

    id: str
    name: str
    kind: str
    specs: tuple[ParameterSpec, ...]
    aliases: tuple[str, ...]

    @property
    def params(self) -> dict[str, float]:
        return {spec.key: float(spec.default) for spec in self.specs}


_BUILTIN_INDICATORS: tuple[_BuiltinIndicatorDef, ...] = (
    _BuiltinIndicatorDef(
        id=_BUILTIN_VOLUME_ID,
        name="Vol",
        kind="__builtin_volume__",
        aliases=("volume", "vol"),
        specs=(
            ParameterSpec(
                key="pane_height",
                label="Pane Height (px)",
                default=92.0,
                minimum=56.0,
                maximum=240.0,
                decimals=0,
            ),
            ParameterSpec(
                key="ma_length",
                label="Volume MA Length",
                default=0.0,
                minimum=0.0,
                maximum=200.0,
                decimals=0,
            ),
            ParameterSpec(
                key="bar_opacity",
                label="Bar Opacity (%)",
                default=85.0,
                minimum=25.0,
                maximum=100.0,
                decimals=0,
            ),
        ),
    ),
)

_BUILTIN_BY_ALIAS: dict[str, _BuiltinIndicatorDef] = {
    alias: defn for defn in _BUILTIN_INDICATORS for alias in defn.aliases
}
_BUILTIN_IDS: frozenset[str] = frozenset(defn.id for defn in _BUILTIN_INDICATORS)


def _resolve_indicator_def(target: str, reg: StrategyRegistry) -> Any:
    """Resolve either a built-in indicator alias or a registered strategy."""
    builtin = _BUILTIN_BY_ALIAS.get(str(target or "").strip().lower())
    if builtin is not None:
        return builtin
    return reg.get(target)


def _specs_for_def(defn: Any, reg: StrategyRegistry) -> tuple[ParameterSpec, ...]:
    """Return parameter specs uniformly for built-in and registered definitions."""
    if isinstance(defn, _BuiltinIndicatorDef):
        return defn.specs
    return tuple(reg.param_specs(defn.kind))


@dataclass(frozen=True)
class ParsedIndicatorCommand:
    """Normalized form of an ``indicator:*`` dispatch wire."""

    op: str
    target: str = ""
    payload: str = ""


@dataclass(frozen=True)
class _OverlayCache:
    """One authoritative overlay snapshot + the raw events it came from.

    Viewport-only changes recompile ``events`` without re-running strategy
    logic; unchanged data/params return the cached payload verbatim with
    ``plots_unchanged=True`` so Rust keeps its existing arrays.
    """

    key: tuple[str, ...]
    visible: tuple[int | None, int | None]
    events: tuple[PlotEvent, ...]
    run_results: tuple[MarketStrategyRunResult, ...]
    output_sig: str
    plot_revision: int
    payload: dict[str, Any]
    eval_key: tuple[str, ...] = ()
    eval_events: tuple[PlotEvent, ...] = ()
    eval_bars_ref: tuple[Bar, ...] = ()


def parse_indicator_command(raw: str) -> ParsedIndicatorCommand:
    """Parse ``indicator:<op>[:<target>[:<payload>]]`` command strings."""
    text = str(raw or "").strip()
    if not text.startswith("indicator:"):
        raise ValueError(f"not an indicator command: {raw!r}")
    rest = text[len("indicator:") :]
    if ":" not in rest:
        op = rest.strip().lower()
        return ParsedIndicatorCommand(op=op)
    op_part, tail = rest.split(":", 1)
    op = op_part.strip().lower()
    if op == "params":
        # Format: indicator:params:<name>:<json>
        if ":" in tail:
            target, payload = tail.split(":", 1)
            return ParsedIndicatorCommand(op=op, target=target.strip(), payload=payload.strip())
        return ParsedIndicatorCommand(op=op, target=tail.strip(), payload="{}")
    return ParsedIndicatorCommand(op=op, target=tail.strip())


def _param_spec_rows(
    specs: Sequence[ParameterSpec],
    overrides: dict[str, float] | None = None,
) -> list[dict[str, Any]]:
    ov = overrides or {}
    rows: list[dict[str, Any]] = []
    for spec in specs:
        dec = max(0, int(spec.decimals))
        step = 1.0 if dec == 0 else round(10.0 ** (-dec), dec)
        val = float(ov.get(spec.key, spec.default))
        rows.append(
            {
                "key": spec.key,
                "label": spec.label,
                "value": val,
                "min": float(spec.minimum) if spec.minimum is not None else 0.0,
                "max": float(spec.maximum) if spec.maximum is not None else max(1.0, val * 2.0),
                "step": step,
                "decimals": dec,
            }
        )
    return rows


def _status_tone(status: str) -> str:
    if status in (PLOTS_RENDERED, "EVENTS_GENERATED"):
        return "ok"
    if status in (STRATEGY_ERROR, PLOT_ERROR, TIMEFRAME_UNSUPPORTED, RESTORE_ERROR):
        return "error"
    if status in (NO_EVENTS, "WARMING_UP", "DATA_LOADING", UNAVAILABLE):
        return "warn"
    return "info"


def _as_order(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _reindex_events_for_chart(
    events: Sequence[PlotEvent],
    eval_bars: Sequence[Bar],
    chart_bars: Sequence[Bar],
) -> tuple[PlotEvent, ...]:
    """Map PlotEvents computed on full history onto a windowed chart bar list."""
    if not events:
        return ()
    if not chart_bars:
        return ()
    eval_len = len(eval_bars)
    chart_len = len(chart_bars)
    if eval_len == chart_len and (
        not eval_bars
        or (
            str(eval_bars[0].timestamp) == str(chart_bars[0].timestamp)
            and str(eval_bars[-1].timestamp) == str(chart_bars[-1].timestamp)
        )
    ):
        return tuple(events)

    offset: int | None = None
    if eval_len >= chart_len:
        cand = eval_len - chart_len
        if str(eval_bars[cand].timestamp) == str(chart_bars[0].timestamp) and str(
            eval_bars[-1].timestamp
        ) == str(chart_bars[-1].timestamp):
            offset = cand

    ts_to_chart: dict[str, int] = (
        {} if offset is not None else {str(b.timestamp): idx for idx, b in enumerate(chart_bars)}
    )
    eval_ts_to_chart: dict[str, int] = (
        {}
        if offset is not None
        else {
            str(eb.timestamp): ts_to_chart[str(eb.timestamp)]
            for eb in eval_bars
            if str(eb.timestamp) in ts_to_chart
        }
    )

    def _map_idx(idx: int | None, ts: str | None = None) -> int | None:
        if idx is None:
            return None
        if offset is not None:
            return idx - offset
        if ts is not None and ts in eval_ts_to_chart:
            return eval_ts_to_chart[ts]
        if 0 <= idx < eval_len:
            mapped = ts_to_chart.get(str(eval_bars[idx].timestamp))
            if mapped is not None:
                return mapped
        return None

    out: list[PlotEvent] = []
    for ev in events:
        kind = ev.event_kind.upper()
        if kind in ("MARKER", "TEXT", "SIGNAL"):
            if offset is not None:
                raw_idx = ev.bar_index
                if raw_idx is None:
                    continue
                mapped = raw_idx - offset
                if mapped < 0 or mapped >= chart_len:
                    continue
                if (
                    offset == 0
                    and (ev.start_bar is None or 0 <= ev.start_bar < chart_len)
                    and (ev.end_bar is None or 0 <= ev.end_bar < chart_len)
                ):
                    out.append(ev)
                    continue
                new_start = (ev.start_bar - offset) if ev.start_bar is not None else None
                new_end = (ev.end_bar - offset) if ev.end_bar is not None else None
            else:
                mapped = _map_idx(ev.bar_index, ev.timestamp)
                if mapped is None or mapped < 0 or mapped >= chart_len:
                    continue
                new_start = _map_idx(ev.start_bar) if ev.start_bar is not None else None
                new_end = _map_idx(ev.end_bar) if ev.end_bar is not None else None
            if new_start is not None and (new_start < 0 or new_start >= chart_len):
                new_start = mapped
            if new_end is not None and (new_end < 0 or new_end >= chart_len):
                new_end = mapped
            out.append(replace(ev, bar_index=mapped, start_bar=new_start, end_bar=new_end))
        elif kind == "RAY":
            raw_start = ev.start_bar if ev.start_bar is not None else ev.bar_index
            if offset is not None:
                if raw_start is None:
                    continue
                s_mapped = raw_start - offset
                if s_mapped >= chart_len:
                    continue
                e_mapped = (ev.end_bar - offset) if ev.end_bar is not None else None
                if e_mapped is not None and e_mapped < 0:
                    continue
                if s_mapped < 0:
                    ext = int(ev.extend_bars) if ev.extend_bars is not None else 0
                    # Skip rays whose visual segment ended before the chart window even begins.
                    if ext > 0 and s_mapped + ext - 1 < 0:
                        continue
                    new_ext = (ext + s_mapped) if ext > 0 else ev.extend_bars
                    s_mapped = 0
                else:
                    new_ext = ev.extend_bars
                if (
                    offset == 0
                    and raw_start == s_mapped
                    and ev.bar_index == s_mapped
                    and new_ext == ev.extend_bars
                ):
                    out.append(ev)
                    continue
                out.append(
                    replace(
                        ev,
                        bar_index=s_mapped,
                        start_bar=s_mapped,
                        end_bar=e_mapped,
                        extend_bars=new_ext,
                    )
                )
                continue
            s_mapped = _map_idx(raw_start, ev.timestamp)
            e_mapped = _map_idx(ev.end_bar) if ev.end_bar is not None else None
            if s_mapped is None:
                continue
            if e_mapped is not None and e_mapped < 0:
                continue
            if s_mapped >= chart_len:
                continue
            if s_mapped < 0:
                s_mapped = 0
            out.append(replace(ev, bar_index=s_mapped, start_bar=s_mapped, end_bar=e_mapped))
        else:
            raw_start = ev.start_bar if ev.start_bar is not None else ev.bar_index
            raw_end = ev.end_bar if ev.end_bar is not None else raw_start
            s_mapped = _map_idx(raw_start, ev.timestamp)
            e_mapped = _map_idx(raw_end)
            if s_mapped is None or e_mapped is None:
                continue
            if e_mapped < 0 or s_mapped >= chart_len:
                continue
            sp = ev.start_price if ev.start_price is not None else ev.price
            ep = ev.end_price if ev.end_price is not None else ev.price2
            if s_mapped < 0:
                if (
                    sp is not None
                    and ep is not None
                    and e_mapped > s_mapped
                    and kind == "LINE"
                    and sp != ep
                ):
                    frac = (0 - s_mapped) / (e_mapped - s_mapped)
                    sp = sp + (ep - sp) * frac
                s_mapped = 0
            if e_mapped >= chart_len:
                if (
                    sp is not None
                    and ep is not None
                    and e_mapped > s_mapped
                    and kind == "LINE"
                    and sp != ep
                ):
                    frac = (chart_len - 1 - s_mapped) / (e_mapped - s_mapped)
                    ep = sp + (ep - sp) * frac
                e_mapped = chart_len - 1
            out.append(
                replace(
                    ev,
                    bar_index=s_mapped,
                    start_bar=s_mapped,
                    end_bar=e_mapped,
                    price=sp,
                    start_price=sp,
                    end_price=ep,
                    price2=ep,
                )
            )
    return tuple(out)


def _plot_signature(payload: dict[str, Any]) -> str:
    """Stable signature of ONLY the renderable plot arrays."""
    body = {key: payload.get(key, []) for key in _PLOT_ARRAY_KEYS}
    raw = json.dumps(body, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


_OVERLAY_LRU_LIMIT = 16


def _eval_bars_digest(bars: Sequence[Bar]) -> str:
    """Exact cryptographic content digest over ALL bars (catches any mid-history edit)."""
    return _hash_bars_raw(bars)


def _strategy_source_hash(strategy_ids: Sequence[str], reg: StrategyRegistry) -> str:
    """Deterministic implementation hash so code edits invalidate L2 cache."""
    h = hashlib.sha256()
    for sid in strategy_ids:
        try:
            defn = reg.get(sid)
            src = str(getattr(defn, "source", "") or "")
            ver = str(getattr(defn, "version", "") or "")
            h.update(f"{sid}|{ver}|{hashlib.sha256(src.encode('utf-8')).hexdigest()};".encode())
        except Exception:  # noqa: BLE001 - best-effort hash
            h.update(f"{sid}|unknown;".encode())
    return h.hexdigest()[:16]


class MarketStrategyService:
    """Central stateful coordinator for MARKET chart strategy plots."""

    read_only: bool = True

    def __init__(
        self,
        *,
        registry: StrategyRegistry | None = None,
        strategy_dir: str | None = None,
        runtime: MarketStrategyRuntime | None = None,
        bus: PlotEventBus | None = None,
        compiler: PlotCompiler | None = None,
        persistent_cache: PersistentBacktestCache | None = None,
        scheduler: BacktestScheduler | None = None,
        memory_probe: Any | None = None,
    ) -> None:
        self._injected_registry = registry
        self._strategy_dir = strategy_dir
        self._runtime = runtime
        self._bus = bus if bus is not None else PlotEventBus()
        self._compiler = compiler if compiler is not None else PlotCompiler()
        # Ordered list of active canonical strategy_ids (no duplicates).
        self._active_ids: list[str] = []
        self._visible: dict[str, bool] = {}
        self._param_overrides: dict[str, dict[str, float]] = {}
        self._row_order: dict[str, int] = {}
        # Saved ids that could not be resolved. Kept visible as UNAVAILABLE.
        self._unavailable: dict[str, dict[str, Any]] = {}
        self._removed_names: list[str] = []
        self._last_selected_id: str = ""
        self._last_action_error: str = ""
        self._last_series_key: tuple[str, str, str] = ("", "", "")
        self._last_run_record: MarketPlotRunRecord | None = None
        self._last_status: str = STRATEGY_NOT_SELECTED
        self._last_strategy_dir: str | None = strategy_dir
        self._restore_status: str = ""
        self._restored_count: int = 0
        self._unavailable_count: int = 0
        self._restore_message: str = ""
        self._last_restore_error: str = ""
        self._plot_revision: int = 0
        self._overlay_cache: _OverlayCache | None = None
        self._overlay_lru: OrderedDict[tuple[str, ...], _OverlayCache] = OrderedDict()
        self._eval_digest_by_ref: OrderedDict[int, tuple[tuple[Bar, ...], str]] = OrderedDict()
        self._persistent_cache = persistent_cache
        self._scheduler = scheduler
        self._memory_probe = memory_probe
        self._low_memory_mode = False
        self._memory_evictions = 0
        self._preload_scheduled = 0
        self._preload_skipped_pressure = 0
        self._last_free_ram_ratio: float | None = None
        self._l1_hits = 0
        self._l1_misses = 0
        self._l2_hits = 0
        self._lock = threading.RLock()

    def _get_registry(self, strategy_dir: str | None = None) -> StrategyRegistry:
        if self._injected_registry is not None:
            return self._injected_registry
        target_dir = strategy_dir or self._strategy_dir
        return get_strategy_registry(target_dir)

    def _get_runtime(self, registry: StrategyRegistry) -> MarketStrategyRuntime:
        # One runtime per service instance: its session cache is what makes an
        # appended candle replay only the new bar instead of the whole history.
        if self._runtime is None:
            self._runtime = MarketStrategyRuntime(registry=registry)
        return self._runtime

    def reset(self) -> None:
        """Reset all in-memory MARKET indicator state cleanly."""
        with self._lock:
            self._active_ids.clear()
            self._visible.clear()
            self._param_overrides.clear()
            self._row_order.clear()
            self._unavailable.clear()
            self._removed_names.clear()
            self._last_selected_id = ""
            self._last_action_error = ""
            self._last_series_key = ("", "", "")
            self._last_run_record = None
            self._last_status = STRATEGY_NOT_SELECTED
            self._restore_status = ""
            self._restored_count = 0
            self._unavailable_count = 0
            self._restore_message = ""
            self._last_restore_error = ""
            self._plot_revision = 0
            self._overlay_cache = None
            self._overlay_lru.clear()
            self._eval_digest_by_ref.clear()
            self._bus.clear()

    def active_strategy_ids(self) -> tuple[str, ...]:
        """Currently attached executable strategy IDs in display order."""
        return tuple(sid for sid in self._active_ids if sid not in _BUILTIN_IDS)

    def has_cached_overlay(self, symbol: str, timeframe: str, data_sig: str) -> bool:
        """True when L1 cache already owns a valid overlay for this chart series."""
        sym_u = str(symbol or "").strip().upper()
        tf_l = str(timeframe or "").strip().lower()
        with self._lock:
            for entry in self._overlay_lru.values():
                key = entry.key
                if len(key) >= 5 and key[-5:-3] == (sym_u, tf_l) and key[-2] == data_sig:
                    return True
            if self._overlay_cache is not None:
                key = self._overlay_cache.key
                return len(key) >= 5 and key[-5:-3] == (sym_u, tf_l) and key[-2] == data_sig
            return False

    def bump_selection_generation(self) -> int:
        """Advance P0 selection generation and cancel obsolete speculative preloads."""
        if self._scheduler is None:
            return 0
        return self._scheduler.bump_generation()

    def _sample_free_ram_ratio(self) -> float | None:
        probe = self._memory_probe
        if probe is None:
            from app.services.memory_probe import available_memory_ratio

            probe = available_memory_ratio
        try:
            ratio = probe()
        except Exception:  # noqa: BLE001 - best-effort resource probe
            return None
        if ratio is None:
            return None
        return float(ratio)

    def apply_memory_pressure(self, *, protect_symbol: str = "", keep: int = 4) -> bool:
        """Adaptive RAM management with hysteresis (<12% enter, >=18% exit)."""
        ratio = self._sample_free_ram_ratio()
        with self._lock:
            self._last_free_ram_ratio = ratio
            if ratio is not None:
                if not self._low_memory_mode and ratio < 0.12:
                    self._low_memory_mode = True
                elif self._low_memory_mode and ratio >= 0.18:
                    self._low_memory_mode = False
            low = self._low_memory_mode
            if not low:
                return False
            # Protect current symbol and most recent entries; evict unused LRU overlays.
            prot = str(protect_symbol or "").strip().upper()
            target = max(1, int(keep))
            if len(self._overlay_lru) <= target:
                return True
            removable = [
                k
                for k in list(self._overlay_lru.keys())
                if not (prot and len(k) >= 5 and k[-5] == prot)
            ]
            for k in removable:
                if len(self._overlay_lru) <= target:
                    break
                entry = self._overlay_lru.pop(k, None)
                if entry is not None:
                    self._memory_evictions += 1
                    if self._overlay_cache is entry:
                        self._overlay_cache = None
            while len(self._eval_digest_by_ref) > target:
                self._eval_digest_by_ref.popitem(last=False)
            return True

    def cache_stats(self) -> dict[str, Any]:
        """Return bounded L1, L2, memory pressure, and scheduler observability counters."""
        with self._lock:
            stats: dict[str, Any] = {
                "l1_hits": self._l1_hits,
                "l1_misses": self._l1_misses,
                "l1_entries": len(self._overlay_lru),
                "l2_hits": self._l2_hits,
                "low_memory_mode": self._low_memory_mode,
                "memory_evictions": self._memory_evictions,
                "free_ram_ratio": (
                    round(self._last_free_ram_ratio, 4)
                    if self._last_free_ram_ratio is not None
                    else None
                ),
                "preload_scheduled": self._preload_scheduled,
                "preload_skipped_pressure": self._preload_skipped_pressure,
            }
            l2 = self._persistent_cache
            sched = self._scheduler
        if l2 is not None:
            stats["l2"] = l2.stats()
        if sched is not None:
            stats["scheduler"] = sched.stats()
        return stats

    def schedule_preload(
        self,
        *,
        watchlist: Sequence[str],
        selected_symbol: str,
        timeframe: str,
        load_bars_fn: Any,
        strategy_dir: str | None = None,
        chart_limit: int = 500,
        radius: int = 2,
    ) -> list[str]:
        """Speculatively warm only the nearest 1-2 watchlist neighbors in the background."""
        if self._scheduler is None or not self.active_strategy_ids():
            return []
        if self.apply_memory_pressure(protect_symbol=selected_symbol):
            with self._lock:
                self._preload_skipped_pressure += 1
            return []
        neighbors = select_preload_neighbors(watchlist, selected_symbol, radius=radius)
        scheduled: list[str] = []
        gen = self._scheduler.current_generation()
        with self._lock:
            snap_ids = list(self._active_ids)
            snap_visible = dict(self._visible)
            snap_params = {k: dict(v) for k, v in self._param_overrides.items()}
            l2_cache = self._persistent_cache
        for sym in neighbors:
            key = f"preload:{sym}:{timeframe.lower()}:{','.join(snap_ids)}"

            def _run(
                is_cancelled: Any,
                target_sym: str = sym,
                active_ids_snap: list[str] = snap_ids,
                visible_snap: dict[str, bool] = snap_visible,
                params_snap: dict[str, dict[str, float]] = snap_params,
            ) -> Any:
                if is_cancelled():
                    return None
                all_bars = load_bars_fn(target_sym, timeframe)
                if is_cancelled() or not all_bars:
                    return None
                chart = all_bars[-chart_limit:] if chart_limit > 0 else all_bars
                # Isolated worker instance prevents P2 speculative work from holding
                # self._lock or mutating self._bus/self._last_series_key during P0 clicks.
                worker_svc = MarketStrategyService(
                    registry=self._injected_registry,
                    strategy_dir=strategy_dir or self._strategy_dir,
                    persistent_cache=l2_cache,
                )
                worker_svc._active_ids = list(active_ids_snap)
                worker_svc._visible = dict(visible_snap)
                worker_svc._param_overrides = {k: dict(v) for k, v in params_snap.items()}
                res = worker_svc.build_overlay(
                    symbol=target_sym,
                    timeframe=timeframe,
                    bars=chart,
                    backtest_bars=all_bars,
                    strategy_dir=strategy_dir,
                )
                if is_cancelled():
                    return None
                with self._lock:
                    if list(self._active_ids) == active_ids_snap:
                        for ck, entry in worker_svc._overlay_lru.items():
                            self._overlay_lru[ck] = entry
                            self._overlay_lru.move_to_end(ck)
                            while len(self._overlay_lru) > _OVERLAY_LRU_LIMIT:
                                self._overlay_lru.popitem(last=False)
                        for rk, rval in worker_svc._eval_digest_by_ref.items():
                            self._eval_digest_by_ref[rk] = rval
                            self._eval_digest_by_ref.move_to_end(rk)
                            while len(self._eval_digest_by_ref) > _OVERLAY_LRU_LIMIT:
                                self._eval_digest_by_ref.popitem(last=False)
                        if worker_svc._runtime is not None and self._runtime is None:
                            self._runtime = worker_svc._runtime
                return res

            flight, is_new = self._scheduler.submit(
                key,
                _run,
                priority=P2_NEIGHBOR,
                generation=gen,
            )
            if flight is not None and is_new:
                scheduled.append(sym)
                with self._lock:
                    self._preload_scheduled += 1
        return scheduled

    def shutdown_scheduler(self, *, wait: bool = True) -> None:
        """Cleanly cancel speculative preload tasks and join background workers."""
        if self._scheduler is not None:
            self._scheduler.shutdown(wait=wait)

    def active_indicator_ids(self) -> tuple[str, ...]:
        """All attached indicator IDs (built-ins + strategies) in display order."""
        return tuple(self._active_ids)

    def is_visible(self, strategy_id: str) -> bool:
        """Whether `strategy_id` is currently enabled for plotting."""
        if strategy_id in self._visible:
            return bool(self._visible[strategy_id])
        try:
            sid = _resolve_indicator_def(strategy_id, self._get_registry()).id
        except StrategyRegistryError:
            return False
        return bool(self._visible.get(sid, False))

    def last_run_record(self) -> MarketPlotRunRecord | None:
        return self._last_run_record

    def list_manifests(self, strategy_dir: str | None = None) -> tuple[StrategyManifest, ...]:
        """Discover strategies through StrategyRegistry (never hardcoded UI names)."""
        reg = self._get_registry(strategy_dir)
        return reg.market_manifests()

    def restore_summary(self) -> dict[str, Any]:
        """Current restore lifecycle facts (safe to expose at any time)."""
        return {
            "restore_status": self._restore_status,
            "restored_count": self._restored_count,
            "unavailable_count": self._unavailable_count,
            "restore_message": self._restore_message,
            "last_restore_error": self._last_restore_error,
        }

    def restore(self, payload: Any, *, strategy_dir: str | None = None) -> dict[str, Any]:
        """Authoritatively replace runtime state from a saved ``market_chart``.

        Replaces (never appends), recreates resolvable strategies through the
        registry, keeps unknown ids visible as UNAVAILABLE, and falls back on
        invalid parameters with a warning. Idempotent across chart reopen.
        """
        with self._lock:
            return self._restore_locked(payload, strategy_dir=strategy_dir)

    def _restore_locked(self, payload: Any, *, strategy_dir: str | None = None) -> dict[str, Any]:
        self._last_strategy_dir = strategy_dir
        self._restore_status = RESTORING
        self._last_restore_error = ""
        self._restore_message = ""
        self._restored_count = 0
        self._unavailable_count = 0
        self._active_ids.clear()
        self._visible.clear()
        self._param_overrides.clear()
        self._row_order.clear()
        self._unavailable.clear()
        self._removed_names.clear()
        self._last_selected_id = ""
        self._last_action_error = ""
        self._last_series_key = ("", "", "")
        self._overlay_cache = None
        self._bus.clear()

        if not isinstance(payload, dict):
            self._restore_status = RESTORE_ERROR
            self._last_restore_error = "Restore payload is not an object"
            return self.restore_summary()
        restore_error = str(payload.get("restore_error") or "").strip()
        if restore_error:
            # The settings file was unreadable and even the `.bak` copy failed:
            # surface the quarantine path instead of silently starting blank.
            # The documented chart default (attached Volume) is still seeded
            # so the pane behaves exactly like a fresh install; only the
            # user's saved rows are lost with the corrupt file.
            self._restore_status = RESTORE_ERROR
            self._restore_message = restore_error
            self._last_restore_error = restore_error
            for defn in _BUILTIN_INDICATORS:
                if defn.id not in self._active_ids:
                    self._active_ids.append(defn.id)
                    self._visible[defn.id] = True
                    self._row_order[defn.id] = len(self._row_order)
                    self._restored_count += 1
            return self.restore_summary()
        rows_raw = payload.get("indicators", [])
        if rows_raw is None:
            rows_raw = []
        if not isinstance(rows_raw, list):
            self._restore_status = RESTORE_ERROR
            self._last_restore_error = "Restore indicators must be a list"
            return self.restore_summary()

        reg = self._get_registry(strategy_dir)
        warnings: list[str] = []
        normalized = [row for row in rows_raw if isinstance(row, dict)]
        normalized.sort(key=lambda row: _as_order(row.get("order", 0)))
        for index, row in enumerate(normalized):
            raw_id = str(row.get("id") or "").strip()
            raw_name = str(row.get("name") or "").strip()
            target = raw_id or raw_name
            if not target:
                continue
            visible = bool(row.get("visible", True))
            order = _as_order(row.get("order", index))
            try:
                defn = _resolve_indicator_def(target, reg)
            except StrategyRegistryError:
                self._unavailable_count += 1
                key = raw_id or raw_name
                self._unavailable[key] = {
                    "id": raw_id,
                    "name": raw_name or raw_id,
                    "visible": False,
                    "order": order,
                    "available": False,
                    "error": f"Unknown strategy: {target}",
                }
                continue
            sid = defn.id
            if sid in self._active_ids:
                continue
            self._active_ids.append(sid)
            self._visible[sid] = visible
            self._row_order[sid] = order
            params = row.get("parameters")
            if isinstance(params, dict) and params:
                validated, warning = self._validate_restore_params(defn, params, reg)
                if validated:
                    self._param_overrides[sid] = validated
                if warning:
                    warnings.append(warning)
            self._restored_count += 1
            self._last_selected_id = sid

        if self._unavailable_count:
            self._restore_status = UNAVAILABLE
            self._restore_message = (
                f"Restored {self._restored_count} indicator(s); "
                f"{self._unavailable_count} unavailable"
            )
        else:
            self._restore_status = READY
            self._restore_message = (
                f"Restored {self._restored_count} indicator(s)"
                if self._restored_count
                else "No saved indicators"
            )
        if warnings:
            self._last_restore_error = "; ".join(warnings)
        return self.restore_summary()

    def _validate_restore_params(
        self,
        defn: Any,
        params: dict[str, Any],
        reg: StrategyRegistry,
    ) -> tuple[dict[str, float], str]:
        specs = _specs_for_def(defn, reg)
        cleaned: dict[str, float] = {}
        for key, value in params.items():
            try:
                numeric = float(value)
            except (TypeError, ValueError):
                continue
            if numeric != numeric or numeric in (float("inf"), float("-inf")):
                continue
            cleaned[str(key)] = numeric
        if not cleaned:
            return {}, ""
        merged = dict(defn.params)
        merged.update(cleaned)
        try:
            validated = dict(StrategyParameters(merged).validated(specs))
            return {key: validated[key] for key in cleaned if key in validated}, ""
        except Exception:
            good: dict[str, float] = {}
            bad: list[str] = []
            for key, value in cleaned.items():
                trial = dict(defn.params)
                trial[key] = value
                try:
                    StrategyParameters(trial).validated(specs)
                    good[key] = value
                except Exception:
                    bad.append(key)
            warning = f"Invalid parameters for {defn.name}: {', '.join(sorted(bad))}"
            return good, warning

    def _restore_fields(self) -> dict[str, Any]:
        return {
            "restore_status": self._restore_status,
            "restored_count": self._restored_count,
            "unavailable_count": self._unavailable_count,
            "restore_message": self._restore_message,
            "last_restore_error": self._last_restore_error,
        }

    def _next_order(self) -> int:
        return max(self._row_order.values(), default=-1) + 1

    def _indicator_rows(self, strategy_dir: str | None = None) -> list[dict[str, Any]]:
        reg = self._get_registry(strategy_dir)
        rows: list[dict[str, Any]] = []
        for sid in self._active_ids:
            try:
                defn = _resolve_indicator_def(sid, reg)
            except StrategyRegistryError:
                continue
            rows.append(
                {
                    "id": defn.id,
                    "name": defn.name,
                    "visible": bool(self._visible.get(defn.id, True)),
                    "order": self._row_order.get(defn.id, len(rows)),
                    "available": True,
                    "error": "",
                }
            )
        rows.extend(dict(row) for row in self._unavailable.values())
        rows.sort(key=lambda row: (_as_order(row.get("order", 0)), str(row.get("name", ""))))
        for index, row in enumerate(rows):
            row["order"] = index
        return rows

    def _invalidate_cache(self) -> None:
        self._overlay_cache = None
        self._overlay_lru.clear()
        self._eval_digest_by_ref.clear()

    def _fast_eval_digest(self, eval_bars: Sequence[Bar]) -> str:
        """O(1) identity hit for retained immutable tuples; exact blake2b otherwise."""
        if isinstance(eval_bars, tuple):
            ref_id = id(eval_bars)
            cached = self._eval_digest_by_ref.get(ref_id)
            if cached is not None and cached[0] is eval_bars:
                self._eval_digest_by_ref.move_to_end(ref_id)
                return cached[1]
            digest = _eval_bars_digest(eval_bars)
            self._eval_digest_by_ref[ref_id] = (eval_bars, digest)
            self._eval_digest_by_ref.move_to_end(ref_id)
            while len(self._eval_digest_by_ref) > _OVERLAY_LRU_LIMIT:
                self._eval_digest_by_ref.popitem(last=False)
            return digest
        return _eval_bars_digest(eval_bars)

    def _store_overlay_cache(self, entry: _OverlayCache) -> None:
        self._overlay_cache = entry
        self._overlay_lru[entry.key] = entry
        self._overlay_lru.move_to_end(entry.key)
        while len(self._overlay_lru) > _OVERLAY_LRU_LIMIT:
            self._overlay_lru.popitem(last=False)

    def dispatch(
        self,
        command: str,
        *,
        strategy_dir: str | None = None,
    ) -> tuple[bool, str]:
        """Route one ``indicator:*`` command through central validation.

        Returns ``(ok, error_or_status_message)``. Preserves watchlist/symbol state
        and prevents duplicate strategy instances.
        """
        with self._lock:
            return self._dispatch_locked(command, strategy_dir=strategy_dir)

    def _dispatch_locked(
        self,
        command: str,
        *,
        strategy_dir: str | None = None,
    ) -> tuple[bool, str]:
        self._last_action_error = ""
        self._last_strategy_dir = strategy_dir
        try:
            parsed = parse_indicator_command(command)
        except ValueError as exc:
            err = str(exc)
            self._last_action_error = err
            self._last_status = STRATEGY_ERROR
            return False, err

        op = parsed.op
        if op == "clear":
            reg = self._get_registry(strategy_dir)
            for sid in list(self._active_ids):
                try:
                    defn = _resolve_indicator_def(sid, reg)
                    self._mark_removed(defn.name)
                except StrategyRegistryError:
                    pass
                self._mark_removed(sid)
            self._active_ids.clear()
            self._visible.clear()
            self._param_overrides.clear()
            self._row_order.clear()
            self._unavailable.clear()
            self._last_selected_id = ""
            self._bus.clear()
            self._last_status = STRATEGY_NOT_SELECTED
            self._restore_status = READY
            self._restored_count = 0
            self._unavailable_count = 0
            self._restore_message = ""
            self._last_restore_error = ""
            self._invalidate_cache()
            return True, "Cleared strategy plots."

        target = parsed.target
        if not target:
            err = f"Indicator command {command!r} requires a strategy id or name."
            self._last_action_error = err
            self._last_status = STRATEGY_ERROR
            return False, err

        reg = self._get_registry(strategy_dir)
        try:
            defn = _resolve_indicator_def(target, reg)
        except StrategyRegistryError:
            err = f"Unknown strategy: {target}"
            self._last_action_error = err
            self._last_status = STRATEGY_ERROR
            # Ensure a bad optimistic row in Rust gets evicted.
            self._mark_removed(target)
            return False, err

        sid = defn.id
        if op == "add":
            if sid not in self._active_ids:
                self._active_ids.append(sid)
                self._row_order[sid] = self._next_order()
            self._visible[sid] = True
            self._last_selected_id = sid
            self._removed_names = [
                n for n in self._removed_names if n.lower() not in (defn.name.lower(), sid.lower())
            ]
            self._invalidate_cache()
            return True, defn.name

        if op in ("remove", "rm"):
            if sid in self._active_ids:
                self._active_ids.remove(sid)
            self._visible.pop(sid, None)
            self._row_order.pop(sid, None)
            self._unavailable.pop(sid, None)
            self._unavailable.pop(defn.name, None)
            self._mark_removed(defn.name)
            self._mark_removed(sid)
            if self._last_selected_id == sid:
                self._last_selected_id = self._active_ids[-1] if self._active_ids else ""
            if not any(s not in _BUILTIN_IDS for s in self._active_ids):
                self._bus.clear()
                self._last_status = STRATEGY_NOT_SELECTED
            self._invalidate_cache()
            return True, defn.name

        if op in ("toggle", "vis"):
            if sid not in self._active_ids:
                self._active_ids.append(sid)
                self._row_order[sid] = self._next_order()
                self._visible[sid] = True
            else:
                self._visible[sid] = not self._visible.get(sid, True)
            self._last_selected_id = sid
            self._invalidate_cache()
            return True, defn.name

        if op == "show":
            if sid not in self._active_ids:
                self._active_ids.append(sid)
                self._row_order[sid] = self._next_order()
            self._visible[sid] = True
            self._last_selected_id = sid
            self._removed_names = [
                n for n in self._removed_names if n.lower() not in (defn.name.lower(), sid.lower())
            ]
            self._invalidate_cache()
            return True, defn.name

        if op == "hide":
            if sid in self._active_ids:
                self._visible[sid] = False
                self._last_selected_id = sid
            self._invalidate_cache()
            return True, defn.name

        if op == "params":
            try:
                raw_obj = json.loads(parsed.payload or "{}")
                if not isinstance(raw_obj, dict):
                    raise ValueError("parameters payload must be a JSON object")
                specs = _specs_for_def(defn, reg)
                merged = dict(defn.params)
                merged.update(self._param_overrides.get(sid, {}))
                for k, v in raw_obj.items():
                    merged[str(k)] = float(v)
                validated = StrategyParameters(merged).validated(specs)
                self._param_overrides[sid] = dict(validated)
            except Exception as exc:
                err = f"Invalid parameters for {defn.name}: {exc}"
                self._last_action_error = err
                self._last_status = STRATEGY_ERROR
                return False, err
            if sid not in self._active_ids:
                self._active_ids.append(sid)
                self._row_order[sid] = self._next_order()
                self._visible[sid] = True
            self._last_selected_id = sid
            self._invalidate_cache()
            return True, defn.name

        if op == "clear-params":
            self._param_overrides.pop(sid, None)
            self._last_selected_id = sid
            self._invalidate_cache()
            return True, defn.name

        err = f"Unsupported indicator command {op!r} in {command!r}"
        self._last_action_error = err
        self._last_status = STRATEGY_ERROR
        return False, err

    def _mark_removed(self, name: str) -> None:
        clean = str(name or "").strip()
        if clean and clean not in self._removed_names:
            self._removed_names.append(clean)

    def _payload_from_compiled(
        self,
        *,
        compiled: CompiledPlotOutput,
        events: Sequence[PlotEvent],
        run_results: Sequence[MarketStrategyRunResult],
        indicators_map: dict[str, bool],
        indicator_rows: list[dict[str, Any]],
        indicator_params: dict[str, list[dict[str, Any]]],
        manifests: Sequence[StrategyManifest],
        active_names: list[str],
        removed: list[str],
        bars: Sequence[Bar],
        clean_sym: str,
        clean_tf: str,
        last_err: str,
        last_record: MarketPlotRunRecord | None,
    ) -> tuple[dict[str, Any], str]:
        if not run_results:
            primary_name = ", ".join(active_names)
            primary_id = (
                self._last_selected_id if self._last_selected_id not in _BUILTIN_IDS else ""
            ) or next((sid for sid in self._active_ids if sid not in _BUILTIN_IDS), "")
            runtime_status = "HIDDEN"
            message = "Strategy plots hidden (toggle eye icon to show)."
            data_status = f"READY ({len(bars)} bars)" if bars else "NO_DATA"
            last_event_time = ""
        else:
            primary_res = next(
                (r for r in run_results if r.strategy_id == self._last_selected_id),
                run_results[-1],
            )
            primary_name = (
                ", ".join(active_names) if len(active_names) > 1 else primary_res.display_name
            )
            primary_id = primary_res.strategy_id
            runtime_status = primary_res.status
            message = primary_res.message
            data_status = primary_res.data_status
            last_event_time = compiled.last_event_time or primary_res.last_event_time
            if not last_err:
                last_err = primary_res.last_error
            if last_record is None:
                last_record = primary_res.run_record
            if runtime_status in (EVENTS_GENERATED, PLOTS_RENDERED):
                if compiled.rendered_event_count > 0:
                    runtime_status = PLOTS_RENDERED
                    message = ""
                elif events:
                    runtime_status = EVENTS_GENERATED
                    message = f"{len(events)} event(s) generated outside visible bar range."
                else:
                    runtime_status = NO_EVENTS
                    message = ZERO_EVENT_MESSAGE

        by_sid = {r.strategy_id: r for r in run_results}
        for row in indicator_rows:
            sid = str(row.get("id") or "")
            res = by_sid.get(sid)
            if res is None:
                continue
            if res.status == TIMEFRAME_UNSUPPORTED and res.manifest is not None:
                supported = ", ".join(res.manifest.supported_timeframes)
                row["error"] = f"{supported} only" if supported else TIMEFRAME_UNSUPPORTED
            elif res.status in (STRATEGY_ERROR, PLOT_ERROR) and res.last_error:
                row["error"] = res.last_error

        self._last_status = runtime_status
        # Universal performance table: the primary strategy's own backtest
        # result (never LIVE P&L, positions or broker order history).
        primary_performance: dict[str, Any] | None = None
        if run_results:
            primary_perf_res = next(
                (r for r in run_results if r.strategy_id == primary_id),
                run_results[-1],
            )
            primary_performance = primary_perf_res.performance
        status_payload = {
            "visible": True,
            "strategy": primary_name,
            "strategy_id": primary_id,
            "symbol": clean_sym,
            "timeframe": clean_tf,
            "runtime_status": runtime_status,
            "events_generated": len(events),
            "events_rendered": compiled.rendered_event_count,
            "last_event_time": last_event_time,
            "last_error": last_err,
            "data_status": data_status,
            "message": message,
            "tone": _status_tone(runtime_status),
            **self._restore_fields(),
            "plot_revision": self._plot_revision,
            "plots_unchanged": False,
        }
        payload: dict[str, Any] = {
            "indicators": indicators_map,
            "indicator_rows": indicator_rows,
            "indicator_params": indicator_params,
            "strategy_manifests": [m.to_dict() for m in manifests],
            "removed_indicators": removed,
            "strategy_markers": compiled.strategy_markers,
            "strategy_rays": compiled.strategy_rays,
            "strategy_lines": compiled.strategy_lines,
            "strategy_text": compiled.strategy_text,
            "plot_segments": compiled.plot_segments,
            "markers": compiled.markers,
            "strategy_status": status_payload,
            "strategy_performance": primary_performance or {},
            "run_record": last_record.to_dict() if last_record is not None else None,
            "plot_revision": self._plot_revision,
            "plots_unchanged": False,
        }
        return payload, _plot_signature(payload)

    def lightweight_metadata(
        self,
        *,
        symbol: str,
        timeframe: str,
        strategy_dir: str | None = None,
    ) -> dict[str, Any]:
        """Return indicator rows/params/manifests without executing strategy history."""
        with self._lock:
            self._last_strategy_dir = strategy_dir
            reg = self._get_registry(strategy_dir)
            indicator_rows = self._indicator_rows(strategy_dir)
            indicators_map: dict[str, bool] = {}
            indicator_params: dict[str, list[dict[str, Any]]] = {}
            manifests = reg.market_manifests()
            by_sid_manifest = {m.strategy_id: m for m in manifests}
            clean_tf = str(timeframe or "").strip()
            unsupported_msg = ""
            for row in indicator_rows:
                sid = str(row.get("id") or "")
                m = by_sid_manifest.get(sid)
                if m is not None and clean_tf and not m.supports_timeframe(clean_tf):
                    sup = ", ".join(m.supported_timeframes)
                    row["error"] = f"{sup} only" if sup else TIMEFRAME_UNSUPPORTED
                    if not unsupported_msg:
                        unsupported_msg = (
                            f"Timeframe {clean_tf} is unsupported for {m.display_name} "
                            f"(supported: {sup})."
                        )
            for defn_id in self._active_ids:
                try:
                    defn = _resolve_indicator_def(defn_id, reg)
                except StrategyRegistryError:
                    continue
                indicators_map[defn.name] = bool(self._visible.get(defn.id, True))
                indicator_params[defn.name] = _param_spec_rows(
                    _specs_for_def(defn, reg),
                    self._param_overrides.get(defn.id),
                )
            strategy_active_ids = [sid for sid in self._active_ids if sid not in _BUILTIN_IDS]
            has_active = any(self._visible.get(sid, True) for sid in strategy_active_ids)
            last_strategy_id = (
                self._last_selected_id if self._last_selected_id not in _BUILTIN_IDS else ""
            )
            runtime_st = (
                TIMEFRAME_UNSUPPORTED
                if unsupported_msg and has_active
                else ("DATA_LOADING" if has_active else STRATEGY_NOT_SELECTED)
            )
            return {
                "indicators": indicators_map,
                "indicators_authoritative": True,
                "indicator_rows": indicator_rows,
                "removed_indicators": list(self._removed_names),
                "indicator_params": indicator_params,
                "strategy_manifests": [m.to_dict() for m in manifests],
                "strategy_status": {
                    "visible": bool(strategy_active_ids or self._unavailable),
                    "strategy": "",
                    "strategy_id": last_strategy_id,
                    "symbol": str(symbol or "").strip().upper(),
                    "timeframe": clean_tf,
                    "runtime_status": runtime_st,
                    "events_generated": 0,
                    "events_rendered": 0,
                    "last_event_time": "",
                    "last_error": unsupported_msg,
                    "data_status": "READY",
                    "message": unsupported_msg
                    or ("Computing indicator overlays…" if has_active else ""),
                    "tone": "error" if unsupported_msg else "info",
                    "plots_unchanged": False,
                    **self._restore_fields(),
                },
            }

    def slice_overlay_for_bars(
        self,
        *,
        symbol: str,
        timeframe: str,
        page_bars: Sequence[Bar],
        strategy_dir: str | None = None,
        load_full_bars_fn: Any | None = None,
    ) -> dict[str, Any]:
        """Compile strategy overlays for an older historical page without re-evaluating.

        Reuses full-history ``eval_events`` already cached in L1 (or computes
        once via ``load_full_bars_fn`` on a cold L1 miss) and maps events onto
        ``page_bars`` by exact bar timestamp. Every emitted marker/ray/text
        includes ``time`` (and lines include ``start_time``/``end_time``) so
        the native side aligns and deduplicates across page boundaries even if
        a bad bar is filtered.
        """
        if not page_bars:
            return {}
        with self._lock:
            clean_sym = str(symbol or "").strip().upper()
            clean_tf = str(timeframe or "").strip().lower()
            strategy_ids = [
                sid
                for sid in self._active_ids
                if sid not in _BUILTIN_IDS and self._visible.get(sid, True)
            ]
            if not clean_sym or not clean_tf or not strategy_ids:
                return {}
            params_sig = hashlib.sha256(
                json.dumps(
                    {
                        "ids": [sid for sid in self._active_ids if sid not in _BUILTIN_IDS],
                        "visible": {
                            sid: bool(self._visible.get(sid, True))
                            for sid in self._active_ids
                            if sid not in _BUILTIN_IDS
                        },
                        "overrides": {
                            sid: self._param_overrides.get(sid, {})
                            for sid in self._active_ids
                            if sid not in _BUILTIN_IDS
                        },
                    },
                    sort_keys=True,
                    default=str,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()[:16]
            all_active_sids = tuple(sid for sid in self._active_ids if sid not in _BUILTIN_IDS)
            expected_prefix = (*all_active_sids, clean_sym, clean_tf, params_sig)
            cached_eval = next(
                (
                    entry
                    for entry in reversed(self._overlay_lru.values())
                    if len(entry.eval_key) >= len(expected_prefix)
                    and entry.eval_key[: len(expected_prefix)] == expected_prefix
                    and entry.eval_bars_ref
                ),
                None,
            )
            if (
                cached_eval is None
                and self._overlay_cache is not None
                and len(self._overlay_cache.eval_key) >= len(expected_prefix)
                and self._overlay_cache.eval_key[: len(expected_prefix)] == expected_prefix
                and self._overlay_cache.eval_bars_ref
            ):
                cached_eval = self._overlay_cache
            if cached_eval is None and callable(load_full_bars_fn):
                raw_full: Any = load_full_bars_fn()
                full_bars = tuple(raw_full) if raw_full else ()
                if full_bars:
                    self._build_overlay_locked(
                        symbol=clean_sym,
                        timeframe=str(timeframe or "").strip(),
                        bars=full_bars,
                        backtest_bars=None,
                        strategy_dir=strategy_dir,
                    )
                    cached_eval = next(
                        (
                            entry
                            for entry in reversed(self._overlay_lru.values())
                            if len(entry.eval_key) >= len(expected_prefix)
                            and entry.eval_key[: len(expected_prefix)] == expected_prefix
                            and entry.eval_bars_ref
                        ),
                        None,
                    )
            if cached_eval is None:
                return {}
            eval_events = cached_eval.eval_events
            eval_bars = cached_eval.eval_bars_ref
            if not eval_events or not eval_bars:
                return {
                    "strategy_markers": [],
                    "strategy_rays": [],
                    "strategy_lines": [],
                    "strategy_text": [],
                }
            page_len = len(page_bars)
            page_ts_to_idx: dict[str, int] = {
                str(b.timestamp): idx for idx, b in enumerate(page_bars)
            }
            page_first_ts = str(page_bars[0].timestamp)
            page_last_ts = str(page_bars[-1].timestamp)
            eval_len = len(eval_bars)
            eval_first_idx: int | None = None
            eval_last_idx: int | None = None
            for idx, eb in enumerate(eval_bars):
                ts = str(eb.timestamp)
                if eval_first_idx is None and ts >= page_first_ts:
                    eval_first_idx = idx
                if ts <= page_last_ts:
                    eval_last_idx = idx
                elif eval_first_idx is not None:
                    break

            def _eval_ts(idx: int | None) -> str | None:
                if idx is None or idx < 0 or idx >= eval_len:
                    return None
                return str(eval_bars[idx].timestamp)

            def _map_eval_idx(idx: int | None, ts: str | None = None) -> int | None:
                if ts is not None:
                    mapped = page_ts_to_idx.get(ts)
                    if mapped is not None:
                        return mapped
                et = _eval_ts(idx)
                if et is not None:
                    return page_ts_to_idx.get(et)
                return None

            page_events: list[PlotEvent] = []
            event_time_by_id: dict[str, str] = {}
            line_times_by_id: dict[str, tuple[str, str]] = {}
            for ev in eval_events:
                kind = ev.event_kind.upper()
                if kind in ("MARKER", "TEXT", "SIGNAL"):
                    mapped = _map_eval_idx(ev.bar_index, ev.timestamp)
                    if mapped is None or mapped < 0 or mapped >= page_len:
                        continue
                    new_start = _map_eval_idx(ev.start_bar) if ev.start_bar is not None else None
                    new_end = _map_eval_idx(ev.end_bar) if ev.end_bar is not None else None
                    if new_start is not None and (new_start < 0 or new_start >= page_len):
                        new_start = mapped
                    if new_end is not None and (new_end < 0 or new_end >= page_len):
                        new_end = mapped
                    page_events.append(
                        replace(ev, bar_index=mapped, start_bar=new_start, end_bar=new_end)
                    )
                    event_time_by_id[ev.event_id] = str(page_bars[mapped].timestamp)
                elif kind == "RAY":
                    raw_start = ev.start_bar if ev.start_bar is not None else ev.bar_index
                    if raw_start is None:
                        continue
                    s_mapped = _map_eval_idx(raw_start, ev.timestamp)
                    if s_mapped is None:
                        # Handle rays starting before page_bars[0] that extend into page_bars.
                        if (
                            eval_first_idx is not None
                            and raw_start < eval_first_idx
                            and (eval_last_idx is None or raw_start <= eval_last_idx)
                        ):
                            ext = int(ev.extend_bars) if ev.extend_bars is not None else 0
                            if ev.end_bar is not None and ev.end_bar < eval_first_idx:
                                continue
                            if ext > 0 and raw_start + ext - 1 < eval_first_idx:
                                continue
                            new_ext = (
                                (ext - (eval_first_idx - raw_start)) if ext > 0 else ev.extend_bars
                            )
                            s_mapped = 0
                            e_mapped = _map_eval_idx(ev.end_bar) if ev.end_bar is not None else None
                            page_events.append(
                                replace(
                                    ev,
                                    bar_index=s_mapped,
                                    start_bar=s_mapped,
                                    end_bar=e_mapped,
                                    extend_bars=new_ext,
                                )
                            )
                            event_time_by_id[ev.event_id] = str(page_bars[0].timestamp)
                        continue
                    if s_mapped < 0 or s_mapped >= page_len:
                        continue
                    e_mapped = _map_eval_idx(ev.end_bar) if ev.end_bar is not None else None
                    page_events.append(
                        replace(ev, bar_index=s_mapped, start_bar=s_mapped, end_bar=e_mapped)
                    )
                    event_time_by_id[ev.event_id] = str(page_bars[s_mapped].timestamp)
                else:
                    raw_start = ev.start_bar if ev.start_bar is not None else ev.bar_index
                    raw_end = ev.end_bar if ev.end_bar is not None else raw_start
                    if raw_start is None or raw_end is None:
                        continue
                    if eval_first_idx is None or eval_last_idx is None:
                        continue
                    if raw_end < eval_first_idx or raw_start > eval_last_idx:
                        continue
                    s_mapped = _map_eval_idx(raw_start, ev.timestamp)
                    e_mapped = _map_eval_idx(raw_end)
                    sp = ev.start_price if ev.start_price is not None else ev.price
                    ep = ev.end_price if ev.end_price is not None else ev.price2
                    if s_mapped is None:
                        if raw_start < eval_first_idx:
                            if (
                                sp is not None
                                and ep is not None
                                and raw_end > raw_start
                                and kind == "LINE"
                                and sp != ep
                            ):
                                frac = (eval_first_idx - raw_start) / (raw_end - raw_start)
                                sp = sp + (ep - sp) * frac
                            s_mapped = 0
                        else:
                            continue
                    if e_mapped is None:
                        if raw_end > eval_last_idx:
                            if (
                                sp is not None
                                and ep is not None
                                and raw_end > raw_start
                                and kind == "LINE"
                                and sp != ep
                            ):
                                frac = (eval_last_idx - raw_start) / (raw_end - raw_start)
                                ep = sp + (ep - sp) * frac
                            e_mapped = page_len - 1
                        else:
                            continue
                    if e_mapped < s_mapped:
                        continue
                    page_events.append(
                        replace(
                            ev,
                            bar_index=s_mapped,
                            start_bar=s_mapped,
                            end_bar=e_mapped,
                            price=sp,
                            start_price=sp,
                            end_price=ep,
                            price2=ep,
                        )
                    )
                    line_times_by_id[ev.event_id] = (
                        str(page_bars[s_mapped].timestamp),
                        str(page_bars[e_mapped].timestamp),
                    )

            compiled = self._compiler.compile(
                page_events,
                visible_start=None,
                visible_end=None,
                total_bars=page_len,
            )
            markers_out = []
            for row in compiled.strategy_markers:
                item = dict(row)
                bar_i = item.get("bar")
                ts = event_time_by_id.get(str(item.get("event_id") or ""))
                if not ts and isinstance(bar_i, int) and 0 <= bar_i < page_len:
                    ts = str(page_bars[bar_i].timestamp)
                if ts:
                    item["time"] = ts
                markers_out.append(item)
            rays_out = []
            for row in compiled.strategy_rays:
                item = dict(row)
                bar_i = item.get("start")
                ts = event_time_by_id.get(str(item.get("event_id") or ""))
                if not ts and isinstance(bar_i, int) and 0 <= bar_i < page_len:
                    ts = str(page_bars[bar_i].timestamp)
                if ts:
                    item["time"] = ts
                rays_out.append(item)
            lines_out = []
            for row in compiled.strategy_lines:
                item = dict(row)
                pair = line_times_by_id.get(str(item.get("event_id") or ""))
                if pair is not None:
                    item["start_time"], item["end_time"] = pair
                else:
                    sb = item.get("start_bar")
                    eb = item.get("end_bar")
                    if isinstance(sb, int) and 0 <= sb < page_len:
                        item["start_time"] = str(page_bars[sb].timestamp)
                    if isinstance(eb, int) and 0 <= eb < page_len:
                        item["end_time"] = str(page_bars[eb].timestamp)
                lines_out.append(item)
            text_out = []
            for row in compiled.strategy_text:
                item = dict(row)
                bar_i = item.get("bar")
                ts = event_time_by_id.get(str(item.get("event_id") or ""))
                if not ts and isinstance(bar_i, int) and 0 <= bar_i < page_len:
                    ts = str(page_bars[bar_i].timestamp)
                if ts:
                    item["time"] = ts
                text_out.append(item)
            return {
                "strategy_markers": markers_out,
                "strategy_rays": rays_out,
                "strategy_lines": lines_out,
                "strategy_text": text_out,
            }

    def build_overlay(
        self,
        *,
        symbol: str,
        timeframe: str,
        bars: Sequence[Bar],
        backtest_bars: Sequence[Bar] | None = None,
        strategy_dir: str | None = None,
        visible_start: int | None = None,
        visible_end: int | None = None,
        bar_count: int | None = None,
        first_timestamp: str | None = None,
        last_timestamp: str | None = None,
        bars_revision: str | None = None,
    ) -> dict[str, Any]:
        """Execute active strategies read-only and compile MARKET snapshot overlays."""
        with self._lock:
            return self._build_overlay_locked(
                symbol=symbol,
                timeframe=timeframe,
                bars=bars,
                backtest_bars=backtest_bars,
                strategy_dir=strategy_dir,
                visible_start=visible_start,
                visible_end=visible_end,
                bar_count=bar_count,
                first_timestamp=first_timestamp,
                last_timestamp=last_timestamp,
                bars_revision=bars_revision,
            )

    def _build_overlay_locked(
        self,
        *,
        symbol: str,
        timeframe: str,
        bars: Sequence[Bar],
        backtest_bars: Sequence[Bar] | None = None,
        strategy_dir: str | None = None,
        visible_start: int | None = None,
        visible_end: int | None = None,
        bar_count: int | None = None,
        first_timestamp: str | None = None,
        last_timestamp: str | None = None,
        bars_revision: str | None = None,
    ) -> dict[str, Any]:
        """Execute active strategies read-only and compile MARKET snapshot overlays.

        ``bar_count``/timestamps/revision are an optional compact context for a
        viewport-only reply: it carries NO bars, yet the overlay cache key must
        still match the full snapshot's series, and the status must report the
        real bar count. No strategy is rerun on this path.
        """
        self._last_strategy_dir = strategy_dir
        reg = self._get_registry(strategy_dir)
        manifests = reg.market_manifests()
        runtime = self._get_runtime(reg)

        clean_sym = str(symbol or "").strip()
        clean_tf = str(timeframe or "").strip()
        count = len(bars) if bars else int(bar_count or 0)
        if bars:
            date_range = (str(bars[0].timestamp), str(bars[-1].timestamp))
        elif first_timestamp is not None or last_timestamp is not None:
            date_range = (str(first_timestamp or ""), str(last_timestamp or ""))
        else:
            date_range = ("", "")
        # A real OHLCV revision (when provided) beats the count/timestamp-only
        # signature: an in-place candle edit keeps both count and timestamps.
        identity = bars_revision or f"{count}|{date_range[0]}|{date_range[1]}"
        bar_sig = hashlib.sha256(f"{clean_sym}|{clean_tf}|{identity}".encode()).hexdigest()[:12]
        series_key = (clean_sym.upper(), clean_tf.lower(), bar_sig)
        if series_key != self._last_series_key:
            self._bus.clear()
            self._last_series_key = series_key

        indicators_map: dict[str, bool] = {}
        indicator_params: dict[str, list[dict[str, Any]]] = {}
        active_names: list[str] = []
        valid_active_ids: list[str] = []
        strategy_ids: list[str] = []

        for sid in list(self._active_ids):
            try:
                defn = _resolve_indicator_def(sid, reg)
            except StrategyRegistryError:
                self._mark_removed(sid)
                self._row_order.pop(sid, None)
                continue
            valid_active_ids.append(sid)
            vis = bool(self._visible.get(sid, True))
            indicators_map[defn.name] = vis
            if sid not in _BUILTIN_IDS:
                strategy_ids.append(sid)
                active_names.append(defn.name)
            try:
                specs = _specs_for_def(defn, reg)
                rows = _param_spec_rows(specs, self._param_overrides.get(sid))
                if rows:
                    indicator_params[defn.name] = rows
            except Exception:
                pass
        self._active_ids = valid_active_ids

        removed = list(self._removed_names)
        self._removed_names.clear()
        indicator_rows = self._indicator_rows(strategy_dir)

        if self._last_action_error and not strategy_ids:
            status_payload = {
                "visible": True,
                "strategy": "",
                "strategy_id": "",
                "symbol": clean_sym,
                "timeframe": clean_tf,
                "runtime_status": STRATEGY_ERROR,
                "events_generated": 0,
                "events_rendered": 0,
                "last_event_time": "",
                "last_error": self._last_action_error,
                "data_status": f"READY ({count} bars)" if count else "NO_DATA",
                "message": self._last_action_error,
                "tone": "error",
                **self._restore_fields(),
                "plot_revision": self._plot_revision,
                "plots_unchanged": False,
            }
            self._last_action_error = ""
            self._invalidate_cache()
            return {
                "indicators": indicators_map,
                "indicator_rows": indicator_rows,
                "removed_indicators": removed,
                "indicator_params": indicator_params,
                "strategy_manifests": [m.to_dict() for m in manifests],
                "strategy_markers": [],
                "strategy_rays": [],
                "strategy_lines": [],
                "strategy_text": [],
                "plot_segments": [],
                "markers": [],
                "strategy_status": status_payload,
                "run_record": None,
                "plot_revision": self._plot_revision,
                "plots_unchanged": False,
            }

        if not strategy_ids:
            self._bus.clear()
            self._last_status = STRATEGY_NOT_SELECTED
            status_payload = {
                "visible": bool(self._unavailable),
                "strategy": "",
                "strategy_id": "",
                "symbol": clean_sym,
                "timeframe": clean_tf,
                "runtime_status": UNAVAILABLE if self._unavailable else STRATEGY_NOT_SELECTED,
                "events_generated": 0,
                "events_rendered": 0,
                "last_event_time": "",
                "last_error": "",
                "data_status": f"READY ({count} bars)" if count else "NO_DATA",
                "message": "",
                "tone": "warn" if self._unavailable else "info",
                **self._restore_fields(),
                "plot_revision": self._plot_revision,
                "plots_unchanged": False,
            }
            self._invalidate_cache()
            return {
                "indicators": indicators_map,
                "indicator_rows": indicator_rows,
                "removed_indicators": removed,
                "indicator_params": indicator_params,
                "strategy_manifests": [m.to_dict() for m in manifests],
                "strategy_markers": [],
                "strategy_rays": [],
                "strategy_lines": [],
                "strategy_text": [],
                "plot_segments": [],
                "markers": [],
                "strategy_status": status_payload,
                "run_record": None,
                "plot_revision": self._plot_revision,
                "plots_unchanged": False,
            }

        params_sig = hashlib.sha256(
            json.dumps(
                {
                    "ids": strategy_ids,
                    "visible": {sid: bool(self._visible.get(sid, True)) for sid in strategy_ids},
                    "overrides": {sid: self._param_overrides.get(sid, {}) for sid in strategy_ids},
                },
                sort_keys=True,
                default=str,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()[:16]
        data_sig = hashlib.sha256(f"{clean_sym}|{clean_tf}|{identity}".encode()).hexdigest()[:12]
        use_full_backtest = (
            bool(bars) and bool(backtest_bars) and len(backtest_bars or ()) > len(bars)
        )
        eval_bars: Sequence[Bar] = backtest_bars if (use_full_backtest and backtest_bars) else bars
        if use_full_backtest:
            eval_digest = self._fast_eval_digest(eval_bars)
            eval_identity = f"{eval_digest}|{bars_revision or ''}"
            eval_data_sig = hashlib.sha256(
                f"{clean_sym}|{clean_tf}|{eval_identity}".encode()
            ).hexdigest()[:12]
        else:
            eval_digest = self._fast_eval_digest(eval_bars) if eval_bars else "0"
            eval_data_sig = data_sig
        cache_key = (
            *strategy_ids,
            clean_sym.upper(),
            clean_tf.lower(),
            params_sig,
            data_sig,
            eval_data_sig,
        )
        eval_key = (
            *strategy_ids,
            clean_sym.upper(),
            clean_tf.lower(),
            params_sig,
            eval_data_sig,
        )
        visible_key = (visible_start, visible_end)

        cached = self._overlay_lru.get(cache_key)
        if cached is None and not bars:
            # Viewport-only calls omit `bars`/`backtest_bars`: match chart series key.
            chart_prefix = cache_key[:-1]
            cached = next(
                (e for e in reversed(self._overlay_lru.values()) if e.key[:-1] == chart_prefix),
                None,
            )
            if cached is not None:
                cache_key = cached.key
        if cached is not None:
            self._overlay_lru.move_to_end(cache_key)
            self._overlay_cache = cached
        elif self._overlay_cache is not None and (
            self._overlay_cache.key == cache_key
            or (not bars and self._overlay_cache.key[:-1] == cache_key[:-1])
        ):
            cached = self._overlay_cache
        if cached is not None and (
            cached.key == cache_key or (not bars and cached.key[:-1] == cache_key[:-1])
        ):
            self._l1_hits += 1
            if cached.visible == visible_key:
                payload = dict(cached.payload)
                payload["indicators"] = indicators_map
                payload["indicator_rows"] = indicator_rows
                payload["indicator_params"] = indicator_params
                payload["removed_indicators"] = removed
                payload["plot_revision"] = cached.plot_revision
                payload["plots_unchanged"] = True
                status = dict(payload.get("strategy_status") or {})
                status.update(self._restore_fields())
                status["plot_revision"] = cached.plot_revision
                status["plots_unchanged"] = True
                payload["strategy_status"] = status
                return payload

            # Viewport-only: recompile the cached events, never rerun logic.
            compiled = self._compiler.compile(
                cached.events,
                visible_start=visible_start,
                visible_end=visible_end,
                total_bars=count,
            )
            last_err = ""
            for res in cached.run_results:
                if res.last_error:
                    last_err = res.last_error
            last_record = next(
                (
                    res.run_record
                    for res in reversed(cached.run_results)
                    if res.run_record is not None
                ),
                None,
            )
            payload, output_sig = self._payload_from_compiled(
                compiled=compiled,
                events=cached.events,
                run_results=cached.run_results,
                indicators_map=indicators_map,
                indicator_rows=indicator_rows,
                indicator_params=indicator_params,
                manifests=manifests,
                active_names=active_names,
                removed=removed,
                bars=bars,
                clean_sym=clean_sym,
                clean_tf=clean_tf,
                last_err=last_err,
                last_record=last_record,
            )
            if output_sig == cached.output_sig:
                revision = cached.plot_revision
                unchanged = True
            else:
                self._plot_revision += 1
                revision = self._plot_revision
                unchanged = False
            payload["plot_revision"] = revision
            payload["plots_unchanged"] = unchanged
            status = dict(payload["strategy_status"])
            status["plot_revision"] = revision
            status["plots_unchanged"] = unchanged
            payload["strategy_status"] = status
            self._store_overlay_cache(
                _OverlayCache(
                    key=cache_key,
                    visible=visible_key,
                    events=cached.events,
                    run_results=cached.run_results,
                    output_sig=output_sig,
                    plot_revision=revision,
                    payload=payload,
                    eval_key=cached.eval_key,
                    eval_events=cached.eval_events,
                    eval_bars_ref=cached.eval_bars_ref,
                )
            )
            return payload

        self._l1_misses += 1
        # L2 persistent derived cache lookup (restart-safe, pure JSON + SHA-256).
        l2_key: BacktestCacheKey | None = None
        if self._persistent_cache is not None and self._persistent_cache.enabled and eval_bars:
            impl_hash = _strategy_source_hash(strategy_ids, reg)
            strat_ver = ",".join(
                str(getattr(reg.get(sid), "version", "1.0")) for sid in strategy_ids
            )
            bar_range_key = f"{len(eval_bars)}|{eval_bars[0].timestamp}|{eval_bars[-1].timestamp}"
            chart_range_key = (
                f"{count}|{date_range[0]}|{date_range[1]}|{visible_start}|{visible_end}"
            )
            l2_key = BacktestCacheKey(
                exchange="NSE",
                symbol=clean_sym.upper(),
                timeframe=clean_tf.lower(),
                strategy_id=",".join(strategy_ids),
                strategy_version=strat_ver,
                strategy_impl_hash=impl_hash,
                params_hash=params_sig,
                bar_range_key=bar_range_key,
                data_digest=eval_digest,
                chart_range_key=chart_range_key,
            )
            l2_hit = self._persistent_cache.get(l2_key)
            if l2_hit is not None:
                self._l2_hits += 1
                self._plot_revision += 1
                payload = dict(l2_hit)
                payload["indicators"] = indicators_map
                payload["indicator_rows"] = indicator_rows
                payload["indicator_params"] = indicator_params
                payload["removed_indicators"] = removed
                payload["plot_revision"] = self._plot_revision
                payload["plots_unchanged"] = False
                status = dict(payload.get("strategy_status") or {})
                status.update(self._restore_fields())
                status["plot_revision"] = self._plot_revision
                status["plots_unchanged"] = False
                payload["strategy_status"] = status
                return payload

        # Execute each visible active strategy on the full eligible dataset (or
        # reuse cached full-history execution when only the chart window grew).
        cached_eval = next(
            (
                entry
                for entry in reversed(self._overlay_lru.values())
                if entry.eval_key == eval_key and entry.run_results
            ),
            None,
        )
        if (
            cached_eval is None
            and cached is not None
            and cached.eval_key == eval_key
            and cached.run_results
        ):
            cached_eval = cached
        last_err = self._last_action_error
        self._last_action_error = ""
        if cached_eval is not None:
            run_results = list(cached_eval.run_results)
            raw_eval_events = cached_eval.eval_events
            last_record = next(
                (res.run_record for res in reversed(run_results) if res.run_record is not None),
                None,
            )
            for res in run_results:
                if res.last_error:
                    last_err = res.last_error
        else:
            visible_events: list[PlotEvent] = []
            run_results = []
            last_record = None
            for sid in strategy_ids:
                if not self._visible.get(sid, True):
                    continue
                res = runtime.run(
                    sid,
                    clean_sym,
                    clean_tf,
                    eval_bars,
                    param_overrides=self._param_overrides.get(sid),
                    visible_start=None if use_full_backtest else visible_start,
                    visible_end=None if use_full_backtest else visible_end,
                    bus=None,
                    compiler=self._compiler,
                    compile_output=not use_full_backtest,
                    precomputed_data_hash=eval_digest,
                )
                run_results.append(res)
                if res.run_record is not None:
                    last_record = res.run_record
                if res.last_error:
                    last_err = res.last_error
                visible_events.extend(res.events)
            raw_eval_events = tuple(visible_events)

        chart_events = (
            _reindex_events_for_chart(raw_eval_events, eval_bars, bars)
            if use_full_backtest
            else raw_eval_events
        )
        # Single-strategy events were already validated by runtime.run(); only
        # re-run the service bus when merging multiple strategies or handling errors.
        if len(run_results) == 1 and not last_err:
            collected = chart_events
            compiled = (
                run_results[0].compiled
                if (not use_full_backtest and run_results[0].compiled.rendered_event_count >= 0)
                else self._compiler.compile(
                    collected,
                    visible_start=visible_start,
                    visible_end=visible_end,
                    total_bars=count,
                )
            )
        else:
            self._bus.clear()
            self._bus.set_context(
                symbol=clean_sym,
                timeframe=clean_tf,
                strategy_id=",".join(strategy_ids),
                date_range=date_range,
            )
            bar_timestamps = tuple(b.timestamp for b in bars) if bars else None
            collected = self._bus.collect(
                list(chart_events),
                symbol=clean_sym,
                timeframe=clean_tf,
                strategy_id=",".join(strategy_ids),
                date_range=date_range,
                bar_timestamps=bar_timestamps,
                strict=False,
            )
            if self._bus.errors:
                last_err = self._bus.errors[-1]
            compiled = self._compiler.compile(
                collected,
                visible_start=visible_start,
                visible_end=visible_end,
                total_bars=count,
            )

        payload, output_sig = self._payload_from_compiled(
            compiled=compiled,
            events=collected,
            run_results=run_results,
            indicators_map=indicators_map,
            indicator_rows=indicator_rows,
            indicator_params=indicator_params,
            manifests=manifests,
            active_names=active_names,
            removed=removed,
            bars=bars,
            clean_sym=clean_sym,
            clean_tf=clean_tf,
            last_err=last_err,
            last_record=last_record,
        )
        if cached is not None and output_sig == cached.output_sig:
            revision = cached.plot_revision
            unchanged = True
        else:
            self._plot_revision += 1
            revision = self._plot_revision
            unchanged = False
        payload["plot_revision"] = revision
        payload["plots_unchanged"] = unchanged
        status = dict(payload["strategy_status"])
        status["plot_revision"] = revision
        status["plots_unchanged"] = unchanged
        payload["strategy_status"] = status
        if last_record is not None:
            self._last_run_record = last_record
        if l2_key is not None and self._persistent_cache is not None and not last_err:
            self._persistent_cache.put(l2_key, payload)
        self._store_overlay_cache(
            _OverlayCache(
                key=cache_key,
                visible=visible_key,
                events=collected,
                run_results=tuple(run_results),
                output_sig=output_sig,
                plot_revision=revision,
                payload=payload,
                eval_key=eval_key,
                eval_events=raw_eval_events,
                eval_bars_ref=eval_bars if isinstance(eval_bars, tuple) else tuple(eval_bars),
            )
        )
        return payload


__all__ = [
    "MarketStrategyService",
    "ParsedIndicatorCommand",
    "READY",
    "RESTORE_ERROR",
    "RESTORING",
    "UNAVAILABLE",
    "parse_indicator_command",
]
