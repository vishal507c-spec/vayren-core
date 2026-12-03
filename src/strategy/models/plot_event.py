"""Universal strategy-owned plot contract — the ONLY plot data contract.

Strategy owns WHAT/WHEN/WHERE/WHICH plot to emit (OBR refIndex, BUY/SELL,
NO-TRADE meaning all live in strategy logic). This module owns neither
trading decisions nor rendering: it is a generic, strategy-agnostic data
contract transported by the plot pipeline (store -> viewport -> renderer).

The renderer MUST NOT branch on strategy names or signal meanings; it only
reads ``plot_type`` / ``marker_type`` / coordinates. No OBR/ORB/VWAP/BUY/
SELL/NO-TRADE strings exist in this file by design.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass, field
from enum import Enum

PLOT_EVENT_SCHEMA_VERSION = "1.0"
SUPPORTED_EVENT_KINDS: tuple[str, ...] = (
    "MARKER",
    "RAY",
    "LINE",
    "ZONE",
    "TEXT",
    "SIGNAL",
)


class PlotType(Enum):
    """Generic visual primitives — any strategy may use any of these."""

    LINE = "LINE"
    RAY = "RAY"
    SEGMENT = "SEGMENT"
    MARKER = "MARKER"
    SHAPE = "SHAPE"
    LABEL = "LABEL"
    ZONE = "ZONE"
    HORIZONTAL_LEVEL = "HORIZONTAL_LEVEL"
    VERTICAL_MARK = "VERTICAL_MARK"
    AREA = "AREA"
    TEXT = "TEXT"
    SIGNAL = "SIGNAL"


class MarkerType(Enum):
    """Generic marker glyphs — the strategy selects, the renderer draws."""

    UP_ARROW = "UP_ARROW"
    DOWN_ARROW = "DOWN_ARROW"
    CIRCLE = "CIRCLE"
    CIRCLE_X = "CIRCLE_X"
    SQUARE = "SQUARE"
    DIAMOND = "DIAMOND"
    TRIANGLE_UP = "TRIANGLE_UP"
    TRIANGLE_DOWN = "TRIANGLE_DOWN"
    TRIANGLE_BLUE = "TRIANGLE_BLUE"
    DOT = "DOT"


class PlotLifecycle(Enum):
    """Mutable live-plot states — the renderer consumes the latest valid."""

    ACTIVE = "ACTIVE"
    COMPLETE = "COMPLETE"
    HIDDEN = "HIDDEN"
    REMOVED = "REMOVED"


class RenderLayer(Enum):
    """Generic z-order layers — no strategy semantics, lowest paints first."""

    BACKGROUND = 0
    ZONE = 10
    LEVEL = 20
    REF_LINE = 30
    SL_LINE = 40
    MARKER = 60
    LABEL = 70
    OVERLAY = 80


_DEFAULT_LAYER: dict[PlotType, RenderLayer] = {
    PlotType.ZONE: RenderLayer.ZONE,
    PlotType.AREA: RenderLayer.ZONE,
    PlotType.HORIZONTAL_LEVEL: RenderLayer.LEVEL,
    PlotType.LINE: RenderLayer.REF_LINE,
    PlotType.RAY: RenderLayer.REF_LINE,
    PlotType.SEGMENT: RenderLayer.SL_LINE,
    PlotType.MARKER: RenderLayer.MARKER,
    PlotType.SHAPE: RenderLayer.MARKER,
    PlotType.SIGNAL: RenderLayer.MARKER,
    PlotType.LABEL: RenderLayer.LABEL,
    PlotType.TEXT: RenderLayer.LABEL,
    PlotType.VERTICAL_MARK: RenderLayer.OVERLAY,
}

_PLOT_TYPE_TO_EVENT_KIND: dict[PlotType, str] = {
    PlotType.MARKER: "MARKER",
    PlotType.SHAPE: "MARKER",
    PlotType.VERTICAL_MARK: "MARKER",
    PlotType.RAY: "RAY",
    PlotType.HORIZONTAL_LEVEL: "RAY",
    PlotType.LINE: "LINE",
    PlotType.SEGMENT: "LINE",
    PlotType.ZONE: "ZONE",
    PlotType.AREA: "ZONE",
    PlotType.LABEL: "TEXT",
    PlotType.TEXT: "TEXT",
    PlotType.SIGNAL: "SIGNAL",
}


class PlotValidationError(ValueError):
    """A plot instruction violates the universal contract."""


def make_event_id(
    source_strategy: str,
    symbol: str,
    timeframe: str,
    bar: int,
    plot_id: str,
) -> str:
    """Deterministic identity: strategy+symbol+timeframe+bar+plot_id.

    Stable across live updates, reconnects, replay and backtest redraws so
    re-ingestion never duplicates a visual.
    """
    raw = f"{source_strategy}|{symbol}|{timeframe}|{bar}|{plot_id}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    return f"{source_strategy}:{bar}:{plot_id}:{digest}"


def _require_finite(value: float | None, name: str) -> None:
    if value is None:
        raise PlotValidationError(f"{name} is required for this plot type")
    if not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise PlotValidationError(f"{name} must be a finite number, got {value!r}")


def _require_bar(value: int | None, name: str) -> None:
    if value is None:
        raise PlotValidationError(f"{name} is required for this plot type")
    if not isinstance(value, int) or value < 0:
        raise PlotValidationError(f"{name} must be a non-negative bar index, got {value!r}")


@dataclass(frozen=True)
class PlotEvent:
    """One generic plot instruction emitted by strategy logic.

    Coordinates are LOGICAL chart coordinates (bar index + price) preserved
    exactly end-to-end — the pipeline never shifts, replaces or infers them.
    Pixel conversion happens only in the renderer. ``text`` defaults to None:
    no label is rendered unless the strategy explicitly requests one.
    """

    event_id: str
    source_strategy: str
    plot_id: str
    plot_type: PlotType
    symbol: str = ""
    timeframe: str = ""
    bar_index: int | None = None
    start_bar: int | None = None
    end_bar: int | None = None
    price: float | None = None
    start_price: float | None = None
    end_price: float | None = None
    timestamp: str | None = None
    marker_type: MarkerType | None = None
    text: str | None = None
    layer: RenderLayer | None = None
    lifecycle: PlotLifecycle = PlotLifecycle.ACTIVE
    version: int = 1
    extend_bars: int | None = None
    dependencies: tuple[str, ...] = ()
    metadata: tuple[tuple[str, str], ...] = field(default_factory=tuple)
    schema_version: str = PLOT_EVENT_SCHEMA_VERSION
    run_id: str = ""
    strategy_id: str = ""
    strategy_version: str = "1.0"
    instance_id: str = ""
    event_kind: str = ""
    price2: float | None = None
    label: str = ""
    semantic_style: str = ""
    visibility: bool = True
    source: str = "strategy"
    sequence_number: int = 0

    def __post_init__(self) -> None:
        if not self.event_id or not isinstance(self.event_id, str):
            raise PlotValidationError("event_id must be a non-empty string")
        if not self.source_strategy or not isinstance(self.source_strategy, str):
            raise PlotValidationError("source_strategy must be a non-empty string")
        if not self.plot_id or not isinstance(self.plot_id, str):
            raise PlotValidationError("plot_id must be a non-empty string")
        if not isinstance(self.plot_type, PlotType):
            raise PlotValidationError(f"plot_type must be a PlotType, got {self.plot_type!r}")
        if not isinstance(self.schema_version, str) or not self.schema_version.strip():
            raise PlotValidationError("schema_version must be a non-empty string")
        object.__setattr__(self, "schema_version", self.schema_version.strip())
        resolved_strategy_id = str(self.strategy_id or self.source_strategy).strip()
        object.__setattr__(self, "strategy_id", resolved_strategy_id)
        object.__setattr__(self, "strategy_version", str(self.strategy_version or "1.0").strip())
        resolved_instance_id = str(self.instance_id or resolved_strategy_id).strip()
        object.__setattr__(self, "instance_id", resolved_instance_id)
        object.__setattr__(self, "run_id", str(self.run_id or "").strip())

        if self.event_kind:
            kind = str(self.event_kind).strip().upper()
            if kind not in SUPPORTED_EVENT_KINDS:
                raise PlotValidationError(
                    f"unsupported event_kind {self.event_kind!r}; "
                    f"expected one of {SUPPORTED_EVENT_KINDS}"
                )
        else:
            kind = _PLOT_TYPE_TO_EVENT_KIND.get(self.plot_type, "MARKER")
        object.__setattr__(self, "event_kind", kind)

        if self.layer is None:
            object.__setattr__(self, "layer", default_layer(self.plot_type))
        if not isinstance(self.layer, RenderLayer):
            raise PlotValidationError(f"layer must be a RenderLayer, got {self.layer!r}")
        if not isinstance(self.lifecycle, PlotLifecycle):
            raise PlotValidationError(f"lifecycle must be a PlotLifecycle, got {self.lifecycle!r}")
        if not isinstance(self.version, int) or self.version < 1:
            raise PlotValidationError(f"version must be a positive int, got {self.version!r}")
        if self.extend_bars is not None and (
            not isinstance(self.extend_bars, int) or self.extend_bars < 1
        ):
            raise PlotValidationError(
                f"extend_bars must be a positive int or None, got {self.extend_bars!r}"
            )
        if self.text is not None and not isinstance(self.text, str):
            raise PlotValidationError(f"text must be str or None, got {self.text!r}")
        if not isinstance(self.label, str):
            raise PlotValidationError(f"label must be str, got {self.label!r}")
        if not self.label and self.text:
            object.__setattr__(self, "label", self.text)
        elif self.text is None and self.plot_type in (PlotType.LABEL, PlotType.TEXT) and self.label:
            object.__setattr__(self, "text", self.label)

        if not isinstance(self.semantic_style, str):
            raise PlotValidationError(
                f"semantic_style must be a string, got {self.semantic_style!r}"
            )
        object.__setattr__(self, "semantic_style", self.semantic_style.strip())
        if not isinstance(self.visibility, bool):
            raise PlotValidationError(f"visibility must be a bool, got {self.visibility!r}")
        if not isinstance(self.source, str) or not self.source.strip():
            raise PlotValidationError(f"source must be a non-empty string, got {self.source!r}")
        object.__setattr__(self, "source", self.source.strip())
        if (
            isinstance(self.sequence_number, bool)
            or not isinstance(self.sequence_number, int)
            or self.sequence_number < 0
        ):
            raise PlotValidationError(
                f"sequence_number must be a non-negative int, got {self.sequence_number!r}"
            )

        if self.price2 is not None:
            _require_finite(self.price2, "price2")
            object.__setattr__(self, "price2", float(self.price2))
        if self.bar_index is None and self.start_bar is not None:
            object.__setattr__(self, "bar_index", int(self.start_bar))
        if self.price is None and self.start_price is not None:
            object.__setattr__(self, "price", float(self.start_price))
        if self.price2 is None and self.end_price is not None:
            object.__setattr__(self, "price2", float(self.end_price))
        if self.end_price is None and self.price2 is not None:
            object.__setattr__(self, "end_price", float(self.price2))

        if self.plot_type == PlotType.MARKER:
            if not isinstance(self.marker_type, MarkerType):
                raise PlotValidationError("MARKER plots require a marker_type")
            _require_bar(self.bar_index, "bar_index")
            _require_finite(self.price, "price")
        elif self.plot_type in (PlotType.SHAPE, PlotType.LABEL, PlotType.TEXT, PlotType.SIGNAL):
            _require_bar(self.bar_index, "bar_index")
            _require_finite(self.price, "price")
            if self.plot_type in (PlotType.LABEL, PlotType.TEXT) and not (self.text or self.label):
                raise PlotValidationError(f"{self.plot_type.value} plots require text or label")
        elif self.plot_type in (PlotType.LINE, PlotType.SEGMENT, PlotType.RAY):
            if self.start_bar is None and self.bar_index is not None:
                object.__setattr__(self, "start_bar", int(self.bar_index))
            if self.start_price is None and self.price is not None:
                object.__setattr__(self, "start_price", float(self.price))
            _require_bar(self.start_bar, "start_bar")
            _require_finite(self.start_price, "start_price")
            object.__setattr__(self, "bar_index", int(self.start_bar))  # type: ignore[arg-type]
            object.__setattr__(self, "price", float(self.start_price))  # type: ignore[arg-type]
            if self.plot_type in (PlotType.LINE, PlotType.SEGMENT):
                _require_bar(self.end_bar, "end_bar")
                _require_finite(self.end_price, "end_price")
            if (
                self.start_bar is not None
                and self.end_bar is not None
                and self.end_bar < self.start_bar
            ):
                raise PlotValidationError("end_bar must be >= start_bar")
            if self.end_price is not None and not math.isfinite(float(self.end_price)):
                raise PlotValidationError(f"end_price must be finite, got {self.end_price!r}")
        elif self.plot_type == PlotType.HORIZONTAL_LEVEL:
            if self.start_bar is None and self.bar_index is not None:
                object.__setattr__(self, "start_bar", int(self.bar_index))
            if self.start_price is None and self.price is not None:
                object.__setattr__(self, "start_price", float(self.price))
            _require_bar(self.start_bar, "start_bar")
            _require_bar(self.end_bar, "end_bar")
            _require_finite(self.start_price, "start_price")
            object.__setattr__(self, "bar_index", int(self.start_bar))  # type: ignore[arg-type]
            object.__setattr__(self, "price", float(self.start_price))  # type: ignore[arg-type]
            # NOTE: end_price is accepted but IGNORED for HORIZONTAL_LEVEL —
            # levels are flat by definition (start_price extends start_bar..end_bar).
            # Callers must not rely on end_price being rendered; pass None.
        elif self.plot_type == PlotType.VERTICAL_MARK:
            _require_bar(self.bar_index, "bar_index")
        elif self.plot_type in (PlotType.ZONE, PlotType.AREA):
            if self.start_bar is None and self.bar_index is not None:
                object.__setattr__(self, "start_bar", int(self.bar_index))
            if self.start_price is None and self.price is not None:
                object.__setattr__(self, "start_price", float(self.price))
            _require_bar(self.start_bar, "start_bar")
            _require_bar(self.end_bar, "end_bar")
            _require_finite(self.start_price, "start_price")
            _require_finite(self.end_price, "end_price")
            object.__setattr__(self, "bar_index", int(self.start_bar))  # type: ignore[arg-type]
            object.__setattr__(self, "price", float(self.start_price))  # type: ignore[arg-type]
            object.__setattr__(self, "price2", float(self.end_price))  # type: ignore[arg-type]
            if (
                self.start_bar is not None
                and self.end_bar is not None
                and self.end_bar < self.start_bar
            ):
                raise PlotValidationError("end_bar must be >= start_bar for ZONE/AREA")

    @property
    def anchor_bar(self) -> int:
        """Primary bar for indexing: point bar, else span start."""
        if self.bar_index is not None:
            return self.bar_index
        if self.start_bar is not None:
            return self.start_bar
        return 0

    @property
    def covered_bars(self) -> tuple[int, int]:
        """Inclusive (first, last) bar span this plot touches."""
        if self.bar_index is not None and self.start_bar is None and self.end_bar is None:
            return (self.bar_index, self.bar_index)
        if self.start_bar is not None:
            first = self.start_bar
        elif self.bar_index is not None:
            first = self.bar_index
        else:
            first = 0
        last = self.end_bar if self.end_bar is not None else first
        if self.plot_type == PlotType.RAY and self.extend_bars is not None:
            last = max(last, first + self.extend_bars - 1)
        return (first, last)

    def with_update(self, **changes: object) -> PlotEvent:
        """Return the next version of this plot (mutable live plots).

        The current ``lifecycle`` is preserved unless the caller explicitly
        passes a new one — updates never resurrect a REMOVED/HIDDEN plot
        back to ACTIVE by accident.
        """
        from dataclasses import replace

        next_version = self.version + 1
        merged: dict[str, object] = {}
        merged.update(changes)
        if "lifecycle" not in merged:
            merged["lifecycle"] = self.lifecycle
        if "start_price" in merged and "price" not in merged:
            merged["price"] = merged["start_price"]
        if "price" in merged and "start_price" not in merged and self.start_price is not None:
            merged["start_price"] = merged["price"]
        if "end_price" in merged and "price2" not in merged:
            merged["price2"] = merged["end_price"]
        if "price2" in merged and "end_price" not in merged:
            merged["end_price"] = merged["price2"]
        if "start_bar" in merged and "bar_index" not in merged:
            merged["bar_index"] = merged["start_bar"]
        if "lifecycle" in changes and "visibility" not in merged:
            lc = merged["lifecycle"]
            if isinstance(lc, PlotLifecycle):
                merged["visibility"] = lc not in (PlotLifecycle.HIDDEN, PlotLifecycle.REMOVED)
        return replace(self, version=next_version, **merged)  # type: ignore[arg-type]

    def to_dict(self) -> dict[str, object]:
        """Lightweight serializable form (save backtest -> reload -> render)."""
        return {
            "schema_version": self.schema_version,
            "event_id": self.event_id,
            "run_id": self.run_id,
            "strategy_id": self.strategy_id,
            "strategy_version": self.strategy_version,
            "instance_id": self.instance_id,
            "source_strategy": self.source_strategy,
            "plot_id": self.plot_id,
            "plot_type": self.plot_type.value,
            "event_kind": self.event_kind,
            "symbol": self.symbol,
            "timeframe": self.timeframe,
            "bar_index": self.bar_index,
            "start_bar": self.start_bar,
            "end_bar": self.end_bar,
            "price": self.price,
            "price2": self.price2,
            "start_price": self.start_price,
            "end_price": self.end_price,
            "timestamp": self.timestamp,
            "marker_type": self.marker_type.value if self.marker_type else None,
            "label": self.label,
            "text": self.text,
            "semantic_style": self.semantic_style,
            "visibility": self.visibility,
            "source": self.source,
            "sequence_number": self.sequence_number,
            "layer": self.layer.value if self.layer is not None else RenderLayer.MARKER.value,
            "lifecycle": self.lifecycle.value,
            "version": self.version,
            "extend_bars": self.extend_bars,
            "dependencies": list(self.dependencies),
            "metadata": [list(pair) for pair in self.metadata],
        }

    @staticmethod
    def from_dict(data: dict[str, object]) -> PlotEvent:
        """Rebuild a plot event from :meth:`to_dict` output.

        Strict: malformed ``metadata`` pairs raise instead of being
        silently dropped, so a corrupt payload can never load as a
        quietly different plot.
        """
        try:
            raw_meta = data.get("metadata") or []
            if not isinstance(raw_meta, (list, tuple)):
                raise PlotValidationError(f"metadata must be a list of pairs, got {raw_meta!r}")
            meta_pairs: list[tuple[str, str]] = []
            for pair in raw_meta:
                if (
                    not isinstance(pair, (list, tuple))
                    or len(pair) != 2
                    or not isinstance(pair[0], str)
                    or not isinstance(pair[1], str)
                ):
                    raise PlotValidationError(f"invalid metadata pair: {pair!r}")
                meta_pairs.append((pair[0], pair[1]))
            meta = tuple(meta_pairs)
            marker = data.get("marker_type")
            raw_vis = data.get("visibility")
            visibility = True if raw_vis is None else bool(raw_vis)
            if raw_vis is not None and not isinstance(raw_vis, bool):
                raise PlotValidationError(f"visibility must be a bool, got {raw_vis!r}")
            raw_seq = data.get("sequence_number", 0)
            if isinstance(raw_seq, bool):
                raise PlotValidationError(f"sequence_number must be an int, got {raw_seq!r}")
            return PlotEvent(
                schema_version=str(data.get("schema_version") or PLOT_EVENT_SCHEMA_VERSION),
                event_id=str(data["event_id"]),
                run_id=str(data.get("run_id") or ""),
                strategy_id=str(data.get("strategy_id") or data["source_strategy"]),
                strategy_version=str(data.get("strategy_version") or "1.0"),
                instance_id=str(data.get("instance_id") or ""),
                source_strategy=str(data["source_strategy"]),
                plot_id=str(data["plot_id"]),
                plot_type=PlotType(str(data["plot_type"])),
                event_kind=str(data.get("event_kind") or ""),
                symbol=str(data.get("symbol") or ""),
                timeframe=str(data.get("timeframe") or ""),
                bar_index=data.get("bar_index"),  # type: ignore[arg-type]
                start_bar=data.get("start_bar"),  # type: ignore[arg-type]
                end_bar=data.get("end_bar"),  # type: ignore[arg-type]
                price=data.get("price"),  # type: ignore[arg-type]
                price2=data.get("price2"),  # type: ignore[arg-type]
                start_price=data.get("start_price"),  # type: ignore[arg-type]
                end_price=data.get("end_price"),  # type: ignore[arg-type]
                timestamp=data.get("timestamp"),  # type: ignore[arg-type]
                marker_type=MarkerType(str(marker)) if marker else None,
                label=str(data.get("label") or ""),
                text=data.get("text"),  # type: ignore[arg-type]
                semantic_style=str(data.get("semantic_style") or ""),
                visibility=visibility,
                source=str(data.get("source") or "strategy"),
                sequence_number=int(raw_seq),  # type: ignore[arg-type]
                layer=RenderLayer(int(data.get("layer", RenderLayer.MARKER.value))),  # type: ignore[arg-type]
                lifecycle=PlotLifecycle(str(data.get("lifecycle", "ACTIVE"))),
                version=int(data.get("version", 1)),  # type: ignore[arg-type]
                extend_bars=data.get("extend_bars"),  # type: ignore[arg-type]
                dependencies=tuple(str(dep) for dep in (data.get("dependencies") or ())),  # type: ignore[union-attr]
                metadata=meta,
            )
        except (KeyError, ValueError, TypeError) as exc:
            raise PlotValidationError(f"invalid plot dict: {exc}") from exc


def default_layer(plot_type: PlotType) -> RenderLayer:
    """Generic z-order for a plot type (no strategy knowledge)."""
    return _DEFAULT_LAYER.get(plot_type, RenderLayer.MARKER)
