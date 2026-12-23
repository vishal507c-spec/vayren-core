"""PlotEventBus and PlotCompiler — generic collector, validator, deduplicator, and compiler.

Converts universal strategy-owned ``PlotEvent`` objects into the existing
MARKET snapshot payload shapes (``strategy_markers``, ``strategy_rays``,
``strategy_lines``, ``strategy_text``, ``plot_segments``, ``markers``) without
strategy-specific UI logic or a second renderer.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from strategy.models.plot_event import (
    PLOT_EVENT_SCHEMA_VERSION,
    SUPPORTED_EVENT_KINDS,
    PlotEvent,
    PlotLifecycle,
    PlotType,
    PlotValidationError,
    RenderLayer,
)

SEMANTIC_STYLE_SPECS: dict[str, dict[str, Any]] = {
    "entry_buy": {"color": 2, "layer": 60, "order": 0, "default_marker": "UP_ARROW"},
    "entry_sell": {"color": 3, "layer": 60, "order": 1, "default_marker": "DOWN_ARROW"},
    "exit_time": {"color": 5, "layer": 60, "order": 2, "default_marker": "DIAMOND"},
    "exit_eod": {"color": 4, "layer": 60, "order": 3, "default_marker": "TRIANGLE_BLUE"},
    "exit_sl": {"color": 3, "layer": 60, "order": 6, "default_marker": "DIAMOND"},
    "exit_tp": {"color": 2, "layer": 60, "order": 7, "default_marker": "DIAMOND"},
    "no_trade": {"color": 1, "layer": 60, "order": 4, "default_marker": "CIRCLE_X"},
    "invalidation": {"color": 3, "layer": 60, "order": 5, "default_marker": "CIRCLE_X"},
    "reference_high": {"color": 3, "layer": 30, "order": 0},
    "reference_low": {"color": 2, "layer": 30, "order": 1},
    "stop": {"color": 3, "layer": 40, "order": 0},
    "signal": {"color": 4, "layer": 60, "order": 0, "default_marker": "DIAMOND"},
    "zone": {"color": 4, "layer": 10, "order": 0},
    "text": {"color": 0, "layer": 70, "order": 0},
    "line": {"color": 4, "layer": 30, "order": 2},
}

_MARKER_KIND_COLOR: dict[str, int] = {
    "UP_ARROW": 2,
    "DOWN_ARROW": 3,
    "CIRCLE": 4,
    "CIRCLE_X": 1,
    "SQUARE": 1,
    "DIAMOND": 5,
    "TRIANGLE_UP": 2,
    "TRIANGLE_DOWN": 3,
    "TRIANGLE_BLUE": 4,
    "DOT": 6,
}


def _style_for_event(event: PlotEvent) -> dict[str, Any]:
    """Read-only semantic style lookup without per-event dict copying."""
    style_key = event.semantic_style.strip().lower() if event.semantic_style else ""
    if style_key in SEMANTIC_STYLE_SPECS:
        return SEMANTIC_STYLE_SPECS[style_key]
    if event.event_kind == "SIGNAL":
        return SEMANTIC_STYLE_SPECS["signal"]
    if event.event_kind == "TEXT":
        return SEMANTIC_STYLE_SPECS["text"]
    if event.event_kind == "ZONE":
        return SEMANTIC_STYLE_SPECS["zone"]
    if event.marker_type is not None:
        return {
            "color": _MARKER_KIND_COLOR.get(event.marker_type.value, 2),
            "layer": event.layer.value if event.layer is not None else RenderLayer.MARKER.value,
            "order": 0,
            "default_marker": event.marker_type.value,
        }
    return {
        "color": 4 if event.event_kind in ("RAY", "LINE") else 0,
        "layer": event.layer.value if event.layer is not None else RenderLayer.REF_LINE.value,
        "order": 0,
    }


def resolve_semantic_style(event: PlotEvent) -> dict[str, Any]:
    """Map semantic style (or fallback plot kind) to UI palette/layer metadata."""
    return dict(_style_for_event(event))


def _parse_iso_timestamp(stamp: object) -> datetime | None:
    if not isinstance(stamp, str) or not stamp:
        return None
    text = stamp if (stamp[0] != " " and stamp[-1] != " ") else stamp.strip()
    if not text:
        return None
    if len(text) == 19 and text[4] == "-" and text[7] == "-" and text[13] == ":":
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


def _normalize_symbol(symbol: str) -> str:
    return str(symbol or "").strip().upper()


def _normalize_timeframe(timeframe: str) -> str:
    return str(timeframe or "").strip().lower()


def _validate_price_value(value: float | None, field_name: str, *, required: bool = False) -> None:
    if value is None:
        if required:
            raise PlotValidationError(f"{field_name} is required and cannot be None")
        return
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PlotValidationError(f"{field_name} must be numeric, got {value!r}")
    numeric = float(value)
    if not math.isfinite(numeric) or numeric < 0.0:
        raise PlotValidationError(f"{field_name} must be finite and >= 0, got {value!r}")


@dataclass(frozen=True, slots=True)
class BusContext:
    """Active chart identity — changing any field clears old PlotEvents."""

    symbol: str = ""
    timeframe: str = ""
    strategy_id: str = ""
    date_range: tuple[str, str] = ("", "")


@dataclass(frozen=True)
class CompiledPlotOutput:
    """Universal compiled representation targeting existing MARKET snapshot fields."""

    strategy_markers: list[dict[str, Any]]
    strategy_rays: list[dict[str, Any]]
    strategy_lines: list[dict[str, Any]]
    strategy_text: list[dict[str, Any]]
    plot_segments: list[dict[str, Any]]
    markers: list[dict[str, Any]]
    rendered_event_count: int = 0
    last_event_time: str = ""


class PlotEventBus:
    """Strategy-agnostic PlotEvent store with validation and deduplication."""

    def __init__(self) -> None:
        self._context = BusContext()
        self._events: dict[str, PlotEvent] = {}
        self._insertion_order: list[str] = []
        self._errors: list[str] = []
        self._duplicates_removed: int = 0

    @property
    def context(self) -> BusContext:
        return self._context

    @property
    def errors(self) -> tuple[str, ...]:
        return tuple(self._errors)

    @property
    def duplicates_removed(self) -> int:
        return self._duplicates_removed

    def clear(self) -> None:
        """Clear all stored events, errors, and duplicate counters."""
        self._events.clear()
        self._insertion_order.clear()
        self._errors.clear()
        self._duplicates_removed = 0

    def set_context(
        self,
        *,
        symbol: str | None = None,
        timeframe: str | None = None,
        strategy_id: str | None = None,
        date_range: tuple[str, str] | None = None,
    ) -> bool:
        """Update chart context; returns True and clears events when context changes."""
        next_ctx = BusContext(
            symbol=_normalize_symbol(symbol) if symbol is not None else self._context.symbol,
            timeframe=(
                _normalize_timeframe(timeframe)
                if timeframe is not None
                else self._context.timeframe
            ),
            strategy_id=(
                str(strategy_id).strip().lower()
                if strategy_id is not None
                else self._context.strategy_id
            ),
            date_range=date_range if date_range is not None else self._context.date_range,
        )
        if next_ctx != self._context:
            self.clear()
            self._context = next_ctx
            return True
        return False

    def validate_event(
        self,
        event: PlotEvent,
        *,
        expected_symbol: str = "",
        expected_timeframe: str = "",
        bar_timestamps: Sequence[str] | None = None,
    ) -> None:
        """Validate schema, symbol, timeframe, timestamps, and prices (fail closed)."""
        if not isinstance(event, PlotEvent):
            raise PlotValidationError(f"expected PlotEvent, got {type(event).__name__}")
        if event.schema_version != PLOT_EVENT_SCHEMA_VERSION:
            raise PlotValidationError(
                f"unsupported schema_version {event.schema_version!r} "
                f"(expected {PLOT_EVENT_SCHEMA_VERSION!r})"
            )
        if event.event_kind not in SUPPORTED_EVENT_KINDS:
            raise PlotValidationError(f"unsupported event_kind {event.event_kind!r}")

        exp_sym = _normalize_symbol(expected_symbol or self._context.symbol)
        evt_sym = _normalize_symbol(event.symbol)
        if exp_sym and evt_sym and evt_sym != exp_sym:
            raise PlotValidationError(
                f"PlotEvent {event.event_id} symbol {event.symbol!r} != expected {exp_sym!r}"
            )
        if exp_sym and not evt_sym:
            raise PlotValidationError(f"PlotEvent {event.event_id} missing required symbol")

        exp_tf = _normalize_timeframe(expected_timeframe or self._context.timeframe)
        evt_tf = _normalize_timeframe(event.timeframe)
        if exp_tf and evt_tf and evt_tf != exp_tf:
            raise PlotValidationError(
                f"PlotEvent {event.event_id} timeframe {event.timeframe!r} != expected {exp_tf!r}"
            )
        if exp_tf and not evt_tf:
            raise PlotValidationError(f"PlotEvent {event.event_id} missing required timeframe")

        if event.timestamp is not None and _parse_iso_timestamp(event.timestamp) is None:
            raise PlotValidationError(
                f"PlotEvent {event.event_id} invalid timestamp {event.timestamp!r}"
            )

        _validate_price_value(event.price, "price", required=event.event_kind != "VERTICAL_MARK")
        _validate_price_value(event.start_price, "start_price", required=False)
        _validate_price_value(event.end_price, "end_price", required=False)
        _validate_price_value(event.price2, "price2", required=False)

        if bar_timestamps is not None and bar_timestamps:
            anchor = event.anchor_bar
            if anchor < 0 or anchor >= len(bar_timestamps):
                raise PlotValidationError(
                    f"PlotEvent {event.event_id} anchor_bar {anchor} "
                    f"outside [0..{len(bar_timestamps) - 1}]"
                )
            if event.end_bar is not None and (
                event.end_bar < 0 or event.end_bar >= len(bar_timestamps)
            ):
                raise PlotValidationError(
                    f"PlotEvent {event.event_id} end_bar {event.end_bar} outside bar range"
                )
            expected_ts = bar_timestamps[anchor]
            if event.timestamp and expected_ts:
                # Exact string match avoids three datetime parses per event on the hot path.
                if event.timestamp == expected_ts:
                    anchor_match = True
                    end_match = False
                elif (
                    event.end_bar is not None
                    and 0 <= event.end_bar < len(bar_timestamps)
                    and event.timestamp == bar_timestamps[event.end_bar]
                ):
                    anchor_match = False
                    end_match = True
                else:
                    dt_evt = _parse_iso_timestamp(event.timestamp)
                    dt_bar = _parse_iso_timestamp(expected_ts)
                    end_match = False
                    if event.end_bar is not None and 0 <= event.end_bar < len(bar_timestamps):
                        dt_end = _parse_iso_timestamp(bar_timestamps[event.end_bar])
                        if dt_evt is not None and dt_end is not None:
                            end_match = dt_evt.replace(tzinfo=None) == dt_end.replace(tzinfo=None)
                    anchor_match = (
                        dt_evt is not None
                        and dt_bar is not None
                        and dt_evt.replace(tzinfo=None) == dt_bar.replace(tzinfo=None)
                    )
                if not anchor_match and not end_match:
                    raise PlotValidationError(
                        f"PlotEvent {event.event_id} timestamp {event.timestamp!r} "
                        f"does not align with bar {anchor} ({expected_ts!r})"
                    )

    def add(
        self,
        event: PlotEvent,
        *,
        expected_symbol: str = "",
        expected_timeframe: str = "",
        bar_timestamps: Sequence[str] | None = None,
    ) -> bool:
        """Add one validated event; returns True if inserted/updated, False if deduplicated."""
        self.validate_event(
            event,
            expected_symbol=expected_symbol,
            expected_timeframe=expected_timeframe,
            bar_timestamps=bar_timestamps,
        )
        existing = self._events.get(event.event_id)
        if existing is not None:
            if event.version <= existing.version:
                self._duplicates_removed += 1
                return False
            self._events[event.event_id] = event
            return True
        self._events[event.event_id] = event
        self._insertion_order.append(event.event_id)
        return True

    def update(
        self,
        event: PlotEvent,
        *,
        expected_symbol: str = "",
        expected_timeframe: str = "",
        bar_timestamps: Sequence[str] | None = None,
    ) -> bool:
        """Update an existing PlotEvent or insert when new."""
        self.validate_event(
            event,
            expected_symbol=expected_symbol,
            expected_timeframe=expected_timeframe,
            bar_timestamps=bar_timestamps,
        )
        existed = event.event_id in self._events
        self._events[event.event_id] = event
        if not existed:
            self._insertion_order.append(event.event_id)
        return True

    def remove(self, event_id: str) -> bool:
        """Remove one event by ``event_id``; returns True when present."""
        key = str(event_id or "")
        if key not in self._events:
            return False
        del self._events[key]
        self._insertion_order = [eid for eid in self._insertion_order if eid != key]
        return True

    def collect(
        self,
        events: Iterable[PlotEvent],
        *,
        symbol: str = "",
        timeframe: str = "",
        strategy_id: str = "",
        date_range: tuple[str, str] | None = None,
        bar_timestamps: Sequence[str] | None = None,
        strict: bool = False,
    ) -> tuple[PlotEvent, ...]:
        """Collect, validate, deduplicate, and order PlotEvents for the active context."""
        self.set_context(
            symbol=symbol if symbol else None,
            timeframe=timeframe if timeframe else None,
            strategy_id=strategy_id if strategy_id else None,
            date_range=date_range,
        )
        for event in events:
            try:
                self.add(
                    event,
                    expected_symbol=symbol,
                    expected_timeframe=timeframe,
                    bar_timestamps=bar_timestamps,
                )
            except PlotValidationError as exc:
                self._errors.append(str(exc))
                if strict:
                    raise
        return self.events()

    def events(self) -> tuple[PlotEvent, ...]:
        """All stored PlotEvents in deterministic order."""
        order_pos = {eid: idx for idx, eid in enumerate(self._insertion_order)}
        return tuple(
            sorted(
                self._events.values(),
                key=lambda evt: (
                    evt.anchor_bar,
                    evt.sequence_number,
                    evt.layer.value if evt.layer is not None else RenderLayer.MARKER.value,
                    order_pos.get(evt.event_id, 0),
                    evt.event_id,
                ),
            )
        )


class PlotCompiler:
    """Compiles generic ``PlotEvent`` objects into existing MARKET snapshot arrays."""

    @staticmethod
    def _visible_span(
        event: PlotEvent,
        total_bars: int | None,
    ) -> tuple[int, int]:
        first, last = event.covered_bars
        if event.plot_type == PlotType.RAY or event.event_kind == "RAY":
            start = event.start_bar if event.start_bar is not None else event.anchor_bar
            if event.extend_bars is not None:
                end = start + event.extend_bars - 1
            elif event.end_bar is not None and event.end_bar > start:
                end = event.end_bar
            elif total_bars is not None and total_bars > 0:
                end = max(start, total_bars - 1)
            else:
                end = start
            return (start, end)
        return (first, last)

    @staticmethod
    def _in_visible_range(
        span: tuple[int, int],
        visible_start: int | None,
        visible_end: int | None,
    ) -> bool:
        start, end = span
        if visible_start is not None and end < visible_start:
            return False
        return not (visible_end is not None and start > visible_end)

    def compile(
        self,
        events: Iterable[PlotEvent],
        *,
        visible_start: int | None = None,
        visible_end: int | None = None,
        total_bars: int | None = None,
        visible_owners: set[str] | None = None,
    ) -> CompiledPlotOutput:
        """Compile visible PlotEvents into snapshot overlay structures."""
        strategy_markers: list[dict[str, Any]] = []
        strategy_rays: list[dict[str, Any]] = []
        strategy_lines: list[dict[str, Any]] = []
        strategy_text: list[dict[str, Any]] = []
        plot_segments: list[dict[str, Any]] = []
        markers: list[dict[str, Any]] = []

        # Filter invisible/out-of-range events before sorting (avoids sorting 13k+ offscreen rows).
        visible_events: list[tuple[PlotEvent, str, tuple[int, int]]] = []
        for event in events:
            if not event.visibility or event.lifecycle in (
                PlotLifecycle.HIDDEN,
                PlotLifecycle.REMOVED,
            ):
                continue
            owner = event.source_strategy or event.strategy_id
            if visible_owners is not None and owner not in visible_owners:
                continue
            span = self._visible_span(event, total_bars)
            if not self._in_visible_range(span, visible_start, visible_end):
                continue
            visible_events.append((event, owner, span))

        visible_events.sort(
            key=lambda item: (
                item[0].anchor_bar,
                item[0].sequence_number,
                item[0].layer.value if item[0].layer is not None else RenderLayer.MARKER.value,
                item[0].event_id,
            )
        )
        rendered_count = 0
        last_event_time = ""

        for idx, (event, owner, span) in enumerate(visible_events):
            style = _style_for_event(event)
            layer_val = int(
                event.layer.value if event.layer is not None else style.get("layer", 60)
            )
            order_val = int(style.get("order", idx % 8))
            color_val = int(style.get("color", 0))
            rendered_count += 1
            if event.timestamp and (not last_event_time or event.timestamp > last_event_time):
                last_event_time = event.timestamp

            kind = event.event_kind
            if kind in ("MARKER", "SIGNAL"):
                bar_idx = event.anchor_bar
                price_val = float(event.price if event.price is not None else 0.0)
                glyph_kind = (
                    event.marker_type.value
                    if event.marker_type is not None
                    else str(style.get("default_marker", "UP_ARROW"))
                )
                label_text = event.text if event.text is not None else ""
                if kind == "SIGNAL" and not label_text and event.label:
                    label_text = event.label
                marker_row = {
                    "bar": bar_idx,
                    "price": price_val,
                    "kind": glyph_kind,
                    "text": label_text,
                    "layer": layer_val,
                    "order": order_val,
                    "owner": owner,
                    "semantic_style": event.semantic_style,
                    "event_id": event.event_id,
                }
                strategy_markers.append(marker_row)
                markers.append(
                    {
                        **marker_row,
                        "color": color_val,
                    }
                )
            elif kind == "RAY":
                start_bar = event.start_bar if event.start_bar is not None else event.anchor_bar
                price_val = float(
                    event.start_price
                    if event.start_price is not None
                    else (event.price if event.price is not None else 0.0)
                )
                cap_val = int(event.extend_bars) if event.extend_bars is not None else -1
                ray_row = {
                    "start": start_bar,
                    "price": price_val,
                    "cap": cap_val,
                    "layer": layer_val,
                    "order": order_val,
                    "owner": owner,
                    "label": event.label,
                    "semantic_style": event.semantic_style,
                    "event_id": event.event_id,
                }
                strategy_rays.append(ray_row)
                plot_segments.append(
                    {
                        "start_bar": start_bar,
                        "end_bar": span[1],
                        "start_price": price_val,
                        "end_price": price_val,
                        "color": color_val,
                        "layer": layer_val,
                        "order": order_val,
                        "wide": False,
                        "owner": owner,
                        "semantic_style": event.semantic_style,
                        "event_id": event.event_id,
                    }
                )
            elif kind == "LINE":
                s_bar = event.start_bar if event.start_bar is not None else event.anchor_bar
                e_bar = event.end_bar if event.end_bar is not None else s_bar
                s_price = float(
                    event.start_price
                    if event.start_price is not None
                    else (event.price if event.price is not None else 0.0)
                )
                e_price = float(
                    event.end_price
                    if event.end_price is not None
                    else (event.price2 if event.price2 is not None else s_price)
                )
                line_row = {
                    "start_bar": s_bar,
                    "end_bar": e_bar,
                    "start_price": s_price,
                    "end_price": e_price,
                    "color": color_val,
                    "layer": layer_val,
                    "order": order_val,
                    "wide": False,
                    "owner": owner,
                    "label": event.label,
                    "semantic_style": event.semantic_style,
                    "event_id": event.event_id,
                }
                strategy_lines.append(line_row)
                plot_segments.append(dict(line_row))
            elif kind == "ZONE":
                s_bar = event.start_bar if event.start_bar is not None else event.anchor_bar
                e_bar = event.end_bar if event.end_bar is not None else s_bar
                s_price = float(
                    event.start_price
                    if event.start_price is not None
                    else (event.price if event.price is not None else 0.0)
                )
                e_price = float(
                    event.end_price
                    if event.end_price is not None
                    else (event.price2 if event.price2 is not None else s_price)
                )
                lo_price, hi_price = (min(s_price, e_price), max(s_price, e_price))
                edges = (
                    (s_bar, e_bar, hi_price, hi_price),
                    (s_bar, e_bar, lo_price, lo_price),
                    (s_bar, s_bar, lo_price, hi_price),
                    (e_bar, e_bar, lo_price, hi_price),
                )
                for sb, eb, sp, ep in edges:
                    seg = {
                        "start_bar": sb,
                        "end_bar": eb,
                        "start_price": sp,
                        "end_price": ep,
                        "color": color_val,
                        "layer": layer_val,
                        "order": order_val,
                        "wide": False,
                        "owner": owner,
                        "label": event.label,
                        "semantic_style": event.semantic_style,
                        "event_id": event.event_id,
                    }
                    strategy_lines.append(seg)
                    plot_segments.append(dict(seg))
            elif kind == "TEXT":
                bar_idx = event.anchor_bar
                price_val = float(event.price if event.price is not None else 0.0)
                txt = str(event.text or event.label or "")
                if txt:
                    text_row = {
                        "bar": bar_idx,
                        "price": price_val,
                        "text": txt,
                        "color": color_val,
                        "layer": layer_val,
                        "order": order_val,
                        "owner": owner,
                        "semantic_style": event.semantic_style,
                        "event_id": event.event_id,
                    }
                    strategy_text.append(text_row)
                    markers.append(
                        {
                            "bar": bar_idx,
                            "price": price_val,
                            "kind": "DOT",
                            "text": txt,
                            "color": color_val,
                            "layer": layer_val,
                            "order": order_val,
                            "owner": owner,
                            "semantic_style": event.semantic_style,
                            "event_id": event.event_id,
                        }
                    )

        return CompiledPlotOutput(
            strategy_markers=strategy_markers,
            strategy_rays=strategy_rays,
            strategy_lines=strategy_lines,
            strategy_text=strategy_text,
            plot_segments=plot_segments,
            markers=markers,
            rendered_event_count=rendered_count,
            last_event_time=last_event_time,
        )


__all__ = [
    "BusContext",
    "CompiledPlotOutput",
    "PlotCompiler",
    "PlotEventBus",
    "SEMANTIC_STYLE_SPECS",
    "resolve_semantic_style",
]
