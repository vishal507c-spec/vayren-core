"""StrategyRegistry — the dynamic registry of strategy kinds and definitions.

Strategies are never hard-coded into the UI or the runner: the UI lists
whatever this registry holds, and the backtest runner resolves logic
factories from it. Kinds (implementations) and definitions (configured
instances) are registered explicitly — no scanning, no magic.
"""

import math
import os
from collections.abc import Callable
from dataclasses import replace
from functools import lru_cache
from logging import getLogger
from pathlib import Path
from threading import RLock

from strategy.manifest import StrategyManifest, build_strategy_manifest
from strategy.models.definition import EXECUTION_MODE_LABELS, StrategyDefinition
from strategy.models.parameters import ParameterSpec, StrategyParameters
from strategy.runtime import StrategyLogic

logger = getLogger(__name__)

StrategyFactory = Callable[[StrategyParameters], StrategyLogic]


@lru_cache(maxsize=256)
def _resolved_dir_key(absolute_path: str) -> str:
    """Resolve one absolute storage path once per process (bounded cache).

    The resolved string is only ever used as a dict key for "have we synced
    this directory yet"; caching it removes a stat/canonical-name round trip
    from every snapshot poll that asks the registry for facts.
    """
    return str(Path(absolute_path).resolve())


class StrategyRegistryError(KeyError):
    """Raised when a strategy id or kind is not registered."""


