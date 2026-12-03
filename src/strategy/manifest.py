"""Strategy component & per-strategy manifests — structural metadata and capabilities.

``strategy_manifest()`` continues to expose the static domain-level manifest.
``StrategyManifest`` is the canonical per-strategy declaration consumed by
StrategyRegistry, MarketStrategyRuntime, Backtest, and UI discovery so strategies
are never hard-coded in MARKET or shell code.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

SUPPORTED_PLOT_CAPABILITIES: tuple[str, ...] = (
    "MARKER",
    "RAY",
    "LINE",
    "ZONE",
    "TEXT",
    "SIGNAL",
)
DEFAULT_REQUIRED_DATA_FIELDS: tuple[str, ...] = (
    "timestamp",
    "open",
    "high",
    "low",
    "close",
    "volume",
)


class ManifestValidationError(ValueError):
    """Raised when a StrategyManifest fails contract validation."""


def _normalize_str_tuple(
    values: object,
    field_name: str,
    *,
    upper: bool = False,
) -> tuple[str, ...]:
    if values is None:
        return ()
    if isinstance(values, str) or not isinstance(values, Iterable):
        raise ManifestValidationError(
            f"{field_name} must be an iterable of strings, got {values!r}"
        )
    out: list[str] = []
    seen: set[str] = set()
    for item in values:
        if not isinstance(item, str) or not item.strip():
            raise ManifestValidationError(
                f"{field_name} entries must be non-empty strings, got {item!r}"
            )
        clean = item.strip().upper() if upper else item.strip()
        if clean not in seen:
            seen.add(clean)
            out.append(clean)
    return tuple(out)


@dataclass(frozen=True)
class StrategyManifest:
    """Canonical per-strategy capability manifest (Phase 2 universal contract).

    Attributes:
        strategy_id: Canonical stable slug/id (e.g. ``"obr-c1c4"``).
        display_name: Human-readable UI name (e.g. ``"OBR C1C4"``).
        strategy_version: Version string (e.g. ``"1.0"``).
        supported_timeframes: Explicit supported timeframes; empty means any
            canonical timeframe produced by MarketDataService.
        required_data_fields: Bar fields required by the strategy.
        plot_capabilities: Declared PlotEvent kinds emitted by this strategy
            (subset of ``SUPPORTED_PLOT_CAPABILITIES``).
        required_warmup_bars: Non-negative leading warmup bar count.
        deterministic: Whether identical input bars + config produce identical output.
        market_visualization_supported: Explicit MARKET chart plotting support flag.
        live_execution_supported: Separate LIVE order execution capability flag.
        kind: Registry factory kind name.
        description: Optional human summary.
        default_timeframe: Preferred chart/run timeframe when applicable.
    """

    strategy_id: str
    display_name: str
    strategy_version: str
    supported_timeframes: tuple[str, ...] = ()
    required_data_fields: tuple[str, ...] = DEFAULT_REQUIRED_DATA_FIELDS
    plot_capabilities: tuple[str, ...] = ()
    required_warmup_bars: int = 0
    deterministic: bool = True
    market_visualization_supported: bool = False
    live_execution_supported: bool = False
    kind: str = ""
    description: str = ""
    default_timeframe: str = ""

    def __post_init__(self) -> None:
        for attr in ("strategy_id", "display_name", "strategy_version"):
            val = getattr(self, attr)
            if not isinstance(val, str) or not val.strip():
                raise ManifestValidationError(f"StrategyManifest.{attr} must be a non-empty string")
            object.__setattr__(self, attr, val.strip())

        tfs = _normalize_str_tuple(self.supported_timeframes, "supported_timeframes")
        object.__setattr__(self, "supported_timeframes", tfs)

        fields = _normalize_str_tuple(self.required_data_fields, "required_data_fields")
        if not fields:
            raise ManifestValidationError(
                "StrategyManifest.required_data_fields must declare at least one field"
            )
        object.__setattr__(self, "required_data_fields", fields)

        caps = _normalize_str_tuple(self.plot_capabilities, "plot_capabilities", upper=True)
        unknown_caps = [c for c in caps if c not in SUPPORTED_PLOT_CAPABILITIES]
        if unknown_caps:
            raise ManifestValidationError(
                f"Unsupported plot_capabilities {unknown_caps}; "
                f"allowed: {list(SUPPORTED_PLOT_CAPABILITIES)}"
            )
        object.__setattr__(self, "plot_capabilities", caps)

        warmup = self.required_warmup_bars
        if isinstance(warmup, bool) or not isinstance(warmup, int) or warmup < 0:
            raise ManifestValidationError(
                f"required_warmup_bars must be a non-negative integer, got {warmup!r}"
            )

        for flag in (
            "deterministic",
            "market_visualization_supported",
            "live_execution_supported",
        ):
            if not isinstance(getattr(self, flag), bool):
                raise ManifestValidationError(f"StrategyManifest.{flag} must be a bool")

        if self.market_visualization_supported and not caps:
            raise ManifestValidationError(
                "market_visualization_supported=True requires non-empty plot_capabilities"
            )

        object.__setattr__(self, "kind", str(self.kind or "").strip())
        object.__setattr__(self, "description", str(self.description or "").strip())
        object.__setattr__(self, "default_timeframe", str(self.default_timeframe or "").strip())

    def supports_timeframe(self, timeframe: str) -> bool:
        """True when `timeframe` is allowed by this manifest."""
        tf = str(timeframe or "").strip()
        if not tf:
            return False
        if not self.supported_timeframes:
            return True
        return tf in self.supported_timeframes

    def supports_event_kind(self, event_kind: str) -> bool:
        """True when `event_kind` is declared in `plot_capabilities`."""
        return str(event_kind or "").strip().upper() in self.plot_capabilities

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-safe dictionary."""
        return {
            "strategy_id": self.strategy_id,
            "display_name": self.display_name,
            "strategy_version": self.strategy_version,
            "supported_timeframes": list(self.supported_timeframes),
            "required_data_fields": list(self.required_data_fields),
            "plot_capabilities": list(self.plot_capabilities),
            "required_warmup_bars": self.required_warmup_bars,
            "deterministic": self.deterministic,
            "market_visualization_supported": self.market_visualization_supported,
            "live_execution_supported": self.live_execution_supported,
            "kind": self.kind,
            "description": self.description,
            "default_timeframe": self.default_timeframe,
        }


