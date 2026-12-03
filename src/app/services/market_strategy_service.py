"""MarketStrategyService — read-only indicator/strategy plot coordinator for MARKET.

Routes ``indicator:*`` commands cleanly through one central dispatcher, drives
``MarketStrategyRuntime`` over canonical ``MarketDataService`` candles, manages
active strategy visibility and parameter overrides in memory, and compiles
universal ``PlotEvent`` overlays + compact status metadata for MARKET snapshots.

Strictly read-only: never touches broker, order, risk, LIVE, or disk files.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from market import Bar
from strategy.manifest import StrategyManifest
from strategy.market_runtime import (
    PLOT_ERROR,
    PLOTS_RENDERED,
    STRATEGY_ERROR,
    STRATEGY_NOT_SELECTED,
    TIMEFRAME_UNSUPPORTED,
    MarketPlotRunRecord,
    MarketStrategyRunResult,
    MarketStrategyRuntime,
)
from strategy.models.parameters import ParameterSpec, StrategyParameters
from strategy.models.plot_event import PlotEvent
from strategy.plot_bus import CompiledPlotOutput, PlotCompiler, PlotEventBus
from strategy.registry import StrategyRegistry, StrategyRegistryError, get_strategy_registry


@dataclass(frozen=True)
class ParsedIndicatorCommand:
    """Normalized form of an ``indicator:*`` dispatch wire."""

    op: str
    target: str = ""
    payload: str = ""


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
    if status in (STRATEGY_ERROR, PLOT_ERROR, TIMEFRAME_UNSUPPORTED):
        return "error"
    if status in ("NO_EVENTS", "WARMING_UP", "DATA_LOADING"):
        return "warn"
    return "info"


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
        self._removed_names: list[str] = []
        self._last_selected_id: str = ""
        self._last_action_error: str = ""
        self._last_series_key: tuple[str, str, str] = ("", "", "")
        self._last_run_record: MarketPlotRunRecord | None = None
        self._last_status: str = STRATEGY_NOT_SELECTED

    def _get_registry(self, strategy_dir: str | None = None) -> StrategyRegistry:
        if self._injected_registry is not None:
            return self._injected_registry
        target_dir = strategy_dir or self._strategy_dir
        return get_strategy_registry(target_dir)

    def _get_runtime(self, registry: StrategyRegistry) -> MarketStrategyRuntime:
        if self._runtime is not None:
            return self._runtime
        return MarketStrategyRuntime(registry=registry)

    def reset(self) -> None:
        """Reset all in-memory MARKET indicator state cleanly."""
        self._active_ids.clear()
        self._visible.clear()
        self._param_overrides.clear()
        self._removed_names.clear()
        self._last_selected_id = ""
        self._last_action_error = ""
        self._last_series_key = ("", "", "")
        self._last_run_record = None
        self._last_status = STRATEGY_NOT_SELECTED
        self._bus.clear()

    def active_strategy_ids(self) -> tuple[str, ...]:
        """Currently attached strategy IDs in display order."""
        return tuple(self._active_ids)

    def is_visible(self, strategy_id: str) -> bool:
        """Whether `strategy_id` is currently enabled for plotting."""
        if strategy_id in self._visible:
            return bool(self._visible[strategy_id])
        try:
            sid = self._get_registry().get(strategy_id).id
        except StrategyRegistryError:
            return False
        return bool(self._visible.get(sid, False))

    def last_run_record(self) -> MarketPlotRunRecord | None:
        return self._last_run_record

    def list_manifests(self, strategy_dir: str | None = None) -> tuple[StrategyManifest, ...]:
        """Discover strategies through StrategyRegistry (never hardcoded UI names)."""
        reg = self._get_registry(strategy_dir)
        return reg.market_manifests()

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
        self._last_action_error = ""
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
                    defn = reg.get(sid)
                    self._mark_removed(defn.name)
                except StrategyRegistryError:
                    pass
                self._mark_removed(sid)
            self._active_ids.clear()
            self._visible.clear()
            self._last_selected_id = ""
            self._bus.clear()
            self._last_status = STRATEGY_NOT_SELECTED
            return True, "Cleared strategy plots."

        target = parsed.target
        if not target:
            err = f"Indicator command {command!r} requires a strategy id or name."
            self._last_action_error = err
            self._last_status = STRATEGY_ERROR
            return False, err

        reg = self._get_registry(strategy_dir)
        try:
            defn = reg.get(target)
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
            self._visible[sid] = True
            self._last_selected_id = sid
            self._removed_names = [
                n for n in self._removed_names if n.lower() not in (defn.name.lower(), sid.lower())
            ]
            return True, defn.name

        if op in ("remove", "rm"):
            if sid in self._active_ids:
                self._active_ids.remove(sid)
            self._visible.pop(sid, None)
            self._mark_removed(defn.name)
            self._mark_removed(sid)
            if self._last_selected_id == sid:
                self._last_selected_id = self._active_ids[-1] if self._active_ids else ""
            if not self._active_ids:
                self._bus.clear()
                self._last_status = STRATEGY_NOT_SELECTED
            return True, defn.name

        if op in ("toggle", "vis"):
            if sid not in self._active_ids:
                self._active_ids.append(sid)
                self._visible[sid] = True
            else:
                self._visible[sid] = not self._visible.get(sid, True)
            self._last_selected_id = sid
            return True, defn.name

        if op == "show":
            if sid not in self._active_ids:
                self._active_ids.append(sid)
            self._visible[sid] = True
            self._last_selected_id = sid
            self._removed_names = [
                n for n in self._removed_names if n.lower() not in (defn.name.lower(), sid.lower())
            ]
            return True, defn.name

        if op == "hide":
            if sid in self._active_ids:
                self._visible[sid] = False
                self._last_selected_id = sid
            return True, defn.name

        if op == "params":
            try:
                raw_obj = json.loads(parsed.payload or "{}")
                if not isinstance(raw_obj, dict):
                    raise ValueError("parameters payload must be a JSON object")
                specs = reg.param_specs(defn.kind)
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
                self._visible[sid] = True
            self._last_selected_id = sid
            return True, defn.name

        if op == "clear-params":
            self._param_overrides.pop(sid, None)
            self._last_selected_id = sid
            return True, defn.name

        err = f"Unsupported indicator command {op!r} in {command!r}"
        self._last_action_error = err
        self._last_status = STRATEGY_ERROR
        return False, err

    def _mark_removed(self, name: str) -> None:
        clean = str(name or "").strip()
        if clean and clean not in self._removed_names:
            self._removed_names.append(clean)

    def build_overlay(
        self,
        *,
        symbol: str,
        timeframe: str,
        bars: Sequence[Bar],
        strategy_dir: str | None = None,
        visible_start: int | None = None,
        visible_end: int | None = None,
    ) -> dict[str, Any]:
        """Execute active strategies read-only and compile MARKET snapshot overlays."""
        reg = self._get_registry(strategy_dir)
        manifests = reg.market_manifests()
        runtime = self._get_runtime(reg)

        clean_sym = str(symbol or "").strip()
        clean_tf = str(timeframe or "").strip()
        date_range = (str(bars[0].timestamp), str(bars[-1].timestamp)) if bars else ("", "")
        bar_sig = hashlib.sha256(
            f"{clean_sym}|{clean_tf}|{len(bars)}|{date_range[0]}|{date_range[1]}".encode()
        ).hexdigest()[:12]
        series_key = (clean_sym.upper(), clean_tf.lower(), bar_sig)
        if series_key != self._last_series_key:
            self._bus.clear()
            self._last_series_key = series_key

        indicators_map: dict[str, bool] = {}
        indicator_params: dict[str, list[dict[str, Any]]] = {}
        active_names: list[str] = []
        valid_active_ids: list[str] = []

        for sid in list(self._active_ids):
            try:
                defn = reg.get(sid)
            except StrategyRegistryError:
                self._mark_removed(sid)
                continue
            valid_active_ids.append(sid)
            vis = bool(self._visible.get(sid, True))
            indicators_map[defn.name] = vis
            active_names.append(defn.name)
            try:
                specs = reg.param_specs(defn.kind)
                rows = _param_spec_rows(specs, self._param_overrides.get(sid))
                if rows:
                    indicator_params[defn.name] = rows
            except Exception:
                pass
        self._active_ids = valid_active_ids

        removed = list(self._removed_names)
        self._removed_names.clear()

        if self._last_action_error and not self._active_ids:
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
                "data_status": f"READY ({len(bars)} bars)" if bars else "NO_DATA",
                "message": self._last_action_error,
                "tone": "error",
            }
            self._last_action_error = ""
            return {
                "indicators": indicators_map,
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
            }

        if not self._active_ids:
            self._bus.clear()
            self._last_status = STRATEGY_NOT_SELECTED
            status_payload = {
                "visible": False,
                "strategy": "",
                "strategy_id": "",
                "symbol": clean_sym,
                "timeframe": clean_tf,
                "runtime_status": STRATEGY_NOT_SELECTED,
                "events_generated": 0,
                "events_rendered": 0,
                "last_event_time": "",
                "last_error": "",
                "data_status": f"READY ({len(bars)} bars)" if bars else "NO_DATA",
                "message": "",
                "tone": "info",
            }
            return {
                "indicators": {},
                "removed_indicators": removed,
                "indicator_params": {},
                "strategy_manifests": [m.to_dict() for m in manifests],
                "strategy_markers": [],
                "strategy_rays": [],
                "strategy_lines": [],
                "strategy_text": [],
                "plot_segments": [],
                "markers": [],
                "strategy_status": status_payload,
                "run_record": None,
            }

        # Execute each visible active strategy and merge PlotEvents deterministically.
        self._bus.clear()
        self._bus.set_context(
            symbol=clean_sym,
            timeframe=clean_tf,
            strategy_id=",".join(self._active_ids),
            date_range=date_range,
        )

        visible_events: list[PlotEvent] = []
        run_results: list[MarketStrategyRunResult] = []
        last_record: MarketPlotRunRecord | None = None
        last_err = self._last_action_error
        self._last_action_error = ""

        for sid in self._active_ids:
            if not self._visible.get(sid, True):
                continue
            res = runtime.run(
                sid,
                clean_sym,
                clean_tf,
                bars,
                param_overrides=self._param_overrides.get(sid),
                visible_start=visible_start,
                visible_end=visible_end,
                bus=PlotEventBus(),
                compiler=self._compiler,
            )
            run_results.append(res)
            if res.run_record is not None:
                last_record = res.run_record
            if res.last_error:
                last_err = res.last_error
            visible_events.extend(res.events)

        bar_timestamps = tuple(b.timestamp for b in bars) if bars else None
        collected = self._bus.collect(
            visible_events,
            symbol=clean_sym,
            timeframe=clean_tf,
            strategy_id=",".join(self._active_ids),
            date_range=date_range,
            bar_timestamps=bar_timestamps,
            strict=False,
        )
        if self._bus.errors:
            last_err = self._bus.errors[-1]
        compiled: CompiledPlotOutput = self._compiler.compile(
            collected,
            visible_start=visible_start,
            visible_end=visible_end,
            total_bars=len(bars),
        )

        # Pick primary status summary (single compact strip, never duplicates).
        if not run_results:
            # Active strategies are all hidden (visibility toggled off).
            primary_name = ", ".join(active_names)
            primary_id = self._last_selected_id or self._active_ids[0]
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

        if last_record is not None:
            self._last_run_record = last_record
        self._last_status = runtime_status

        status_payload = {
            "visible": True,
            "strategy": primary_name,
            "strategy_id": primary_id,
            "symbol": clean_sym,
            "timeframe": clean_tf,
            "runtime_status": runtime_status,
            "events_generated": len(collected),
            "events_rendered": compiled.rendered_event_count,
            "last_event_time": last_event_time,
            "last_error": last_err,
            "data_status": data_status,
            "message": message,
            "tone": _status_tone(runtime_status),
        }

        return {
            "indicators": indicators_map,
            "removed_indicators": removed,
            "indicator_params": indicator_params,
            "strategy_manifests": [m.to_dict() for m in manifests],
            "strategy_markers": compiled.strategy_markers,
            "strategy_rays": compiled.strategy_rays,
            "strategy_lines": compiled.strategy_lines,
            "strategy_text": compiled.strategy_text,
            "plot_segments": compiled.plot_segments,
            "markers": compiled.markers,
            "strategy_status": status_payload,
            "run_record": last_record.to_dict() if last_record is not None else None,
        }


__all__ = [
    "MarketStrategyService",
    "ParsedIndicatorCommand",
    "parse_indicator_command",
]