class StrategyRegistry:
    """Holds strategy kinds (logic factories) and definitions (instances).

    Pure in-memory state with a tiny API: register/list/get plus the
    mutations the lab UI needs (add, duplicate, remove, enable, allocation,
    parameters). Every mutation returns the new definition so callers can
    publish :class:`StrategiesListed` facts.

    All public methods are guarded by one lock, so concurrent UI/worker
    threads can never interleave a register/list/remove sequence.
    """

    def __init__(self) -> None:
        self._lock = RLock()
        self._kinds: dict[str, StrategyFactory] = {}
        self._specs: dict[str, tuple[ParameterSpec, ...]] = {}
        self._logic_classes: dict[str, type] = {}
        self._definitions: dict[str, StrategyDefinition] = {}
        self._manifests: dict[str, StrategyManifest] = {}
        self._synced_dirs: set[str] = set()
        # Load-path failures, keyed by strategy identity (storage ``id``, or
        # the built-in name when the record never parsed). Isolation surface:
        # a strategy that cannot be loaded stays VISIBLE with a reason instead
        # of silently vanishing from the list.
        self._load_errors: dict[str, str] = {}

    def load_errors(self) -> dict[str, str]:
        """Per-strategy load/compile failures from :meth:`sync_storage`.

        Read-only copy of ``{identity: actionable reason}``. An empty map means
        every discovered strategy loaded cleanly.
        """
        with self._lock:
            return dict(self._load_errors)

    def _record_load_error(self, identity: str, operation: str, exc: BaseException) -> None:
        """Record one isolated load failure (identity + operation + reason).

        Only the exception's own message is kept — never a payload — so no
        strategy source or secret can leak into the registry state.
        """
        reason = str(exc).strip() or exc.__class__.__name__
        self._load_errors[identity] = f"{operation}: {reason}"
        logger.warning("Strategy %s failed to load (%s): %s", identity, operation, reason)

    # ── kinds ─────────────────────────────────────────────────────────

    def register_kind(
        self,
        kind: str,
        factory: StrategyFactory,
        specs: tuple[ParameterSpec, ...],
        logic_cls: type | None = None,
    ) -> None:
        """Register a strategy implementation under `kind`."""
        with self._lock:
            if kind in self._kinds:
                raise StrategyRegistryError(f"strategy kind already registered: {kind}")
            self._kinds[kind] = factory
            self._specs[kind] = tuple(specs)
            if logic_cls is not None:
                self._logic_classes[kind] = logic_cls

    def unregister_kind(self, kind: str) -> None:
        """Remove a registered kind (and its specs); unknown kind raises."""
        with self._lock:
            if kind not in self._kinds:
                raise StrategyRegistryError(f"unknown strategy kind: {kind}")
            del self._kinds[kind]
            del self._specs[kind]
            self._logic_classes.pop(kind, None)

    def update_kind(
        self,
        kind: str,
        factory: StrategyFactory,
        specs: tuple[ParameterSpec, ...],
        logic_cls: type | None = None,
    ) -> None:
        """Replace the factory and specs of a registered kind."""
        with self._lock:
            if kind not in self._kinds:
                raise StrategyRegistryError(f"unknown strategy kind: {kind}")
            self._kinds[kind] = factory
            self._specs[kind] = tuple(specs)
            if logic_cls is not None:
                self._logic_classes[kind] = logic_cls

    def has_kind(self, kind: str) -> bool:
        """True when `kind` is registered."""
        with self._lock:
            return kind in self._kinds

    def factory(self, kind: str) -> StrategyFactory:
        """The logic factory for `kind`."""
        with self._lock:
            if kind not in self._kinds:
                raise StrategyRegistryError(f"unknown strategy kind: {kind}")
            return self._kinds[kind]

    def param_specs(self, kind: str) -> tuple[ParameterSpec, ...]:
        """The parameter declarations for `kind`."""
        with self._lock:
            if kind not in self._specs:
                raise StrategyRegistryError(f"unknown strategy kind: {kind}")
            return self._specs[kind]

    @property
    def kinds(self) -> tuple[str, ...]:
        """All registered kind names, sorted."""
        with self._lock:
            return tuple(sorted(self._kinds))

    # ── definitions ───────────────────────────────────────────────────

    def register_definition(
        self,
        definition: StrategyDefinition,
        manifest: StrategyManifest | None = None,
    ) -> StrategyDefinition:
        """Add a configured strategy instance; rejects duplicate ids."""
        with self._lock:
            if definition.id in self._definitions:
                raise ValueError(f"strategy already registered: {definition.id}")
            if definition.kind not in self._kinds:
                raise StrategyRegistryError(f"unknown strategy kind: {definition.kind}")
            validated = definition.with_params(
                definition.params.validated(self._specs[definition.kind])
            )
            resolved_manifest = manifest or build_strategy_manifest(
                validated,
                self._logic_classes.get(validated.kind),
            )
            if resolved_manifest.strategy_id != validated.id:
                raise ValueError(
                    f"manifest strategy_id {resolved_manifest.strategy_id!r} "
                    f"does not match definition id {validated.id!r}"
                )
            self._definitions[validated.id] = validated
            self._manifests[validated.id] = resolved_manifest
            logger.info("Strategy registered: %s (%s)", validated.label, validated.kind)
            return validated

    register = register_definition

    def register_manifest(self, manifest: StrategyManifest) -> StrategyManifest:
        """Explicitly bind or update a validated StrategyManifest for a registered strategy."""
        with self._lock:
            defn = self.get(manifest.strategy_id)
            if manifest.strategy_id != defn.id:
                raise ValueError(
                    f"manifest strategy_id {manifest.strategy_id!r} "
                    f"does not match registered id {defn.id!r}"
                )
            self._manifests[defn.id] = manifest
            return manifest

    def get_manifest(self, strategy_id: str) -> StrategyManifest:
        """Return the validated StrategyManifest for `strategy_id`."""
        with self._lock:
            defn = self.get(strategy_id)
            manifest = self._manifests.get(defn.id)
            if manifest is None:
                manifest = build_strategy_manifest(defn, self._logic_classes.get(defn.kind))
                self._manifests[defn.id] = manifest
            return manifest

    def list_manifests(self) -> tuple[StrategyManifest, ...]:
        """All strategy manifests in registration order."""
        with self._lock:
            return tuple(self.get_manifest(defn.id) for defn in self._definitions.values())

    def market_manifests(self) -> tuple[StrategyManifest, ...]:
        """Manifests for MARKET discovery (never hard-coded in UI)."""
        return self.list_manifests()

    def create_logic(
        self,
        strategy_id: str,
        param_overrides: StrategyParameters | dict[str, float] | None = None,
        *,
        plot_enabled: bool = False,
    ) -> StrategyLogic:
        """Instantiate validated strategy logic for `strategy_id`."""
        with self._lock:
            defn = self.get(strategy_id)
            factory = self.factory(defn.kind)
            specs = self.param_specs(defn.kind)
            merged_values = dict(defn.params)
            if param_overrides is not None:
                merged_values.update({str(k): float(v) for k, v in dict(param_overrides).items()})
            params = StrategyParameters(merged_values).validated(specs)
        logic = factory(params)
        owner_setter = getattr(logic, "set_owner_id", None)
        if callable(owner_setter):
            owner_setter(defn.name)
        plot_setter = getattr(logic, "set_plot_enabled", None)
        if callable(plot_setter):
            plot_setter(bool(plot_enabled))
        else:
            logic._plot_enabled = bool(plot_enabled)  # type: ignore[attr-defined]
        return logic

    def get(self, strategy_id: str) -> StrategyDefinition:
        """The definition for `strategy_id` (by id or display name)."""
        with self._lock:
            if strategy_id in self._definitions:
                return self._definitions[strategy_id]
            clean = strategy_id.strip()
            if clean.lower().endswith(".py"):
                clean = clean[:-3].strip()
            target = clean.lower()
            target_norm = target.replace("_", "-").replace(" ", "-")
            target_compact = target_norm.replace("-", "")
            for defn in self._definitions.values():
                d_id_norm = defn.id.lower().replace("_", "-").replace(" ", "-")
                d_name_norm = defn.name.lower().replace("_", "-").replace(" ", "-")
                if (
                    defn.id.lower() == target
                    or defn.name.lower() == target
                    or d_id_norm == target_norm
                    or d_name_norm == target_norm
                    or d_id_norm.replace("-", "") == target_compact
                    or d_name_norm.replace("-", "") == target_compact
                    or (target_norm == "obr-c1c4" and defn.id == "obr-c1c4")
                ):
                    return defn
            raise StrategyRegistryError(f"unknown strategy: {strategy_id}")

    def contains(self, strategy_id: str) -> bool:
        """True when `strategy_id` is registered (by id or display name)."""
        with self._lock:
            if strategy_id in self._definitions:
                return True
            clean = strategy_id.strip()
            if clean.lower().endswith(".py"):
                clean = clean[:-3].strip()
            target = clean.lower()
            target_norm = target.replace("_", "-").replace(" ", "-")
            target_compact = target_norm.replace("-", "")
            return any(
                d.id.lower() == target
                or d.name.lower() == target
                or d.id.lower().replace("_", "-").replace(" ", "-") == target_norm
                or d.name.lower().replace("_", "-").replace(" ", "-") == target_norm
                or d.id.lower().replace("_", "").replace("-", "").replace(" ", "") == target_compact
                or d.name.lower().replace("_", "").replace("-", "").replace(" ", "")
                == target_compact
                or (target_norm == "obr-c1c4" and d.id == "obr-c1c4")
                for d in self._definitions.values()
            )

    def __contains__(self, strategy_id: str) -> bool:
        """Support `strategy_id in registry` syntax."""
        return self.contains(strategy_id)

    def __iter__(self):
        """Iterate over all definitions."""
        return iter(self.list())

    def list(self) -> tuple[StrategyDefinition, ...]:
        """All definitions in registration order."""
        with self._lock:
            return tuple(self._definitions.values())

    def enabled(self) -> tuple[StrategyDefinition, ...]:
        """Definitions that participate in runs, in registration order."""
        with self._lock:
            return tuple(d for d in self._definitions.values() if d.enabled)

    def remove(self, strategy_id: str) -> StrategyDefinition:
        """Remove a definition and return it."""
        with self._lock:
            if strategy_id not in self._definitions:
                raise StrategyRegistryError(f"unknown strategy: {strategy_id}")
            self._manifests.pop(strategy_id, None)
            return self._definitions.pop(strategy_id)

    def set_enabled(self, strategy_id: str, enabled: bool) -> StrategyDefinition:
        """Enable or disable a definition; returns the updated definition."""
        return self._replace(strategy_id, lambda d: d.with_enabled(enabled))

    def set_allocation(self, strategy_id: str, allocation_pct: float) -> StrategyDefinition:
        """Set the allocation weight of a definition (0-100, else ValueError)."""
        if isinstance(allocation_pct, bool):
            raise ValueError(f"allocation_pct must be a number, got {allocation_pct!r}")
        try:
            value = float(allocation_pct)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"allocation_pct must be a number, got {allocation_pct!r}") from exc
        if not math.isfinite(value) or not 0.0 <= value <= 100.0:
            raise ValueError(f"allocation_pct must be within [0, 100], got {value!r}")
        return self._replace(strategy_id, lambda d: d.with_allocation(value))

    def set_params(self, strategy_id: str, params: StrategyParameters) -> StrategyDefinition:
        """Replace the parameters of a definition (validated against its kind)."""
        with self._lock:
            if strategy_id not in self._definitions:
                raise StrategyRegistryError(f"unknown strategy: {strategy_id}")
            definition = self._definitions[strategy_id]
            if definition.kind not in self._specs:
                raise StrategyRegistryError(f"unknown strategy kind: {definition.kind}")
            validated = params.validated(self._specs[definition.kind])
            updated = definition.with_params(validated)
            self._definitions[strategy_id] = updated
            return updated

    def duplicate(self, strategy_id: str, new_id: str | None = None) -> StrategyDefinition:
        """Duplicate a definition under a fresh unique id.

        An explicitly requested ``new_id`` that already exists raises
        instead of silently gaining a ``-copy`` suffix; only the
        auto-generated id walks forward until it is unique.
        """
        with self._lock:
            if strategy_id not in self._definitions:
                raise StrategyRegistryError(f"unknown strategy: {strategy_id}")
            source = self._definitions[strategy_id]
            if new_id is not None:
                if new_id in self._definitions:
                    raise StrategyRegistryError(f"strategy already registered: {new_id}")
                candidate = new_id
            else:
                candidate = f"{source.id}-copy"
                while candidate in self._definitions:
                    candidate = f"{candidate}-copy"
            copy = replace(
                source,
                id=candidate,
                enabled=False,
                runtime_state="IDLE",
                last_error="",
            )
            self._definitions[copy.id] = copy
            self._manifests[copy.id] = build_strategy_manifest(
                copy, self._logic_classes.get(copy.kind)
            )
            self._load_errors.pop(copy.id, None)
            logger.info("Strategy duplicated: %s → %s", source.id, copy.id)
            return copy

    def _replace(
        self, strategy_id: str, mutate: Callable[[StrategyDefinition], StrategyDefinition]
    ) -> StrategyDefinition:
        with self._lock:
            if strategy_id not in self._definitions:
                raise StrategyRegistryError(f"unknown strategy: {strategy_id}")
            updated = mutate(self._definitions[strategy_id])
            self._definitions[strategy_id] = updated
            return updated

    def create_or_update(
        self,
        name: str,
        code: str,
        kind: str | None = None,
        version: str = "1.0",
        description: str = "",
        timeframe: str = "",
        direction: str = "",
        status: str = "ACTIVE",
        symbols: tuple[str, ...] = (),
        supported_timeframes: tuple[str, ...] = (),
        required_warmup_bars: int = 0,
        required_capabilities: tuple[str, ...] = (),
        supported_modes: tuple[str, ...] = EXECUTION_MODE_LABELS,
        plot_capabilities: tuple[str, ...] | None = None,
        market_visualization_supported: bool | None = None,
        deterministic: bool | None = None,
    ) -> StrategyDefinition:
        """Create or update a strategy in the registry with automatic compiler registration."""
        from strategy.language.compiler import compile_strategy

        compiled = compile_strategy(code)
        kind_name = kind or f"dynamic_{name.lower().replace(' ', '_').replace('-', '_')}"

        with self._lock:

            def factory(params):
                return compiled.create_logic(params, owner_id=name)

            if kind_name in self._kinds:
                self.update_kind(
                    kind_name,
                    factory,
                    compiled.param_specs,
                    logic_cls=compiled.strategy_class,
                )
            else:
                self.register_kind(
                    kind_name,
                    factory,
                    compiled.param_specs,
                    logic_cls=compiled.strategy_class,
                )

            strategy_slug = name.lower().replace(" ", "-")
            existing = None
            for d in self._definitions.values():
                if d.name.lower() == name.lower() or d.id.lower() == strategy_slug:
                    existing = d
                    break

            specs = compiled.param_specs
            params = StrategyParameters.from_specs(specs).validated(specs)
            strat_id = existing.id if existing else strategy_slug
            definition = StrategyDefinition(
                id=strat_id,
                name=name,
                version=version,
                kind=kind_name,
                params=params,
                allocation_pct=existing.allocation_pct if existing else 100.0,
                enabled=existing.enabled if existing else True,
                status=status,
                timeframe=timeframe or (existing.timeframe if existing else ""),
                direction=direction or (existing.direction if existing else ""),
                symbols=symbols or (existing.symbols if existing else ()),
                runtime_state=existing.runtime_state if existing else "IDLE",
                description=description or (existing.description if existing else ""),
                source_code=code,
                supported_timeframes=supported_timeframes
                or (existing.supported_timeframes if existing else ()),
                required_warmup_bars=max(
                    required_warmup_bars,
                    existing.required_warmup_bars if existing else 0,
                ),
                required_capabilities=required_capabilities
                or (existing.required_capabilities if existing else ()),
                supported_modes=supported_modes
                if supported_modes != EXECUTION_MODE_LABELS
                else (existing.supported_modes if existing else EXECUTION_MODE_LABELS),
                last_error="",
            )
            self._definitions[strat_id] = definition
            self._manifests[strat_id] = build_strategy_manifest(
                definition,
                self._logic_classes.get(kind_name),
                plot_capabilities=plot_capabilities,
                market_visualization_supported=market_visualization_supported,
                deterministic=deterministic,
            )
            self._load_errors.pop(strat_id, None)
            return definition

    def archive(self, strategy_id: str) -> StrategyDefinition:
        """Mark a strategy as ARCHIVED in the registry."""
        with self._lock:
            defn = self.get(strategy_id)
            updated = defn.with_status("ARCHIVED")
            self._definitions[defn.id] = updated
            return updated

    @staticmethod
    def _normalize_dir_key(data_dir=None) -> str:
        """Stable cache key for one storage directory.

        ``Path.resolve`` is a filesystem call (2 stats + 2 canonical-name
        lookups on Windows) and callers ask for the same key on every
        snapshot poll. Resolving once per directory keeps the registry
        lookup read-only and cheap.
        """
        if data_dir is None:
            return "__default__"
        try:
            raw = os.path.abspath(os.path.expanduser(str(data_dir)))
            return _resolved_dir_key(raw)
        except Exception:
            return str(data_dir)

    def sync_storage_if_needed(self, data_dir=None) -> None:
        """Synchronize `data_dir` only if this registry has not yet synced it."""
        dir_key = self._normalize_dir_key(data_dir)
        with self._lock:
            if dir_key in self._synced_dirs:
                return
        self.sync_storage(data_dir)

    def sync_storage(self, data_dir=None) -> None:
        """Synchronize file-backed storage and built-in strategies into canonical registry.

        Failure isolation: one unloadable strategy never blocks the others.
        Each failure is recorded per identity (see :meth:`load_errors`) instead
        of being logged and lost, so the operator can see exactly which
        strategy is broken and why.
        """
        from strategy.builtins import builtin_source, list_builtins
        from strategy.language.storage import list_strategy_records

        dir_key = self._normalize_dir_key(data_dir)

        # 1. Sync built-in strategies
        for b in list_builtins():
            slug = b.name.lower().replace(" ", "-")
            if not self.contains(slug) and not self.contains(b.name):
                try:
                    src = builtin_source(b.name)
                    self.create_or_update(
                        name=b.name,
                        code=src,
                        kind="built-in",
                        version=b.version,
                        description=b.description,
                        status="ACTIVE",
                    )
                except Exception as exc:
                    self._record_load_error(b.name, "builtin load", exc)

        # 2. Sync file records — permanent keep-list (system cleanup
        # 2026-11-08): ONLY OBR and OBR C1C4 may load. Any other stored
        # record is skipped so removed strategies can never reappear.
        try:
            records = list_strategy_records(data_dir)
        except Exception as exc:
            # The whole listing is unavailable — one global load failure,
            # reported under an explicit identity (never swallowed).
            self._record_load_error("*", "strategy storage read", exc)
            return
        for rec in records:
            if rec.name not in KEEP_STRATEGY_NAMES and rec.id not in KEEP_STRATEGY_IDS:
                logger.info(
                    "Strategy storage record skipped (not OBR/OBR C1C4): %s (%s)",
                    rec.name,
                    rec.id,
                )
                continue
            if self.contains(rec.id) or self.contains(rec.name):
                continue
            try:
                self.create_or_update(
                    name=rec.name,
                    code=rec.code,
                    version=rec.version,
                    status=rec.status,
                    timeframe=str(getattr(rec, "timeframe", "") or ""),
                )
            except Exception as exc:
                self._record_load_error(rec.id or rec.name, "strategy record load", exc)
        with self._lock:
            self._synced_dirs.add(dir_key)