def build_strategy_manifest(
    definition: Any,
    logic_cls: type[Any] | None = None,
    *,
    plot_capabilities: tuple[str, ...] | None = None,
    supported_timeframes: tuple[str, ...] | None = None,
    market_visualization_supported: bool | None = None,
    deterministic: bool | None = None,
    required_data_fields: tuple[str, ...] | None = None,
) -> StrategyManifest:
    """Derive a validated StrategyManifest from a StrategyDefinition (+ optional logic class)."""
    cls_caps = getattr(logic_cls, "PLOT_CAPABILITIES", None) if logic_cls is not None else None
    cls_tfs = (
        getattr(logic_cls, "MARKET_TIMEFRAMES", None)
        or getattr(logic_cls, "SUPPORTED_TIMEFRAMES", None)
        if logic_cls is not None
        else None
    )
    cls_fields = getattr(logic_cls, "REQUIRED_DATA_FIELDS", None) if logic_cls is not None else None
    cls_det = getattr(logic_cls, "DETERMINISTIC", None) if logic_cls is not None else None
    cls_viz = (
        getattr(logic_cls, "MARKET_VISUALIZATION_SUPPORTED", None)
        if logic_cls is not None
        else None
    )
    cls_warmup = getattr(logic_cls, "REQUIRED_WARMUP_BARS", None) if logic_cls is not None else None

    if supported_timeframes is not None:
        resolved_tfs = tuple(supported_timeframes)
    elif tuple(getattr(definition, "supported_timeframes", ()) or ()):
        resolved_tfs = tuple(definition.supported_timeframes)
    elif cls_tfs:
        resolved_tfs = tuple(cls_tfs)
    elif str(getattr(definition, "timeframe", "") or "").strip():
        resolved_tfs = (str(definition.timeframe).strip(),)
    else:
        resolved_tfs = ()

    if plot_capabilities is not None:
        resolved_caps = tuple(plot_capabilities)
    elif cls_caps is not None:
        resolved_caps = tuple(cls_caps)
    else:
        # Check source/definition hints without hardcoding strategy behavior:
        # PythonStrategy subclasses using plot_* helpers or compiled strategies
        # support universal visual primitives unless explicitly opted out.
        source = str(getattr(definition, "source_code", "") or "")
        if cls_viz is False:
            resolved_caps = ()
        elif source or logic_cls is not None:
            resolved_caps = _infer_plot_capabilities(source, logic_cls)
        else:
            resolved_caps = ()

    if market_visualization_supported is not None:
        resolved_viz = bool(market_visualization_supported)
    elif cls_viz is not None:
        resolved_viz = bool(cls_viz)
    else:
        resolved_viz = bool(resolved_caps)

    if resolved_viz and not resolved_caps:
        resolved_caps = SUPPORTED_PLOT_CAPABILITIES

    if required_data_fields is not None:
        resolved_fields = tuple(required_data_fields)
    elif cls_fields is not None:
        resolved_fields = tuple(cls_fields)
    else:
        resolved_fields = DEFAULT_REQUIRED_DATA_FIELDS

    if deterministic is not None:
        resolved_det = bool(deterministic)
    elif cls_det is not None:
        resolved_det = bool(cls_det)
    else:
        resolved_det = True

    warmup = max(
        0,
        int(getattr(definition, "required_warmup_bars", 0) or 0),
        int(cls_warmup or 0)
        if isinstance(cls_warmup, int) and not isinstance(cls_warmup, bool)
        else 0,
    )
    supported_modes = tuple(getattr(definition, "supported_modes", ()) or ())
    live_supported = "LIVE" in supported_modes

    return StrategyManifest(
        strategy_id=str(definition.id),
        display_name=str(definition.name),
        strategy_version=str(definition.version or "1.0"),
        supported_timeframes=resolved_tfs,
        required_data_fields=resolved_fields,
        plot_capabilities=resolved_caps,
        required_warmup_bars=warmup,
        deterministic=resolved_det,
        market_visualization_supported=resolved_viz,
        live_execution_supported=live_supported,
        kind=str(getattr(definition, "kind", "") or ""),
        description=str(getattr(definition, "description", "") or ""),
        default_timeframe=str(getattr(definition, "timeframe", "") or ""),
    )