# ── Canonical OBR C1C4 Authority ──────────────────────────────────────

#: Permanent system keep-list (strategy cleanup 2026-11-08): the system
#: ships exactly TWO strategies — OBR and OBR C1C4. `sync_storage()` loads
#: nothing else, and `builtins.py` registers no additional strategies.
KEEP_STRATEGY_NAMES: tuple[str, ...] = ("OBR", "OBR C1C4")
KEEP_STRATEGY_IDS: tuple[str, ...] = ("obr", "obr-c1c4")

OBR_C1C4_SYMBOLS: tuple[str, ...] = (
    "NSE:KAYNES",
    "NSE:DREDGECORP",
    "NSE:AVANTIFEED",
    "NSE:WAAREERTL",
    "NSE:ROUTE",
    "NSE:KEC",
    "NSE:RAILTEL",
    "NSE:SCI",
    "NSE:MOIL",
    "NSE:CRAMC",
    "NSE:LXCHEM",
    "NSE:NOCIL",
    "NSE:DAMCAPITAL",
    "NSE:JSWCEMENT",
    "NSE:TEXRAIL",
    "NSE:ZEEL",
    "NSE:VIKRAN",
    "NSE:IFCI",
    "NSE:DCW",
    "NSE:SAGILITY",
    "NSE:JINDWORLD",
    "NSE:NETWEB",
)

OBR_C1C4_METADATA: tuple[tuple[str, str], ...] = (
    ("Strategy", "OBR C1C4"),
    ("Timeframe", "30m"),
    ("Reference Window", "10:15–10:45"),
    ("C1 Threshold", "0.35%"),
    ("C4 Threshold", "0.45%"),
    ("Entry", "Break Candle Low"),
    ("Stop", "Reference High"),
    ("Risk", "Existing CapitalRiskEngine"),
    ("Configured Symbols", f"{len(OBR_C1C4_SYMBOLS)} symbols"),
)

OBR_C1C4_SPECS: tuple[ParameterSpec, ...] = (
    ParameterSpec(
        key="refIndex", label="REF Candle Index", default=3, minimum=1, maximum=10, decimals=0
    ),
    ParameterSpec(
        key="c1ThresholdPct",
        label="C1 Threshold %",
        default=0.35,
        minimum=0.0,
        maximum=5.0,
        decimals=3,
    ),
    ParameterSpec(
        key="c4ThresholdPct",
        label="C4 Threshold %",
        default=0.45,
        minimum=0.0,
        maximum=5.0,
        decimals=3,
    ),
    ParameterSpec(
        key="exitHour",
        label="Exit Hour (IST)",
        default=15,
        minimum=9,
        maximum=15,
        decimals=0,
    ),
    ParameterSpec(
        key="exitMinute",
        label="Exit Minute",
        default=15,
        minimum=0,
        maximum=59,
        decimals=0,
    ),
    ParameterSpec(
        key="buySlippagePct",
        label="Buy Slippage %",
        default=0.0,
        minimum=0.0,
        maximum=5.0,
        decimals=3,
    ),
    ParameterSpec(
        key="sellSlippagePct",
        label="Sell Slippage %",
        default=0.0,
        minimum=0.0,
        maximum=5.0,
        decimals=3,
    ),
    ParameterSpec(
        key="slSlippagePct",
        label="SL Slippage %",
        default=0.0,
        minimum=0.0,
        maximum=5.0,
        decimals=3,
    ),
    ParameterSpec(
        key="commissionPct",
        label="Commission %",
        default=0.0,
        minimum=0.0,
        maximum=5.0,
        decimals=3,
    ),
    ParameterSpec(
        key="extendBars",
        label="Line Extension (Bars)",
        default=5,
        minimum=1,
        maximum=20,
        decimals=0,
    ),
)