def _infer_plot_capabilities(source: str, logic_cls: type[Any] | None) -> tuple[str, ...]:
    """Infer supported PlotEvent primitives from strategy class/source declarations."""
    caps: list[str] = []
    checks = (
        ("MARKER", ("plot_marker", "MarkerType", "PlotType.MARKER")),
        ("RAY", ("plot_ray", "PlotType.RAY")),
        ("LINE", ("plot_line", "plot_segment", "plot_level", "PlotType.LINE", "plot(")),
        ("ZONE", ("plot_zone", "PlotType.ZONE")),
        ("TEXT", ("plot_label", "plot_text", "PlotType.LABEL", "PlotType.TEXT")),
        ("SIGNAL", ("plot_signal", "PlotType.SIGNAL", "Signal", "buy(", "sell(")),
    )
    for cap, tokens in checks:
        if any(tok in source for tok in tokens):
            caps.append(cap)
    if not caps and logic_cls is not None:
        # Any PythonStrategy subclass has full universal PlotEvent methods on base.
        return SUPPORTED_PLOT_CAPABILITIES
    return tuple(caps) if caps else SUPPORTED_PLOT_CAPABILITIES


def strategy_manifest() -> dict[str, Any]:
    """Return the structural manifest of the strategy component."""
    return {
        "identity": "strategy",
        "version": "1.0.0",
        "type": "domain",
        "capabilities": (
            {
                "id": "strategy.registry",
                "description": "register and resolve strategy kinds and definitions",
                "inputs": ("definition: StrategyDefinition",),
                "outputs": ("definitions: tuple[StrategyDefinition, ...]",),
                "rules": {
                    "guarantees": (
                        "explicit registration only",
                        "parameters validated against kind specs",
                    ),
                    "failure_modes": ("unknown kind rejected", "duplicate id rejected"),
                },
            },
            {
                "id": "strategy.runtime",
                "description": "execute strategy logic bar by bar into signals",
                "inputs": ("bars: tuple[Bar, ...]", "params: StrategyParameters"),
                "outputs": ("signals: tuple[Signal, ...]",),
            },
            {
                "id": "strategy.market_runtime",
                "description": "execute read-only strategy visualization into PlotEvents",
                "inputs": ("bars: tuple[Bar, ...]", "manifest: StrategyManifest"),
                "outputs": ("plot_events: tuple[PlotEvent, ...]",),
            },
        ),
        "inputs": ("bars: tuple[Bar, ...]",),
        "outputs": ("signals: tuple[Signal, ...]", "plot_events: tuple[PlotEvent, ...]"),
        "dependencies": ("core", "market"),
        "events_consumed": (),
        "events_produced": (
            "StrategiesListed",
            "StrategySelected",
            "LabReset",
        ),
        "invariants": (
            "no fabricated signals",
            "logic state isolated per run",
            "market visualization strictly read-only",
        ),
    }


__all__ = [
    "DEFAULT_REQUIRED_DATA_FIELDS",
    "ManifestValidationError",
    "SUPPORTED_PLOT_CAPABILITIES",
    "StrategyManifest",
    "build_strategy_manifest",
    "strategy_manifest",
]