def get_authoritative_obr_source() -> str:
    """Read authoritative OBR source from strategy library path or fallback."""
    import json
    from pathlib import Path

    candidates = (
        Path("D:/VAYREN_STRATEGIES/OBR.py"),
        Path.home() / ".vayren" / "strategies" / "OBR.py",
        Path("strategies/OBR.py"),
    )
    for candidate in candidates:
        try:
            if candidate.is_file():
                text = candidate.read_text(encoding="utf-8")
                try:
                    data = json.loads(text)
                    if isinstance(data, dict) and "code" in data:
                        return str(data["code"])
                except Exception:
                    pass
                return text
        except Exception:
            continue
    try:
        from strategy.obr_source import OBR_C1C4_SOURCE

        return OBR_C1C4_SOURCE
    except Exception:
        return ""


def create_obr_c1c4_definition() -> StrategyDefinition:
    """Create the canonical OBR C1C4 StrategyDefinition.

    Uses the embedded source (OBR.py record + the daily-reset fix) so
    OBR C1C4 stays independent and preserved even if the OBR library
    file is edited in Strategy Lab.
    """
    from strategy.obr_source import OBR_C1C4_SOURCE

    source = OBR_C1C4_SOURCE
    params = StrategyParameters.from_specs(OBR_C1C4_SPECS)
    return StrategyDefinition(
        id="obr-c1c4",
        name="OBR C1C4",
        version="1.0",
        kind="obr_c1c4",
        params=params,
        allocation_pct=100.0,
        enabled=True,
        status="ACTIVE",
        timeframe="30m",
        direction="SHORT",
        symbols=OBR_C1C4_SYMBOLS,
        runtime_state="ACTIVE",
        description="Opening Range Breakout 30m C1C4 Short Strategy",
        metadata=OBR_C1C4_METADATA,
        source_code=source,
    )


_GLOBAL_REGISTRY: StrategyRegistry | None = None
_GLOBAL_LOCK = RLock()


def get_strategy_registry(data_dir=None) -> StrategyRegistry:
    """Return the canonical StrategyRegistry instance (single authority)."""
    global _GLOBAL_REGISTRY
    with _GLOBAL_LOCK:
        if _GLOBAL_REGISTRY is None:
            reg = StrategyRegistry()
            from strategy.obr_source import OBR_C1C4_SOURCE

            source = OBR_C1C4_SOURCE

            def _obr_factory(params: StrategyParameters) -> StrategyLogic:
                from strategy.language.compiler import compile_strategy

                code = source or OBR_C1C4_SOURCE
                compiled = compile_strategy(code)
                return compiled.create_logic(params, owner_id="OBR C1C4")

            reg.register_kind("obr_c1c4", _obr_factory, OBR_C1C4_SPECS)
            reg.register_definition(create_obr_c1c4_definition())
            reg.sync_storage(data_dir)
            _GLOBAL_REGISTRY = reg
        elif data_dir is not None:
            _GLOBAL_REGISTRY.sync_storage_if_needed(data_dir)
        return _GLOBAL_REGISTRY


def reset_strategy_registry() -> None:
    """Reset canonical StrategyRegistry (for test isolation)."""
    global _GLOBAL_REGISTRY
    with _GLOBAL_LOCK:
        _GLOBAL_REGISTRY = None
